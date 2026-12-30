"""Tests for :mod:`sodbreak.act.rebase`.

The agent is asked one question, so the tests cover the prompt it reads, the role it runs
as, and the two ways a round ends. No test starts a sandbox: every resolver here carries an
empty capability list, so the model has no tool and reaches no container.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING

import pytest
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import UsageLimits

from sodbreak.act.protocol import ACTOR_ROLE, REBASER_ROLE
from sodbreak.act.rebase import REBASE_INSTRUCTIONS, ConflictResolver, rebase_prompt
from sodbreak.config import Settings
from sodbreak.forges.workspace import Commit
from sodbreak.llm.registry import ModelRegistry

if TYPE_CHECKING:
    from pathlib import Path

    from pydantic_ai.messages import ModelMessage, ModelResponse

NOW = dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.UTC)


def commit(subject: str = "fix: by hand") -> Commit:
    return Commit(sha="0123456789abcdef", author="A Person", subject=subject)


class TestThePersona:
    def test_it_forbids_the_git_commands_that_rewrite_history(self) -> None:
        for word in ("`git add`", "`git rebase`", "`git reset`", "`git commit`"):
            assert word in REBASE_INSTRUCTIONS

    def test_it_names_the_marker_rule(self) -> None:
        assert "no conflict marker" in REBASE_INSTRUCTIONS.lower()


class TestThePrompt:
    def test_it_names_the_branches_and_the_files(self) -> None:
        text = rebase_prompt("sodbreak/sod-1", "main", ["src/a.py", "README.md"])
        assert "`sodbreak/sod-1`" in text
        assert "`main`" in text
        assert "- `src/a.py`" in text
        assert "- `README.md`" in text

    def test_a_foreign_commit_is_named_with_its_author(self) -> None:
        text = rebase_prompt("sodbreak/sod-1", "main", ["a"], foreign=[commit()])
        assert "## Commits a person pushed by hand" in text
        assert "0123456 by A Person: fix: by hand" in text

    def test_no_foreign_commit_renders_no_heading(self) -> None:
        assert "pushed by hand" not in rebase_prompt("b", "main", ["a"])

    def test_the_rules_sit_before_the_files(self) -> None:
        text = rebase_prompt("b", "main", ["a"], rules="## Shell rules\n\none command")
        assert text.index("## Shell rules") < text.index("## The files in conflict")


class TestTheRole:
    def test_the_rebaser_role_is_used_when_the_table_holds_it(self) -> None:
        resolver = ConflictResolver(
            settings=Settings(), registry=ModelRegistry.for_testing([ACTOR_ROLE, REBASER_ROLE])
        )
        assert resolver.role_for() == REBASER_ROLE
        assert resolver.is_test()

    def test_an_absent_rebaser_falls_back_to_the_actor(self) -> None:
        resolver = ConflictResolver(
            settings=Settings(), registry=ModelRegistry.for_testing([ACTOR_ROLE])
        )
        assert resolver.role_for() == ACTOR_ROLE


class TestOneRound:
    @pytest.fixture
    def resolver(self) -> ConflictResolver:
        return ConflictResolver(
            settings=Settings(),
            registry=ModelRegistry.for_testing([ACTOR_ROLE, REBASER_ROLE]),
            capabilities=[],
        )

    async def test_a_round_reports_and_records_its_transcript(
        self, resolver: ConflictResolver, tmp_path: Path
    ) -> None:
        outcome = await resolver.resolve(
            tmp_path,
            ["README.md"],
            branch="sodbreak/sod-1",
            run_id="rebase-1",
            limits=None,
            foreign=[commit()],
            now=NOW,
        )
        assert outcome.error is None
        assert outcome.summary
        assert [event.type for event in outcome.events] == ["rebase_round", "rebase_result"]
        assert outcome.events[0].payload["conflicted"] == ["README.md"]
        assert outcome.events[1].payload["summary"] == outcome.summary
        assert outcome.model

    async def test_a_round_that_hits_its_ceiling_reports_the_stop(self, tmp_path: Path) -> None:
        """A remedy that breaks must not turn a clean refusal into a crash."""

        def explode(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            raise UsageLimitExceeded("the round spent its allowance")

        registry = ModelRegistry.for_testing(
            [ACTOR_ROLE, REBASER_ROLE], model=FunctionModel(explode)
        )
        resolver = ConflictResolver(settings=Settings(), registry=registry, capabilities=[])
        outcome = await resolver.resolve(
            tmp_path,
            ["README.md"],
            branch="sodbreak/sod-1",
            run_id="rebase-1",
            limits=UsageLimits(request_limit=1),
            now=NOW,
        )
        assert outcome.error is not None
        assert "UsageLimitExceeded" in outcome.error
        assert [event.type for event in outcome.events] == ["rebase_round", "rebase_stopped"]
