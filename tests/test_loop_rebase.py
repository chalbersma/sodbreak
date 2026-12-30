"""Tests for :mod:`sodbreak.loop.rebase`.

Every test runs against a scratch repository that stands in for the forge, with the
fixtures :mod:`tests.test_forges_workspace` already holds. The resolver is a fake that
edits the conflicted files itself, so the whole git flow is covered with no model. The
model side lives in :mod:`tests.test_act_rebase`.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

from sodbreak.act.rebase import ResolverOutcome
from sodbreak.config import Settings, load_settings
from sodbreak.llm.registry import ModelRegistry
from sodbreak.loop import rebase as rebase_module
from sodbreak.loop.engine import CycleEngine
from sodbreak.loop.rebase import RebaseRun
from sodbreak.models.cycle import Cycle, CycleStatus, Stage, StageStatus
from sodbreak.models.usage import Usage
from sodbreak.models.work import WorkItem
from sodbreak.storage.keys import stage_key
from sodbreak.storage.memory import MemoryBlobStore, MemoryRecordStore
from sodbreak.targets.registry import TargetRegistry
from test_forges_workspace import (
    commit_file,
    commit_file_in,
    git,
    manager,
    push_to_origin,
    requires_git,
    upstream,
)
from test_worker import NO_SUCH_CONFIG

if TYPE_CHECKING:
    from pathlib import Path

    from pydantic_ai.usage import UsageLimits

    from sodbreak.forges.workspace import Commit, WorkspaceManager

__all__ = ["manager", "upstream"]

BRANCH = "sodbreak/sod-1"


@dataclass
class FakeResolver:
    """Edit the conflicted files the way a test says, and record every call.

    :ivar text: What to write into each conflicted file. ``None`` leaves the file alone,
        markers and all, which is what a model that gave up does.
    :ivar error: Report this error instead of resolving anything.
    :ivar calls: Every call, as the conflicted files each round saw.
    """

    text: str | None = "# resolved\n"
    error: str | None = None
    calls: list[list[str]] = field(default_factory=list)

    def is_test(self) -> bool:
        return True

    async def resolve(
        self,
        root: Path,
        conflicted: list[str],
        *,
        branch: str,
        run_id: str,
        limits: UsageLimits | None,
        foreign: list[Commit] | None = None,
        now: dt.datetime,
    ) -> ResolverOutcome:
        self.calls.append(list(conflicted))
        if self.error is not None:
            return ResolverOutcome(summary="gave up", error=self.error, model="test:x")
        if self.text is not None:
            for path in conflicted:
                (root / path).write_text(self.text, encoding="utf-8")
        return ResolverOutcome(
            summary=f"resolved {len(conflicted)} file(s)",
            usage=Usage(requests=1, usd=0.25),
            model="test:x",
        )


def settings_for(**budget: Any) -> Settings:
    return load_settings(
        NO_SUCH_CONFIG,
        forge={"org": "acme", "repo": "widgets", "default_branch": "main"},
        budget=budget,
    )


def make_engine(manager: WorkspaceManager, settings: Settings, tmp_path: Path) -> CycleEngine:
    return CycleEngine(
        settings=settings,
        registry=ModelRegistry.for_testing(["actor", "rebaser"]),
        targets=TargetRegistry([]),
        root=tmp_path,
        records=MemoryRecordStore(),
        blobs=MemoryBlobStore(),
        git=manager,
        test_models=True,
        remove_workspace=False,
    )


def make_cycle(status: CycleStatus = CycleStatus.DONE) -> Cycle:
    return Cycle(
        id="cy-1",
        project_id="sodbreak",
        maturity=1,
        status=status,
        branch=BRANCH,
        work_item_key="SOD-1",
        created_at=dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.UTC),
    )


ITEM = WorkItem(key="SOD-1", summary="Add the feature", branch=BRANCH)


def deliver(manager: WorkspaceManager, upstream: Path, *, conflict: bool = False) -> Any:
    """Put one commit on the work branch, push it, and move main past it.

    :param manager: The workspace manager.
    :param upstream: The stand-in forge.
    :param conflict: Make main change the same file the branch changed.
    :returns: The workspace.
    """
    workspace = manager.add("SOD-1", BRANCH)
    if conflict:
        commit_file_in(workspace.path, "README.md", "# branch\n", "feat: branch readme")
        manager.push(workspace)
        commit_file(upstream, "README.md", "# main\n", "docs: main readme")
    else:
        commit_file_in(workspace.path, "feature.txt", "feature\n", "feat: add the feature")
        manager.push(workspace)
        commit_file(upstream, "README.md", "# upstream\n\nmore\n", "docs: more on main")
    return workspace


@requires_git
class TestACleanRebase:
    async def test_the_branch_moves_onto_main_and_pushes(
        self, manager: WorkspaceManager, upstream: Path, tmp_path: Path
    ) -> None:
        deliver(manager, upstream)
        engine = make_engine(manager, settings_for(), tmp_path)
        result = await RebaseRun(engine=engine, resolver=FakeResolver()).run(make_cycle(), ITEM)
        assert result.error is None, result.error
        assert result.rebased and result.pushed
        assert result.rounds == 0
        parent = git("rev-parse", f"refs/heads/{BRANCH}~1", cwd=upstream)
        assert parent == git("rev-parse", "refs/heads/main", cwd=upstream)
        assert "rebased with no conflict" in result.summarize()

    async def test_the_cycle_gets_a_rebase_stage_record_and_a_transcript(
        self, manager: WorkspaceManager, upstream: Path, tmp_path: Path
    ) -> None:
        deliver(manager, upstream)
        engine = make_engine(manager, settings_for(), tmp_path)
        cycle = make_cycle()
        result = await RebaseRun(engine=engine, resolver=FakeResolver()).run(cycle, ITEM)
        assert result.record is not None
        assert result.record.stage is Stage.REBASE
        assert result.record.status is StageStatus.DONE
        assert cycle.stages[-1] is result.record
        assert cycle.status is CycleStatus.DONE
        assert engine.records is not None
        pk, sk = stage_key("cy-1", result.record.index, "rebase")
        assert engine.records.get(pk, sk) is not None
        assert engine.blobs is not None
        transcript = engine.blobs.get_text(result.record.blob_keys["rebase"])
        assert '"rebase_start"' in transcript
        assert '"rebase_pushed"' in transcript

    async def test_a_dry_run_rebases_and_pushes_nothing(
        self, manager: WorkspaceManager, upstream: Path, tmp_path: Path
    ) -> None:
        deliver(manager, upstream)
        before = git("rev-parse", f"refs/heads/{BRANCH}", cwd=upstream)
        engine = make_engine(manager, settings_for(), tmp_path)
        result = await RebaseRun(engine=engine, dry_run=True).run(make_cycle(), ITEM)
        assert result.rebased and not result.pushed
        assert git("rev-parse", f"refs/heads/{BRANCH}", cwd=upstream) == before

    async def test_a_commit_a_person_pushed_rides_along(
        self, manager: WorkspaceManager, upstream: Path, tmp_path: Path
    ) -> None:
        deliver(manager, upstream)
        push_to_origin(upstream, BRANCH, "fix.txt", "by hand\n", "fix: by hand")
        engine = make_engine(manager, settings_for(), tmp_path)
        result = await RebaseRun(engine=engine, resolver=FakeResolver()).run(make_cycle(), ITEM)
        assert result.error is None, result.error
        assert [commit.subject for commit in result.foreign] == ["fix: by hand"]
        assert result.foreign[0].author == "sodbreak test"
        assert "1 commit(s) a person pushed rode along" in result.summarize()
        subjects = git("log", "--format=%s", f"refs/heads/main..refs/heads/{BRANCH}", cwd=upstream)
        assert "fix: by hand" in subjects
        assert "feat: add the feature" in subjects


@requires_git
class TestAConflict:
    async def test_the_resolver_is_asked_and_the_rebase_finishes(
        self, manager: WorkspaceManager, upstream: Path, tmp_path: Path
    ) -> None:
        deliver(manager, upstream, conflict=True)
        resolver = FakeResolver()
        engine = make_engine(manager, settings_for(), tmp_path)
        result = await RebaseRun(engine=engine, resolver=resolver).run(make_cycle(), ITEM)
        assert result.error is None, result.error
        assert resolver.calls == [["README.md"]]
        assert result.rounds == 1
        assert result.conflicted == ["README.md"]
        assert result.usage.usd == pytest.approx(0.25)
        assert result.model == "test:x"
        assert result.pushed
        assert "resolving 1 file(s) in 1 round(s)" in result.summarize()
        shown = git("show", f"refs/heads/{BRANCH}:README.md", cwd=upstream)
        assert shown == "# resolved"

    async def test_no_resolver_abandons_and_leaves_the_branch_as_it_was(
        self, manager: WorkspaceManager, upstream: Path, tmp_path: Path
    ) -> None:
        workspace = deliver(manager, upstream, conflict=True)
        before = git("rev-parse", "HEAD", cwd=workspace.path)
        engine = make_engine(manager, settings_for(), tmp_path)
        result = await RebaseRun(engine=engine, resolver=None).run(make_cycle(), ITEM)
        assert result.error is not None
        assert "no resolver" in result.error
        assert not manager.rebase_in_progress(workspace)
        assert git("rev-parse", "HEAD", cwd=workspace.path) == before
        assert result.record is not None
        assert result.record.status is StageStatus.FAILED

    async def test_a_zero_budget_abandons_a_conflict(
        self, manager: WorkspaceManager, upstream: Path, tmp_path: Path
    ) -> None:
        workspace = deliver(manager, upstream, conflict=True)
        engine = make_engine(manager, settings_for(rebase_run_usd=0.0), tmp_path)
        resolver = FakeResolver()
        result = await RebaseRun(engine=engine, resolver=resolver).run(make_cycle(), ITEM)
        assert result.error is not None
        assert "rebase_run_usd is zero" in result.error
        assert resolver.calls == []
        assert not manager.rebase_in_progress(workspace)

    async def test_a_resolver_that_fails_abandons(
        self, manager: WorkspaceManager, upstream: Path, tmp_path: Path
    ) -> None:
        workspace = deliver(manager, upstream, conflict=True)
        engine = make_engine(manager, settings_for(), tmp_path)
        resolver = FakeResolver(error="UsageLimitExceeded: spent")
        result = await RebaseRun(engine=engine, resolver=resolver).run(make_cycle(), ITEM)
        assert result.error == "UsageLimitExceeded: spent"
        assert not manager.rebase_in_progress(workspace)

    async def test_a_marker_left_behind_abandons(
        self, manager: WorkspaceManager, upstream: Path, tmp_path: Path
    ) -> None:
        """The agent cannot talk its way past the continue."""
        workspace = deliver(manager, upstream, conflict=True)
        engine = make_engine(manager, settings_for(), tmp_path)
        result = await RebaseRun(engine=engine, resolver=FakeResolver(text=None)).run(
            make_cycle(), ITEM
        )
        assert result.error is not None
        assert "conflict markers remain" in result.error
        assert not manager.rebase_in_progress(workspace)
        assert (workspace.path / "README.md").read_text(encoding="utf-8") == "# branch\n"

    async def test_too_many_conflicting_commits_abandon(
        self,
        manager: WorkspaceManager,
        upstream: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        workspace = deliver(manager, upstream, conflict=True)
        commit_file_in(workspace.path, "README.md", "# branch 2\n", "feat: branch readme again")
        manager.push(workspace)
        monkeypatch.setattr(rebase_module, "MAX_ROUNDS", 1)
        engine = make_engine(manager, settings_for(), tmp_path)
        resolver = FakeResolver()
        result = await RebaseRun(engine=engine, resolver=resolver).run(make_cycle(), ITEM)
        assert result.error is not None
        assert "more than 1 commits" in result.error
        assert len(resolver.calls) == 1
        assert not manager.rebase_in_progress(workspace)


@requires_git
class TestTheRefusals:
    async def test_a_cycle_that_is_not_done_is_refused(
        self, manager: WorkspaceManager, upstream: Path, tmp_path: Path
    ) -> None:
        engine = make_engine(manager, settings_for(), tmp_path)
        result = await RebaseRun(engine=engine).run(make_cycle(CycleStatus.FAILED), ITEM)
        assert result.error is not None
        assert "needs done" in result.error
        assert result.record is None

    async def test_no_git_is_refused(self, tmp_path: Path) -> None:
        engine = CycleEngine(
            settings=settings_for(),
            registry=ModelRegistry.for_testing(["actor"]),
            targets=TargetRegistry([]),
            root=tmp_path,
            test_models=True,
        )
        result = await RebaseRun(engine=engine).run(make_cycle(), ITEM)
        assert result.error is not None
        assert "runs no git" in result.error

    async def test_a_diverged_worktree_is_refused_and_untouched(
        self, manager: WorkspaceManager, upstream: Path, tmp_path: Path
    ) -> None:
        workspace = deliver(manager, upstream)
        commit_file_in(workspace.path, "local.txt", "local\n", "feat: unpushed")
        push_to_origin(upstream, BRANCH, "fix.txt", "by hand\n", "fix: by hand")
        before = git("rev-parse", "HEAD", cwd=workspace.path)
        engine = make_engine(manager, settings_for(), tmp_path)
        result = await RebaseRun(engine=engine, resolver=FakeResolver()).run(make_cycle(), ITEM)
        assert result.error is not None
        assert "cannot fast forward" in result.error
        assert git("rev-parse", "HEAD", cwd=workspace.path) == before
        assert result.record is not None
        assert result.record.status is StageStatus.FAILED
