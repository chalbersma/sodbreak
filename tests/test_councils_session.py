"""Run whole councils with no network call.

Every test here runs a real :class:`CouncilSession` against a scripted model. Two seams make
that cheap. ``TestModel`` answers any output schema, so a smoke run needs no script.
``FunctionModel`` answers from a function, so a test can make one member revise its level, or
make one member fail, and then read what the council recorded.

The failure tests carry the most weight. A council that lost a member still has to produce a
verdict, because a run that raised would throw away the ballots that did arrive.
"""

from __future__ import annotations

import json

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel

from sodbreak.config import Aggregator, CouncilShape, ElectionStrategy
from sodbreak.councils.evidence import EvidenceFile, EvidencePack
from sodbreak.councils.session import CouncilSession
from sodbreak.llm.agents import AgentBuildError
from sodbreak.llm.registry import ModelRegistry
from sodbreak.models.council import TranscriptEventType, Verdict
from sodbreak.models.score import Direction
from sodbreak.models.target import EvidenceSpec, Target

FAST = "councilor.fast"
DEEP = "councilor.deep"
CONTRARIAN = "councilor.contrarian"

TARGET = Target(
    id="demo-target",
    title="A demo target",
    description="Scores a demo tree.",
    maturity=1,
    evidence=EvidenceSpec(globs=["src/*.py"]),
    rubric={1: "nothing", 2: "a little", 3: "some", 4: "most", 5: "all"},
    body="Look for a configured logger.",
)

PACK = EvidencePack(
    target_id="demo-target",
    files=[EvidenceFile(path="src/app.py", content="logger = 1")],
)


def _prompt_text(messages: list[ModelMessage]) -> str:
    """Collect every text part the model received.

    The scripted model reads this to tell a round one brief from a discussion prompt.

    :param messages: The messages pydantic-ai passed to the model.
    :returns: The text, joined by newlines.
    """
    chunks: list[str] = []
    for message in messages:
        for part in getattr(message, "parts", []):
            content = getattr(part, "content", None)
            if isinstance(content, str):
                chunks.append(content)
    return "\n".join(chunks)


def scripted(
    *,
    level: int = 3,
    discussion_level: int | None = None,
    direction: Direction = Direction.SAME,
    fail_on: tuple[str, ...] = (),
) -> FunctionModel:
    """Build a model that answers every council call from a script.

    The function reads the output schema to tell the four call kinds apart. A ballot asks for
    a ``rationale``, a nomination asks for a ``nominee_id``, and a verdict asks for
    ``recommendations``. A discussion prompt carries its own heading, so the text separates
    the two ballot kinds.

    :param level: The level every ballot and the verdict reports.
    :param discussion_level: The level a discussion round ballot reports. Defaults to
        ``level``, which records no revision.
    :param direction: The direction every answer reports.
    :param fail_on: Call kinds to raise on, from ``ballot``, ``discussion``, ``nomination``,
        and ``verdict``.
    :returns: The model.
    """

    def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        """Answer one call.

        :param messages: The messages the agent sent.
        :param info: The agent description, which names the output tool.
        :raises RuntimeError: The call kind sits in ``fail_on``.
        :returns: One tool call holding the scripted payload.
        """
        tool = info.output_tools[0]
        properties = tool.parameters_json_schema.get("properties", {})
        if "nominee_id" in properties:
            kind = "nomination"
        elif "recommendations" in properties:
            kind = "verdict"
        elif " discussion:" in _prompt_text(messages):
            kind = "discussion"
        else:
            kind = "ballot"
        if kind in fail_on:
            raise RuntimeError(f"the {kind} call failed on purpose")
        if kind == "nomination":
            payload: dict[str, object] = {"nominee_id": "m1", "reason": "it read the code"}
        elif kind == "verdict":
            payload = {
                "level": level,
                "direction": direction.value,
                "reason": "the council read the logger line",
                "recommendations": ["add a central sink"],
                "citations": [{"path": "src/app.py", "line": 1, "quote": "logger = 1"}],
            }
        else:
            reported = level if kind == "ballot" or discussion_level is None else discussion_level
            payload = {
                "level": reported,
                "direction": direction.value,
                "confidence": 0.6,
                "rationale": "the logger is configured",
                "citations": [{"path": "src/app.py", "line": 1, "quote": "logger = 1"}],
            }
        return ModelResponse(parts=[ToolCallPart(tool.name, payload)])

    return FunctionModel(answer)


def session(
    shape: CouncilShape,
    registry: ModelRegistry,
    *,
    previous: Verdict | None = None,
) -> CouncilSession:
    """Build one session over the shared target and pack.

    :param shape: The council shape under test.
    :param registry: The role to model mapping.
    :param previous: The last verdict, when the test needs a direction judgment.
    :returns: The session.
    """
    return CouncilSession(
        council_id="c1",
        target=TARGET,
        pack=PACK,
        shape=shape,
        registry=registry,
        cycle_id="cycle-1",
        previous=previous,
    )


def kinds(outcome: object) -> list[str]:
    """List the transcript event types in order.

    :param outcome: A council outcome.
    :returns: The event types as strings.
    """
    return [str(event.type) for event in outcome.events]


class TestAFullRun:
    """Run the whole protocol under ``TestModel``."""

    @pytest.fixture
    def outcome(self) -> object:
        """Run a four member council with two rounds and a plurality vote.

        :returns: The outcome.
        """
        shape = CouncilShape(
            members=4,
            rounds=2,
            election=ElectionStrategy.PLURALITY,
            control_member=True,
            model_mix=[FAST, DEEP],
        )
        registry = ModelRegistry(test_models={FAST: TestModel(), DEEP: TestModel()})
        return session(shape, registry)

    async def test_every_protocol_step_reaches_the_transcript(self, outcome: object) -> None:
        """The six steps are the product, so the transcript has to show all six."""
        result = await outcome.run()
        recorded = set(kinds(result))
        assert TranscriptEventType.BRIEF in recorded
        assert TranscriptEventType.BALLOT in recorded
        assert TranscriptEventType.DISCUSSION in recorded
        assert TranscriptEventType.NOMINATION in recorded
        assert TranscriptEventType.ELECTION in recorded
        assert TranscriptEventType.VERDICT in recorded
        assert kinds(result)[0] == TranscriptEventType.BRIEF

    async def test_the_brief_describes_the_pack_rather_than_holding_it(
        self, outcome: object
    ) -> None:
        """The pack reaches the blob store under its own key, so inlining it would pay twice."""
        result = await outcome.run()
        brief = result.events[0].payload
        assert brief["evidence_hash"] == PACK.digest()
        assert brief["files"] == 1
        assert brief["empty_pack"] is False
        assert "src/app.py" not in json.dumps(brief)

    async def test_the_control_member_skips_the_discussion(self, outcome: object) -> None:
        """Its final ballot then measures what the discussion was worth."""
        result = await outcome.run()
        spoke = {event.member_id for event in result.events if event.round == 2}
        control = result.run.control_member_id
        assert control == "m4"
        assert control not in spoke
        assert len(spoke) == 3

    async def test_the_run_record_describes_the_shape(self, outcome: object) -> None:
        """A sweep groups its rows by this record, so every field has to be filled."""
        result = await outcome.run()
        assert result.run.members == 4
        assert result.run.rounds == 2
        assert result.run.model_mix == [FAST, DEEP, FAST, DEEP]
        assert result.run.ballots == len(result.ballots)
        assert result.run.elapsed_seconds >= 0.0
        assert result.run.finished_at >= result.run.started_at

    async def test_the_verdict_carries_the_usage(self, outcome: object) -> None:
        """A cycle budget sums these, so a council that reported nothing would break it."""
        result = await outcome.run()
        assert result.verdict.usage.requests > 0
        assert result.verdict.evidence_hash == PACK.digest()
        assert result.verdict.cycle_id == "cycle-1"

    async def test_the_transcript_renders_as_json_lines(self, outcome: object) -> None:
        """The web UI streams this file, so one event has to be one line."""
        result = await outcome.run()
        text = result.transcript_jsonl()
        lines = text.splitlines()
        assert text.endswith("\n")
        assert len(lines) == len(result.events)
        assert all(json.loads(line)["council_id"] == "c1" for line in lines)

    async def test_a_clean_run_records_no_failure(self, outcome: object) -> None:
        """The baseline the failure tests below compare against."""
        result = await outcome.run()
        assert result.failures == []


class TestTheFreeStrategies:
    """Three of the four strategies hold no vote."""

    async def test_the_median_ballot_strategy_asks_nobody(self) -> None:
        """So a sweep can price the plurality vote against the three free strategies."""
        shape = CouncilShape(
            members=3,
            rounds=1,
            election=ElectionStrategy.MEDIAN_BALLOT,
            control_member=False,
            model_mix=[FAST],
        )
        result = await session(shape, ModelRegistry(test_models={FAST: TestModel()})).run()
        assert TranscriptEventType.NOMINATION not in set(kinds(result))
        assert result.election is not None
        assert result.election.strategy is ElectionStrategy.MEDIAN_BALLOT


class TestADiscussionRound:
    """Cover the revision path and the two guards around it."""

    async def test_a_changed_level_records_a_revision(self) -> None:
        """A revision is the signal the control member exists to measure."""
        shape = CouncilShape(
            members=2,
            rounds=2,
            election=ElectionStrategy.MEDIAN_BALLOT,
            control_member=False,
            model_mix=[FAST],
        )
        model = scripted(level=2, discussion_level=5)
        result = await session(shape, ModelRegistry(test_models={FAST: model})).run()
        revisions = [event for event in result.events if event.type is TranscriptEventType.REVISION]
        assert len(revisions) == 2
        assert revisions[0].payload["revised_from"] == 2
        assert revisions[0].payload["level"] == 5
        assert result.verdict.spread_r1 == 0.0
        assert result.verdict.level == 5

    async def test_an_unchanged_level_records_a_plain_ballot(self) -> None:
        """A member that held its position did not revise, and the transcript says so."""
        shape = CouncilShape(
            members=2,
            rounds=2,
            election=ElectionStrategy.MEDIAN_BALLOT,
            control_member=False,
            model_mix=[FAST],
        )
        result = await session(shape, ModelRegistry(test_models={FAST: scripted(level=3)})).run()
        assert TranscriptEventType.REVISION not in set(kinds(result))
        assert len([item for item in result.ballots if item.round == 2]) == 2

    async def test_one_speaker_holds_no_discussion(self) -> None:
        """A council of two with a control member has nobody to discuss with."""
        shape = CouncilShape(
            members=2,
            rounds=3,
            election=ElectionStrategy.MEDIAN_BALLOT,
            control_member=True,
            model_mix=[FAST],
        )
        result = await session(shape, ModelRegistry(test_models={FAST: TestModel()})).run()
        assert TranscriptEventType.DISCUSSION not in set(kinds(result))
        assert all(ballot.round == 1 for ballot in result.ballots)

    async def test_a_member_that_fails_the_discussion_keeps_its_first_ballot(self) -> None:
        """A failed revision is not a failed council, and the earlier ballot still counts."""
        shape = CouncilShape(
            members=3,
            rounds=2,
            election=ElectionStrategy.MEDIAN_BALLOT,
            control_member=False,
            model_mix=[FAST, DEEP, CONTRARIAN],
        )
        registry = ModelRegistry(
            test_models={
                FAST: scripted(level=3),
                DEEP: scripted(level=3),
                CONTRARIAN: scripted(level=3, fail_on=("discussion",)),
            }
        )
        result = await session(shape, registry).run()
        assert len([item for item in result.ballots if item.round == 2]) == 2
        assert any("m3" in note for note in result.failures)
        assert result.verdict.level == 3


class TestAFailedMember:
    """A model that cannot answer drops out, and the council continues."""

    async def test_one_unconfigured_role_leaves_the_council_running(self) -> None:
        """A role with no model fails before any call, which is the cheapest failure."""
        shape = CouncilShape(
            members=2,
            rounds=1,
            election=ElectionStrategy.PLURALITY,
            control_member=False,
            model_mix=[FAST, DEEP],
        )
        registry = ModelRegistry(test_models={FAST: scripted(level=4)})
        result = await session(shape, registry).run()
        assert [ballot.member_id for ballot in result.ballots] == ["m1"]
        assert len(result.failures) == 1
        assert "m2" in result.failures[0]
        assert result.verdict.level == 4
        assert result.election is not None
        assert result.election.president_id == "m1"

    async def test_a_member_that_casts_no_nomination_still_holds_its_ballot(self) -> None:
        """The vote does not set the level, so a lost vote costs the council little."""
        shape = CouncilShape(
            members=2,
            rounds=1,
            election=ElectionStrategy.PLURALITY,
            control_member=False,
            model_mix=[FAST, DEEP],
        )
        registry = ModelRegistry(
            test_models={
                FAST: scripted(level=3),
                DEEP: scripted(level=3, fail_on=("nomination",)),
            }
        )
        result = await session(shape, registry).run()
        votes = [event for event in result.events if event.type is TranscriptEventType.NOMINATION]
        assert len(votes) == 1
        assert any("cast no nomination" in note for note in result.failures)
        assert result.verdict.level == 3

    async def test_every_member_failing_raises(self) -> None:
        """No ballot means no judgment, and a silent level 1 would be a wrong answer."""
        shape = CouncilShape(members=2, rounds=1, control_member=False, model_mix=[FAST])
        with pytest.raises(AgentBuildError, match="every member of council"):
            await session(shape, ModelRegistry()).run()


class TestAFailedPresident:
    """The verdict call is one call, and it can fail like any other."""

    async def test_the_level_still_comes_from_the_ballots(self) -> None:
        """The median aggregator never needed the president's text to set the level."""
        shape = CouncilShape(
            members=2,
            rounds=1,
            election=ElectionStrategy.MEDIAN_BALLOT,
            aggregator=Aggregator.MEDIAN,
            control_member=False,
            model_mix=[FAST, DEEP],
        )
        registry = ModelRegistry(
            test_models={
                FAST: scripted(level=2, direction=Direction.WORSE, fail_on=("verdict",)),
                DEEP: scripted(level=5, direction=Direction.WORSE),
            }
        )
        result = await session(shape, registry).run()
        assert result.verdict.level == 2
        assert result.verdict.reason == ""
        assert result.verdict.recommendations == []
        assert any("could not write the verdict" in note for note in result.failures)

    async def test_the_direction_falls_back_to_the_ballots(self) -> None:
        """The loop needs the direction more than it needs the level, so it survives."""
        shape = CouncilShape(
            members=2,
            rounds=1,
            election=ElectionStrategy.MEDIAN_BALLOT,
            control_member=False,
            model_mix=[FAST, DEEP],
        )
        registry = ModelRegistry(
            test_models={
                FAST: scripted(level=2, direction=Direction.WORSE, fail_on=("verdict",)),
                DEEP: scripted(level=5, direction=Direction.WORSE),
            }
        )
        result = await session(shape, registry).run()
        assert result.verdict.direction is Direction.WORSE

    async def test_a_dissent_is_recorded_per_disagreeing_member(self) -> None:
        """A council that got the level right by one vote should read as a close call."""
        shape = CouncilShape(
            members=2,
            rounds=1,
            election=ElectionStrategy.MEDIAN_BALLOT,
            control_member=False,
            model_mix=[FAST, DEEP],
        )
        registry = ModelRegistry(test_models={FAST: scripted(level=2), DEEP: scripted(level=5)})
        result = await session(shape, registry).run()
        dissents = [event for event in result.events if event.type is TranscriptEventType.DISSENT]
        assert [event.member_id for event in dissents] == ["m2"]
        assert [item.member_id for item in result.verdict.dissents] == ["m2"]


class TestThePresidentAggregator:
    """The other arm of the experiment, run end to end."""

    async def test_the_presidents_own_level_is_recorded(self) -> None:
        """Its draft level wins, and the median stays beside it for the sweep to compare."""
        shape = CouncilShape(
            members=2,
            rounds=1,
            election=ElectionStrategy.MEDIAN_BALLOT,
            aggregator=Aggregator.PRESIDENT,
            control_member=False,
            model_mix=[FAST, DEEP],
        )
        registry = ModelRegistry(test_models={FAST: scripted(level=2), DEEP: scripted(level=5)})
        result = await session(shape, registry).run()
        assert result.verdict.level == 2
        assert result.verdict.reason == "the council read the logger line"
        assert result.verdict.recommendations == ["add a central sink"]
        assert result.verdict.citations[0].locator() == "src/app.py:1"


class TestAPreviousVerdict:
    """A later cycle compares against the last verdict."""

    async def test_the_previous_level_reaches_the_members(self) -> None:
        """A direction judgment needs something to judge against."""
        shape = CouncilShape(
            members=2,
            rounds=1,
            election=ElectionStrategy.MEDIAN_BALLOT,
            control_member=False,
            model_mix=[FAST],
        )
        previous = Verdict(target_id="demo-target", council_id="c0", level=2)
        registry = ModelRegistry(test_models={FAST: scripted(level=4, direction=Direction.BETTER)})
        result = await session(shape, registry, previous=previous).run()
        assert result.verdict.direction is Direction.BETTER
        assert result.verdict.level == 4
