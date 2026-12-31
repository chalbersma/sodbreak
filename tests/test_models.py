"""Tests for the domain models.

These models carry the council experiment, so the tests check the derived fields and the
validators rather than the field names. A derived field that drifts from its source is the
failure that would corrupt the whole dataset silently.
"""

from __future__ import annotations

import datetime as dt

import pytest
from pydantic import ValidationError

from sodbreak.config import Aggregator, ElectionStrategy
from sodbreak.models.council import (
    TRANSCRIPT_EVENTS,
    Ballot,
    Citation,
    CouncilRun,
    Dissent,
    Nomination,
    TranscriptEvent,
    TranscriptEventType,
    Verdict,
)
from sodbreak.models.cycle import (
    CONTINUE_LABEL,
    STAGE_ORDER,
    TOKEN_LIMIT_SHARE,
    Cycle,
    CycleStatus,
    Stage,
    StageRecord,
    StageStatus,
)
from sodbreak.models.plan import Plan, PlanStep, Risk
from sodbreak.models.score import (
    MAX_LEVEL,
    MIN_LEVEL,
    RUBRIC_LEVELS,
    ComplianceStatus,
    Direction,
    Exemption,
    Scorecard,
    TargetScore,
    level_to_score,
    score_to_level,
)
from sodbreak.models.target import EvidenceSpec, Target, TargetStatus
from sodbreak.models.usage import Usage
from sodbreak.models.work import (
    Lease,
    Question,
    QuestionKind,
    QuestionStatus,
    WorkItem,
    WorkItemStatus,
    is_issue_branch,
    issue_key_of_branch,
)

RUBRIC = {
    1: "No logging of security events.",
    2: "A logger exists. Auth failures are not logged.",
    3: "Auth failures are logged locally.",
    4: "Structured logs cover auth failures and admin actions.",
    5: "Structured logs reach a central sink.",
}

NOW = dt.datetime(2026, 12, 7, 12, 0, tzinfo=dt.UTC)


def _target(**changes: object) -> Target:
    """Build a valid target, with any field replaced.

    :param changes: Fields to override.
    :returns: The target.
    """
    fields: dict[str, object] = {
        "id": "owasp-a09-logging-failures",
        "title": "Centralized logging and security telemetry",
        "description": "Log auth failures, admin actions, and security relevant events.",
        "maturity": 8,
        "rubric": dict(RUBRIC),
    }
    fields.update(changes)
    return Target(**fields)  # type: ignore[arg-type]


def _ballot(**changes: object) -> Ballot:
    """Build a valid ballot, with any field replaced.

    :param changes: Fields to override.
    :returns: The ballot.
    """
    fields: dict[str, object] = {
        "council_id": "c-1",
        "target_id": "zen-explicit",
        "member_id": "m-1",
        "role": "councilor.deep",
        "round": 1,
        "level": 3,
    }
    fields.update(changes)
    return Ballot(**fields)  # type: ignore[arg-type]


def _verdict(**changes: object) -> Verdict:
    """Build a valid verdict, with any field replaced.

    :param changes: Fields to override.
    :returns: The verdict.
    """
    fields: dict[str, object] = {
        "target_id": "zen-explicit",
        "council_id": "c-1",
        "level": 4,
    }
    fields.update(changes)
    return Verdict(**fields)  # type: ignore[arg-type]


class TestLevelsAndScores:
    """The rubric level is the measured value. The score is derived from it."""

    @pytest.mark.parametrize(("level", "score"), [(1, 0), (2, 25), (3, 50), (4, 75), (5, 100)])
    def test_each_level_maps_to_its_score(self, level: int, score: int) -> None:
        assert level_to_score(level) == score

    @pytest.mark.parametrize("level", [0, 6, -1, 100])
    def test_a_level_outside_the_rubric_raises(self, level: int) -> None:
        with pytest.raises(ValueError, match="rubric level must be 1 to 5"):
            level_to_score(level)

    @pytest.mark.parametrize("level", RUBRIC_LEVELS)
    def test_the_conversion_round_trips(self, level: int) -> None:
        assert score_to_level(level_to_score(level)) == level

    @pytest.mark.parametrize(
        ("score", "level"), [(0, 1), (12, 1), (13, 2), (50, 3), (88, 5), (100, 5)]
    )
    def test_a_score_maps_to_the_nearest_level(self, score: int, level: int) -> None:
        assert score_to_level(score) == level

    @pytest.mark.parametrize("score", [-1, 101])
    def test_a_score_outside_the_range_raises(self, score: int) -> None:
        with pytest.raises(ValueError, match="score must be 0 to 100"):
            score_to_level(score)

    def test_the_rubric_bounds_match_the_level_tuple(self) -> None:
        assert tuple(range(MIN_LEVEL, MAX_LEVEL + 1)) == RUBRIC_LEVELS


class TestExemption:
    """An exemption needs an owner and an expiry, or it is a silent failure."""

    def test_an_exemption_with_no_expiry_never_lapses(self) -> None:
        exemption = Exemption(reason="legacy service", approved_by="chalbersma")
        assert exemption.is_active(dt.date(2099, 1, 1)) is True

    def test_an_exemption_applies_on_its_last_day(self) -> None:
        exemption = Exemption(
            reason="legacy service", approved_by="chalbersma", until=dt.date(2026, 12, 7)
        )
        assert exemption.is_active(dt.date(2026, 12, 7)) is True

    def test_an_exemption_lapses_the_next_day(self) -> None:
        exemption = Exemption(
            reason="legacy service", approved_by="chalbersma", until=dt.date(2026, 12, 7)
        )
        assert exemption.is_active(dt.date(2026, 12, 8)) is False

    def test_an_exemption_needs_an_approver(self) -> None:
        with pytest.raises(ValidationError):
            Exemption(reason="because", approved_by="")


class TestTargetScore:
    """The score is derived, never supplied."""

    def test_the_score_follows_the_level(self) -> None:
        assert TargetScore(target_id="a-b", level=4).score == 75

    def test_a_supplied_score_cannot_contradict_the_level(self) -> None:
        score = TargetScore(target_id="a-b", level=2, score=99)
        assert score.score == 25

    def test_a_level_outside_the_rubric_fails_validation(self) -> None:
        with pytest.raises(ValidationError):
            TargetScore(target_id="a-b", level=9)


class TestScorecard:
    """The promotion rule is a quorum with hysteresis, not a unanimity requirement."""

    @staticmethod
    def _card(*scores: TargetScore) -> Scorecard:
        return Scorecard(cycle_id="cy-1", project_id="sodbreak", maturity=3, scores=list(scores))

    def test_a_score_at_the_pass_level_passes(self) -> None:
        card = self._card(TargetScore(target_id="a-b", level=4))
        assert len(card.passing(4)) == 1

    def test_a_score_below_the_pass_level_does_not_pass(self) -> None:
        card = self._card(TargetScore(target_id="a-b", level=3))
        assert card.passing(4) == []

    def test_an_exempt_target_counts_as_passing(self) -> None:
        card = self._card(TargetScore(target_id="a-b", level=1, status=ComplianceStatus.EXEMPT))
        assert card.quorum(4) == 1.0

    def test_the_quorum_is_the_passing_share(self) -> None:
        card = self._card(
            TargetScore(target_id="a-b", level=5, status=ComplianceStatus.PASS),
            TargetScore(target_id="c-d", level=5, status=ComplianceStatus.PASS),
            TargetScore(target_id="e-f", level=5, status=ComplianceStatus.PASS),
            TargetScore(target_id="g-h", level=2, status=ComplianceStatus.FAIL),
        )
        assert card.quorum(4) == 0.75

    def test_an_empty_scorecard_reaches_no_quorum(self) -> None:
        assert self._card().quorum(4) == 0.0

    def test_an_empty_scorecard_has_no_mean(self) -> None:
        assert self._card().mean_score() == 0.0

    def test_a_failing_target_blocks_whatever_the_quorum_says(self) -> None:
        card = self._card(
            TargetScore(target_id="a-b", level=5, status=ComplianceStatus.PASS),
            TargetScore(target_id="c-d", level=1, status=ComplianceStatus.FAIL),
        )
        assert [score.target_id for score in card.blocking_failures()] == ["c-d"]

    def test_an_exempt_target_is_not_a_blocking_failure(self) -> None:
        card = self._card(TargetScore(target_id="a-b", level=1, status=ComplianceStatus.EXEMPT))
        assert card.blocking_failures() == []

    def test_a_cached_score_is_not_fresh(self) -> None:
        card = self._card(
            TargetScore(target_id="a-b", level=5, cached=True),
            TargetScore(target_id="c-d", level=5, cached=False),
        )
        assert [score.target_id for score in card.fresh()] == ["c-d"]

    def test_the_mean_averages_the_derived_scores(self) -> None:
        card = self._card(
            TargetScore(target_id="a-b", level=1),
            TargetScore(target_id="c-d", level=5),
        )
        assert card.mean_score() == 50.0


class TestTarget:
    """A target with an unanchored rubric level must not load."""

    def test_a_complete_target_validates(self) -> None:
        assert _target().maturity == 8

    def test_the_rubric_renders_in_level_order(self) -> None:
        lines = _target().rubric_text().splitlines()
        assert lines[0].startswith("1. ")
        assert lines[-1].startswith("5. ")

    def test_an_anchor_reads_back_by_level(self) -> None:
        assert _target().anchor(5) == RUBRIC[5]

    def test_an_unknown_level_names_the_known_ones(self) -> None:
        with pytest.raises(KeyError, match="Levels: 1, 2, 3, 4, 5"):
            _target().anchor(9)

    def test_a_missing_rubric_anchor_fails_validation(self) -> None:
        partial = {level: text for level, text in RUBRIC.items() if level != 3}
        with pytest.raises(ValidationError, match=r"missing an anchor for level \[3\]"):
            _target(rubric=partial)

    def test_an_extra_rubric_level_fails_validation(self) -> None:
        with pytest.raises(ValidationError, match="outside 1 to 5"):
            _target(rubric={**RUBRIC, 6: "beyond the rubric"})

    def test_a_blank_rubric_anchor_fails_validation(self) -> None:
        with pytest.raises(ValidationError, match=r"anchor is empty for level \[2\]"):
            _target(rubric={**RUBRIC, 2: "   "})

    @pytest.mark.parametrize("bad", ["Owasp-A09", "owasp a09", "owasp/a09", "-owasp", "ab"])
    def test_a_malformed_id_fails_validation(self, bad: str) -> None:
        with pytest.raises(ValidationError):
            _target(id=bad)

    def test_the_tags_normalize_to_lowercase(self) -> None:
        assert _target(tags=[" Security ", "OBSERVABILITY", "  "]).tags == [
            "security",
            "observability",
        ]

    def test_an_enforced_target_is_active_at_its_own_maturity(self) -> None:
        assert _target(maturity=3).is_active(3) is True

    def test_a_target_above_the_project_maturity_is_inactive(self) -> None:
        assert _target(maturity=8).is_active(3) is False

    @pytest.mark.parametrize("status", [TargetStatus.DRAFT, TargetStatus.RETIRED])
    def test_only_an_enforced_target_runs(self, status: TargetStatus) -> None:
        assert _target(maturity=1, status=status).is_active(10) is False

    def test_the_status_values_match_the_frontmatter_spelling(self) -> None:
        assert str(TargetStatus.ENFORCED) == "Enforced"

    def test_a_maturity_outside_one_to_ten_fails_validation(self) -> None:
        with pytest.raises(ValidationError):
            _target(maturity=11)


class TestEvidenceSpec:
    """The pack builder reads this, so an empty spec has to be visible."""

    def test_a_spec_with_nothing_declared_is_empty(self) -> None:
        assert EvidenceSpec().is_empty() is True

    @pytest.mark.parametrize("field", ["globs", "greps", "commands"])
    def test_any_declared_field_makes_the_spec_non_empty(self, field: str) -> None:
        assert EvidenceSpec(**{field: ["x"]}).is_empty() is False


class TestUsage:
    """Three places roll usage up, so addition has to be exact."""

    def test_an_empty_usage_costs_nothing(self) -> None:
        assert Usage().total_tokens == 0

    def test_the_token_total_adds_input_and_output(self) -> None:
        assert Usage(input_tokens=10, output_tokens=5).total_tokens == 15

    def test_addition_sums_every_field(self) -> None:
        left = Usage(requests=1, input_tokens=10, output_tokens=5, usd=0.5, seconds=2.0)
        right = Usage(requests=2, input_tokens=1, output_tokens=1, usd=0.25, seconds=1.0)
        both = left + right
        assert (both.requests, both.input_tokens, both.output_tokens) == (3, 11, 6)
        assert both.usd == 0.75
        assert both.seconds == 3.0

    def test_a_rollup_of_nothing_returns_zeros(self) -> None:
        assert Usage.total([]) == Usage()

    def test_a_rollup_sums_the_list(self) -> None:
        items = [Usage(requests=1, usd=1.0) for _ in range(3)]
        assert Usage.total(items).requests == 3

    def test_cached_tokens_roll_up_too(self) -> None:
        assert (Usage(cached_tokens=4) + Usage(cached_tokens=6)).cached_tokens == 10


class TestCitation:
    """Citation accuracy is what separates code reading from vocabulary matching."""

    def test_a_citation_with_a_line_renders_a_locator(self) -> None:
        assert Citation(path="src/a.py", line=12).locator() == "src/a.py:12"

    def test_a_citation_with_no_line_renders_the_path(self) -> None:
        assert Citation(path="src/a.py").locator() == "src/a.py"

    def test_a_line_number_below_one_fails_validation(self) -> None:
        with pytest.raises(ValidationError):
            Citation(path="src/a.py", line=0)


class TestBallot:
    """A ballot carries a level and a direction, never a number from 0 to 100."""

    def test_the_ballot_score_derives_from_the_level(self) -> None:
        assert _ballot(level=5).score == 100

    def test_a_ballot_defaults_to_the_same_direction(self) -> None:
        assert _ballot().direction is Direction.SAME

    def test_a_fresh_ballot_is_no_revision(self) -> None:
        assert _ballot().is_revision() is False

    def test_a_changed_level_is_a_revision(self) -> None:
        assert _ballot(round=2, level=4, revised_from=2).is_revision() is True

    def test_an_unchanged_level_is_no_revision(self) -> None:
        assert _ballot(round=2, level=3, revised_from=3).is_revision() is False

    def test_a_round_below_one_fails_validation(self) -> None:
        with pytest.raises(ValidationError):
            _ballot(round=0)

    @pytest.mark.parametrize("confidence", [-0.1, 1.1])
    def test_a_confidence_outside_zero_to_one_fails(self, confidence: float) -> None:
        with pytest.raises(ValidationError):
            _ballot(confidence=confidence)

    def test_the_control_member_flag_defaults_off(self) -> None:
        assert _ballot().is_control is False


class TestVerdict:
    """The recorded score is the median. The president's number sits beside it."""

    def test_the_council_score_derives_from_the_level(self) -> None:
        assert _verdict(level=4).council_score == 75

    def test_a_supplied_council_score_cannot_contradict_the_level(self) -> None:
        assert _verdict(level=2, council_score=99).council_score == 25

    def test_the_president_score_stays_as_supplied(self) -> None:
        verdict = _verdict(level=2, president_score=100, president_id="m-3")
        assert verdict.president_score == 100
        assert verdict.council_score == 25

    def test_a_verdict_defaults_to_the_median_aggregator(self) -> None:
        assert _verdict().aggregator is Aggregator.MEDIAN

    def test_a_verdict_defaults_to_the_plurality_election(self) -> None:
        assert _verdict().election is ElectionStrategy.PLURALITY

    def test_a_fresh_verdict_counts_toward_promotion(self) -> None:
        assert _verdict().counts_toward_promotion() is True

    def test_a_cached_verdict_never_counts_toward_promotion(self) -> None:
        assert _verdict(cached=True).counts_toward_promotion() is False

    def test_a_wide_gap_between_the_spreads_needs_a_look(self) -> None:
        verdict = _verdict(spread_r1=1.6, spread_final=0.2)
        assert verdict.discussion_moved_people() is True

    def test_a_narrow_gap_between_the_spreads_needs_no_look(self) -> None:
        verdict = _verdict(spread_r1=0.8, spread_final=0.4)
        assert verdict.discussion_moved_people() is False

    def test_the_threshold_is_the_callers_choice(self) -> None:
        verdict = _verdict(spread_r1=0.8, spread_final=0.4)
        assert verdict.discussion_moved_people(threshold=0.3) is True

    def test_a_negative_spread_fails_validation(self) -> None:
        with pytest.raises(ValidationError):
            _verdict(spread_r1=-1.0)

    def test_a_verdict_carries_its_dissents(self) -> None:
        verdict = _verdict(dissents=[Dissent(member_id="m-2", level=2, reason="no sink")])
        assert verdict.dissents[0].member_id == "m-2"

    def test_the_control_delta_may_be_negative(self) -> None:
        assert _verdict(control_delta=-1.5).control_delta == -1.5


class TestCouncilRun:
    """The run record is what the dashboard lists."""

    def test_a_run_records_its_shape(self) -> None:
        run = CouncilRun(
            council_id="c-1",
            target_id="zen-explicit",
            members=5,
            rounds=2,
            model_mix=["councilor.fast", "councilor.deep"],
        )
        assert run.shape_name == "default"
        assert run.usage == Usage()

    def test_a_run_needs_at_least_one_member(self) -> None:
        with pytest.raises(ValidationError):
            CouncilRun(council_id="c-1", target_id="a-b", members=0, rounds=1)


class TestTranscript:
    """One council writes one JSON Lines file, one line per event."""

    def test_every_event_type_appears_in_the_tuple(self) -> None:
        assert set(TRANSCRIPT_EVENTS) == set(TranscriptEventType)

    def test_an_event_renders_one_line_of_json(self) -> None:
        event = TranscriptEvent(
            type=TranscriptEventType.BALLOT,
            at=NOW,
            council_id="c-1",
            member_id="m-1",
            round=1,
            payload={"level": 3},
        )
        line = event.to_jsonl()
        assert "\n" not in line
        assert '"type":"ballot"' in line

    def test_a_round_below_one_fails_validation(self) -> None:
        with pytest.raises(ValidationError):
            TranscriptEvent(type=TranscriptEventType.BRIEF, at=NOW, council_id="c-1", round=0)

    def test_a_nomination_records_who_voted_for_whom(self) -> None:
        nomination = Nomination(member_id="m-1", nominee_id="m-3", reason="clearest read")
        assert nomination.nominee_id == "m-3"


class TestPlanStep:
    """The commit trailer is what joins a diff to the target it advances."""

    def test_a_step_with_targets_renders_both_trailer_lines(self) -> None:
        step = PlanStep(
            id="step-3",
            intent="Require authentication on the cycle endpoints.",
            targets=["api-authn-authz", "owasp-a01-access-control"],
        )
        assert step.commit_trailer() == (
            "Advances: api-authn-authz, owasp-a01-access-control\nPlan-Step: step-3"
        )

    def test_a_step_with_no_target_renders_the_step_line_alone(self) -> None:
        step = PlanStep(id="step-1", intent="Add the module docstring.")
        assert step.commit_trailer() == "Plan-Step: step-1"

    def test_a_step_defaults_to_low_risk(self) -> None:
        assert PlanStep(id="step-1", intent="Rename a variable.").risk is Risk.LOW

    def test_a_step_needs_an_intent(self) -> None:
        with pytest.raises(ValidationError):
            PlanStep(id="step-1", intent="")


class TestPlan:
    """A duplicate step id would make the audit trail ambiguous."""

    @staticmethod
    def _plan(*steps: PlanStep) -> Plan:
        return Plan(cycle_id="cy-1", steps=list(steps))

    def test_a_step_reads_back_by_id(self) -> None:
        plan = self._plan(PlanStep(id="step-1", intent="Do the thing."))
        assert plan.step("step-1").intent == "Do the thing."

    def test_an_unknown_step_id_names_the_known_ones(self) -> None:
        plan = self._plan(PlanStep(id="step-1", intent="Do the thing."))
        with pytest.raises(KeyError, match="Steps: step-1"):
            plan.step("step-9")

    def test_an_empty_plan_says_so_when_a_step_is_missing(self) -> None:
        with pytest.raises(KeyError, match="Steps: none"):
            self._plan().step("step-1")

    def test_a_duplicate_step_id_fails_validation(self) -> None:
        with pytest.raises(ValidationError, match="duplicate step id"):
            self._plan(
                PlanStep(id="step-1", intent="First."),
                PlanStep(id="step-1", intent="Second."),
            )

    def test_the_steps_for_one_target_come_back_in_plan_order(self) -> None:
        plan = self._plan(
            PlanStep(id="step-1", intent="A.", targets=["zen-simple"]),
            PlanStep(id="step-2", intent="B.", targets=["zen-explicit"]),
            PlanStep(id="step-3", intent="C.", targets=["zen-simple"]),
        )
        assert [step.id for step in plan.steps_for_target("zen-simple")] == [
            "step-1",
            "step-3",
        ]

    def test_the_target_list_holds_no_repeat(self) -> None:
        plan = self._plan(
            PlanStep(id="step-1", intent="A.", targets=["zen-simple", "zen-explicit"]),
            PlanStep(id="step-2", intent="B.", targets=["zen-simple"]),
        )
        assert plan.targets() == ["zen-explicit", "zen-simple"]

    def test_a_sound_plan_reports_no_unresolved_dependency(self) -> None:
        plan = self._plan(
            PlanStep(id="step-1", intent="A."),
            PlanStep(id="step-2", intent="B.", depends_on=["step-1"]),
        )
        assert plan.unresolved_dependencies() == {}

    def test_a_dependency_on_a_missing_step_is_reported(self) -> None:
        plan = self._plan(
            PlanStep(id="step-1", intent="A.", depends_on=["step-0", "step-9"]),
        )
        assert plan.unresolved_dependencies() == {"step-1": ["step-0", "step-9"]}


class TestStageRecord:
    """The record holds the blob key, so the record stays small."""

    def test_an_unfinished_stage_has_no_elapsed_time(self) -> None:
        record = StageRecord(cycle_id="cy-1", index=0, stage=Stage.IMPROVE)
        assert record.elapsed_seconds() is None

    def test_a_started_stage_with_no_end_has_no_elapsed_time(self) -> None:
        record = StageRecord(cycle_id="cy-1", index=0, stage=Stage.IMPROVE, started_at=NOW)
        assert record.elapsed_seconds() is None

    def test_a_finished_stage_reports_its_wall_time(self) -> None:
        record = StageRecord(
            cycle_id="cy-1",
            index=0,
            stage=Stage.IMPROVE,
            started_at=NOW,
            finished_at=NOW + dt.timedelta(seconds=90),
        )
        assert record.elapsed_seconds() == 90.0

    def test_a_negative_index_fails_validation(self) -> None:
        with pytest.raises(ValidationError):
            StageRecord(cycle_id="cy-1", index=-1, stage=Stage.ACT)


class TestAContinuationRecord:
    """The transcript label is the only record of who asked for a run.

    ``max_act_runs`` bounds an autonomous retry loop. A turn a person asked for is not a
    loop, so the budget reads this flag and skips the record.
    """

    @staticmethod
    def _record(**labels: str) -> StageRecord:
        return StageRecord(cycle_id="cy-1", index=0, stage=Stage.ACT, blob_keys=dict(labels))

    def test_a_record_with_no_blob_key_is_not_a_continuation(self) -> None:
        assert self._record().is_continuation() is False

    def test_an_ordinary_transcript_is_not_a_continuation(self) -> None:
        assert self._record(transcript="transcripts/cy-1/act.jsonl").is_continuation() is False

    def test_a_labeled_turn_is_a_continuation(self) -> None:
        record = self._record(**{f"{CONTINUE_LABEL}1": "transcripts/cy-1/act-c1.jsonl"})
        assert record.is_continuation() is True

    def test_a_turn_beside_a_diff_is_still_a_continuation(self) -> None:
        """A turn writes a diff too, so the flag cannot depend on the key count."""
        record = self._record(
            **{f"{CONTINUE_LABEL}2": "transcripts/cy-1/act-c2.jsonl"},
            diff="diffs/cy-1/step-1.patch",
        )
        assert record.is_continuation() is True


class TestTheCycleConversation:
    """A turn re-opens the newest conversation an Act run saved."""

    @staticmethod
    def _cycle(*stages: StageRecord) -> Cycle:
        return Cycle(id="cy-1", project_id="sodbreak", maturity=1, stages=list(stages))

    @staticmethod
    def _act(index: int, conversation_id: str | None) -> StageRecord:
        return StageRecord(
            cycle_id="cy-1",
            index=index,
            stage=Stage.ACT,
            conversation_id=conversation_id,
        )

    def test_a_cycle_with_no_stage_holds_no_conversation(self) -> None:
        assert self._cycle().conversation_id() is None

    def test_an_act_run_that_saved_none_holds_no_conversation(self) -> None:
        """A dry run calls no model, so it opens no conversation."""
        assert self._cycle(self._act(0, None)).conversation_id() is None

    def test_the_saved_conversation_comes_back(self) -> None:
        assert self._cycle(self._act(0, "conv-1")).conversation_id() == "conv-1"

    def test_the_newest_act_run_wins(self) -> None:
        """A retry and an answered approval each write their own record."""
        cycle = self._cycle(self._act(0, "conv-1"), self._act(1, "conv-2"))
        assert cycle.conversation_id() == "conv-2"

    def test_a_later_run_that_saved_none_does_not_hide_an_earlier_one(self) -> None:
        """A refused run saves nothing, and the conversation before it still exists."""
        cycle = self._cycle(self._act(0, "conv-1"), self._act(1, None))
        assert cycle.conversation_id() == "conv-1"

    def test_another_stage_is_ignored(self) -> None:
        plan = StageRecord(cycle_id="cy-1", index=1, stage=Stage.PLAN, conversation_id="conv-plan")
        cycle = self._cycle(self._act(0, "conv-1"), plan)
        assert cycle.conversation_id() == "conv-1"


class TestTheTokenLimitFlag:
    """A limited run returns normally, so the flag has to be derived.

    ``WrapUpAtLimits`` makes an Act run that reaches its token ceiling return a partial
    report. Nothing raises, no ``stopped`` event is written, and the stage reads ``failed``
    because the plan steps failed. So the share is the only evidence left.
    """

    @staticmethod
    def _record(**changes: object) -> StageRecord:
        fields: dict[str, object] = {"cycle_id": "cy-1", "index": 2, "stage": Stage.ACT}
        fields.update(changes)
        return StageRecord(**fields)  # type: ignore[arg-type]

    def test_a_record_with_no_allowance_reports_no_share(self) -> None:
        """An old record carries no allowance, so the page shows nothing rather than a zero."""
        assert self._record().token_share() is None

    def test_a_record_with_no_allowance_never_reads_limited(self) -> None:
        assert self._record().hit_token_limit() is False

    def test_a_zero_allowance_reports_no_share(self) -> None:
        """A stage the budget refused ran nothing, so there is no share to report."""
        assert self._record(token_limit=0).token_share() is None

    def test_the_share_divides_what_it_used_by_what_it_had(self) -> None:
        record = self._record(token_limit=1_000, usage=Usage(input_tokens=400, output_tokens=100))
        assert record.token_share() == 0.5

    def test_a_stage_that_used_its_whole_allowance_reads_limited(self) -> None:
        """One observed Act run finished at 0.9928 of its allowance."""
        record = self._record(token_limit=1_966_505, usage=Usage(input_tokens=1_952_359))
        assert record.hit_token_limit() is True

    def test_a_stage_that_used_little_does_not_read_limited(self) -> None:
        record = self._record(token_limit=1_000_000, usage=Usage(input_tokens=33_495))
        assert record.hit_token_limit() is False

    def test_the_threshold_is_the_boundary_itself(self) -> None:
        """At the share exactly, the stage counts as limited rather than as fine."""
        record = self._record(
            token_limit=10_000,
            usage=Usage(input_tokens=int(10_000 * TOKEN_LIMIT_SHARE)),
        )
        assert record.hit_token_limit() is True

    def test_the_threshold_leaves_room_for_a_busy_stage(self) -> None:
        """A stage that merely did a lot of work must not trip the flag."""
        assert 0.5 < TOKEN_LIMIT_SHARE < 1.0

    def test_a_negative_allowance_fails_validation(self) -> None:
        with pytest.raises(ValidationError):
            StageRecord(cycle_id="cy-1", index=0, stage=Stage.ACT, token_limit=-1)


class TestCycle:
    """The engine walks the stages in one fixed order."""

    @staticmethod
    def _cycle(*stages: StageRecord, **changes: object) -> Cycle:
        fields: dict[str, object] = {
            "id": "cy-1",
            "project_id": "sodbreak",
            "maturity": 2,
            "stages": list(stages),
        }
        fields.update(changes)
        return Cycle(**fields)  # type: ignore[arg-type]

    @staticmethod
    def _stage(stage: Stage, status: StageStatus, **changes: object) -> StageRecord:
        fields: dict[str, object] = {
            "cycle_id": "cy-1",
            "index": STAGE_ORDER.index(stage),
            "stage": stage,
            "status": status,
        }
        fields.update(changes)
        return StageRecord(**fields)  # type: ignore[arg-type]

    def test_the_stage_order_holds_the_four_stages(self) -> None:
        assert STAGE_ORDER == (Stage.IMPROVE, Stage.PLAN, Stage.ACT, Stage.OBSERVE)

    def test_a_new_cycle_starts_at_improve(self) -> None:
        assert self._cycle().next_stage() is Stage.IMPROVE

    def test_a_done_stage_advances_the_cycle(self) -> None:
        cycle = self._cycle(self._stage(Stage.IMPROVE, StageStatus.DONE))
        assert cycle.next_stage() is Stage.PLAN

    def test_a_skipped_stage_advances_the_cycle_too(self) -> None:
        cycle = self._cycle(
            self._stage(Stage.IMPROVE, StageStatus.DONE),
            self._stage(Stage.PLAN, StageStatus.SKIPPED),
        )
        assert cycle.next_stage() is Stage.ACT

    def test_a_failed_stage_does_not_advance_the_cycle(self) -> None:
        cycle = self._cycle(self._stage(Stage.IMPROVE, StageStatus.FAILED))
        assert cycle.next_stage() is Stage.IMPROVE

    def test_a_cycle_with_every_stage_done_has_no_next_stage(self) -> None:
        cycle = self._cycle(*(self._stage(stage, StageStatus.DONE) for stage in STAGE_ORDER))
        assert cycle.next_stage() is None

    def test_a_stage_record_reads_back_by_stage(self) -> None:
        cycle = self._cycle(self._stage(Stage.ACT, StageStatus.RUNNING))
        found = cycle.stage_record(Stage.ACT)
        assert found is not None
        assert found.status is StageStatus.RUNNING

    def test_a_stage_record_reads_back_from_behind_another_stage(self) -> None:
        """The lookup walks past a stage it does not want rather than reading index zero."""
        cycle = self._cycle(
            self._stage(Stage.IMPROVE, StageStatus.DONE),
            self._stage(Stage.ACT, StageStatus.RUNNING),
        )
        found = cycle.stage_record(Stage.ACT)
        assert found is not None
        assert found.status is StageStatus.RUNNING

    def test_a_stage_that_never_ran_reads_back_as_none(self) -> None:
        assert self._cycle().stage_record(Stage.ACT) is None

    def test_a_stage_missing_from_a_populated_cycle_reads_back_as_none(self) -> None:
        cycle = self._cycle(self._stage(Stage.IMPROVE, StageStatus.DONE))
        assert cycle.stage_record(Stage.ACT) is None

    def test_the_cycle_usage_sums_every_stage(self) -> None:
        cycle = self._cycle(
            self._stage(Stage.IMPROVE, StageStatus.DONE, usage=Usage(requests=10)),
            self._stage(Stage.PLAN, StageStatus.DONE, usage=Usage(requests=3)),
        )
        assert cycle.usage().requests == 13

    @pytest.mark.parametrize("status", [CycleStatus.DONE, CycleStatus.FAILED])
    def test_a_done_or_failed_cycle_is_finished(self, status: CycleStatus) -> None:
        assert self._cycle(status=status).is_finished() is True

    @pytest.mark.parametrize(
        "status", [CycleStatus.PENDING, CycleStatus.RUNNING, CycleStatus.BLOCKED]
    )
    def test_any_other_status_is_not_finished(self, status: CycleStatus) -> None:
        assert self._cycle(status=status).is_finished() is False

    def test_a_dry_run_cycle_says_so(self) -> None:
        assert self._cycle(dry_run=True).dry_run is True

    def test_a_cycle_with_no_limited_stage_lists_none(self) -> None:
        cycle = self._cycle(
            self._stage(
                Stage.PLAN,
                StageStatus.DONE,
                token_limit=1_000_000,
                usage=Usage(input_tokens=33_495),
            ),
        )
        assert cycle.limited_stages() == []

    def test_a_cycle_lists_the_stage_that_ran_out_of_tokens(self) -> None:
        """The page reads this rather than calling the method through ``selectattr``.

        Jinja hands ``selectattr`` the bound method rather than its result, so every stage
        would read as limited and the banner would always show.
        """
        act = self._stage(
            Stage.ACT,
            StageStatus.FAILED,
            token_limit=1_000_000,
            usage=Usage(input_tokens=999_000),
        )
        cycle = self._cycle(self._stage(Stage.PLAN, StageStatus.DONE), act)
        assert cycle.limited_stages() == [act]


class TestLease:
    """A lease carries a timeout, so a crashed worker releases its issue."""

    @staticmethod
    def _lease(seconds: int = 3600) -> Lease:
        return Lease(
            owner="worker-1",
            acquired_at=NOW,
            expires_at=NOW + dt.timedelta(seconds=seconds),
        )

    def test_a_live_lease_has_not_lapsed(self) -> None:
        assert self._lease().is_expired(NOW) is False

    def test_a_lease_lapses_on_its_expiry(self) -> None:
        assert self._lease().is_expired(NOW + dt.timedelta(seconds=3600)) is True

    def test_a_live_lease_reports_its_remaining_time(self) -> None:
        assert self._lease().seconds_left(NOW) == 3600.0

    def test_a_lapsed_lease_reports_no_remaining_time(self) -> None:
        assert self._lease().seconds_left(NOW + dt.timedelta(days=1)) == 0.0

    def test_a_renewal_keeps_the_owner_and_the_acquisition_time(self) -> None:
        renewed = self._lease().renewed(NOW + dt.timedelta(seconds=1800), 3600)
        assert renewed.owner == "worker-1"
        assert renewed.acquired_at == NOW

    def test_a_renewal_pushes_the_expiry_out(self) -> None:
        later = NOW + dt.timedelta(seconds=1800)
        renewed = self._lease().renewed(later, 3600)
        assert renewed.expires_at == later + dt.timedelta(seconds=3600)


class TestWorkItem:
    """Every text field here is untrusted input, because anyone can comment on an issue."""

    @staticmethod
    def _item(**changes: object) -> WorkItem:
        fields: dict[str, object] = {"key": "SOD-412", "summary": "Add an audit log."}
        fields.update(changes)
        return WorkItem(**fields)  # type: ignore[arg-type]

    def test_an_unleased_item_is_claimable(self) -> None:
        assert self._item().is_claimable(NOW) is True

    def test_a_leased_item_is_not_claimable(self) -> None:
        lease = Lease(owner="w-1", acquired_at=NOW, expires_at=NOW + dt.timedelta(hours=1))
        assert self._item(lease=lease, status=WorkItemStatus.LEASED).is_claimable(NOW) is False

    def test_an_item_with_a_lapsed_lease_is_claimable_again(self) -> None:
        lease = Lease(owner="w-1", acquired_at=NOW, expires_at=NOW)
        assert self._item(lease=lease).is_claimable(NOW + dt.timedelta(hours=1)) is True

    @pytest.mark.parametrize("status", [WorkItemStatus.DONE, WorkItemStatus.FAILED])
    def test_a_finished_item_is_never_claimable(self, status: WorkItemStatus) -> None:
        assert self._item(status=status).is_claimable(NOW) is False

    def test_the_branch_name_carries_the_issue_key_and_ends_in_default(self) -> None:
        """The leaf leaves room for a person's sibling branch under the same stem."""
        assert self._item().branch_name() == "sodbreak/sod-412/default"

    def test_the_branch_prefix_is_configurable(self) -> None:
        assert self._item().branch_name("agent/") == "agent/sod-412/default"

    def test_the_prompt_joins_the_summary_and_the_description(self) -> None:
        item = self._item(description="Log every admin action.")
        assert item.prompt_text() == "Add an audit log.\n\nLog every admin action."

    def test_a_prompt_with_no_description_is_the_summary_alone(self) -> None:
        assert self._item().prompt_text() == "Add an audit log."

    def test_the_recent_cycles_read_newest_first(self) -> None:
        """``cycle_ids`` grows by append, and the page wants the other end of it."""
        item = self._item(cycle_ids=["cy-1", "cy-2", "cy-3"])
        assert item.recent_cycle_ids() == ["cy-3", "cy-2", "cy-1"]

    def test_the_recent_cycles_leave_the_stored_order_alone(self) -> None:
        """A reversal in place would change what the next write stores."""
        item = self._item(cycle_ids=["cy-1", "cy-2"])
        item.recent_cycle_ids()
        assert item.cycle_ids == ["cy-1", "cy-2"]

    def test_an_item_with_no_cycle_has_no_recent_cycle(self) -> None:
        assert self._item().recent_cycle_ids() == []

    def test_a_work_item_needs_a_key(self) -> None:
        with pytest.raises(ValidationError):
            WorkItem(key="")

    def test_the_jira_status_stays_separate_from_the_sodbreak_status(self) -> None:
        item = self._item(jira_status="Ready for Agent")
        assert item.jira_status == "Ready for Agent"
        assert item.status is WorkItemStatus.QUEUED


class TestTheStartDelay:
    """A new issue waits, because a person keeps editing one after writing it.

    The clock runs from the Jira create time, which Jira sets once and never moves. So an
    issue a person edits for two days still starts six hours after it was written.

    The delay is a second question beside :meth:`WorkItem.is_claimable`, not part of it.
    That method answers about the lease, and the work detail page prints its answer, so
    folding the delay into it would change what the page says with no edit to the page.
    """

    DELAY = 21600

    @staticmethod
    def _item(**changes: object) -> WorkItem:
        fields: dict[str, object] = {
            "key": "SOD-412",
            "summary": "Add an audit log.",
            "jira_created_at": NOW,
        }
        fields.update(changes)
        return WorkItem(**fields)  # type: ignore[arg-type]

    def test_a_fresh_issue_waits(self) -> None:
        item = self._item()
        assert item.is_held(NOW + dt.timedelta(hours=5), self.DELAY) is True

    def test_the_wait_ends_six_hours_after_jira_created_it(self) -> None:
        item = self._item()
        assert item.held_until(self.DELAY) == NOW + dt.timedelta(hours=6)

    def test_an_issue_past_its_wait_is_free(self) -> None:
        item = self._item()
        assert item.is_held(NOW + dt.timedelta(hours=7), self.DELAY) is False

    def test_the_wait_ends_on_the_second(self) -> None:
        """One second either side of the boundary, so an off by one shows up here."""
        item = self._item()
        assert item.is_held(NOW + dt.timedelta(seconds=self.DELAY - 1), self.DELAY) is True
        assert item.is_held(NOW + dt.timedelta(seconds=self.DELAY), self.DELAY) is False

    def test_a_zero_delay_holds_nothing(self) -> None:
        """This is how an operator turns the feature off."""
        item = self._item()
        assert item.is_held(NOW, 0) is False
        assert item.held_until(0) is None

    def test_a_waived_delay_holds_nothing(self) -> None:
        """A person pressed the button, so the issue starts on the next poll."""
        item = self._item(skip_start_delay=True)
        assert item.is_held(NOW, self.DELAY) is False
        assert item.held_until(self.DELAY) is None

    def test_an_issue_with_no_create_time_holds_nothing(self) -> None:
        """The fail open rule. Jira always sets created, so an absent value is a fault.

        A frozen queue is the worse failure. Failing closed would stop every claim on one
        parse bug, and an unattended worker would look healthy while doing nothing. This
        also makes the rollout correct, because every item already stored carries no create
        time and each one is older than the delay.
        """
        item = self._item(jira_created_at=None)
        assert item.is_held(NOW, self.DELAY) is False
        assert item.held_until(self.DELAY) is None

    def test_a_naive_create_time_reads_as_utc(self) -> None:
        """A comparison between a naive time and a zone aware clock raises in Python."""
        item = self._item(jira_created_at=NOW.replace(tzinfo=None))
        assert item.is_held(NOW + dt.timedelta(hours=1), self.DELAY) is True

    def test_the_wait_still_reads_after_it_ends(self) -> None:
        """A page prints when the issue became claimable, so this answers past the end."""
        item = self._item()
        assert item.held_until(self.DELAY) == NOW + dt.timedelta(hours=6)
        assert item.is_held(NOW + dt.timedelta(days=1), self.DELAY) is False

    def test_a_held_item_is_still_claimable(self) -> None:
        """The two questions stay apart. The queue asks both, and the page prints one."""
        item = self._item()
        assert item.is_claimable(NOW) is True
        assert item.is_held(NOW, self.DELAY) is True

    def test_a_new_item_waives_nothing_by_default(self) -> None:
        assert self._item().skip_start_delay is False


class TestQuestion:
    """A question is how the loop reaches a person, and both queues show one list."""

    @staticmethod
    def _question(**changes: object) -> Question:
        fields: dict[str, object] = {
            "id": "q-1",
            "issue_key": "SOD-412",
            "text": "Should the agent push this branch?",
        }
        fields.update(changes)
        return Question(**fields)  # type: ignore[arg-type]

    def test_a_new_question_is_open(self) -> None:
        assert self._question().is_open(NOW) is True

    def test_a_question_with_no_expiry_stays_open(self) -> None:
        assert self._question().is_open(NOW + dt.timedelta(days=365)) is True

    def test_an_expired_question_is_not_open(self) -> None:
        question = self._question(expires_at=NOW)
        assert question.is_open(NOW + dt.timedelta(seconds=1)) is False

    @pytest.mark.parametrize(
        "status", [QuestionStatus.ANSWERED, QuestionStatus.EXPIRED, QuestionStatus.WITHDRAWN]
    )
    def test_any_status_other_than_open_closes_the_question(self, status: QuestionStatus) -> None:
        assert self._question(status=status).is_open(NOW) is False

    def test_an_answer_records_who_answered_and_when(self) -> None:
        answered = self._question().answered("yes", "chalbersma", NOW)
        assert answered.status is QuestionStatus.ANSWERED
        assert answered.answer == "yes"
        assert answered.answered_by == "chalbersma"
        assert answered.answered_at == NOW

    def test_an_answer_leaves_the_original_untouched(self) -> None:
        question = self._question()
        question.answered("yes", "chalbersma", NOW)
        assert question.status is QuestionStatus.OPEN

    def test_an_offered_option_is_accepted(self) -> None:
        question = self._question(options=["approve", "deny"])
        assert question.answered("deny", "chalbersma", NOW).answer == "deny"

    def test_an_answer_outside_the_options_raises(self) -> None:
        question = self._question(options=["approve", "deny"])
        with pytest.raises(ValueError, match="is not an option"):
            question.answered("maybe", "chalbersma", NOW)

    def test_a_question_defaults_to_a_clarification(self) -> None:
        assert self._question().kind is QuestionKind.CLARIFICATION

    def test_an_approval_question_carries_its_step(self) -> None:
        question = self._question(kind=QuestionKind.APPROVAL, step_id="step-3")
        assert question.kind is QuestionKind.APPROVAL
        assert question.step_id == "step-3"


class TestTheIssueInABranch:
    """Four branch shapes name one issue, and nothing else does."""

    @pytest.mark.parametrize(
        "branch",
        [
            "sodbreak/sod-412/default",
            "sodbreak/sod-412/jane",
            "sodbreak/sod-412-jane-tests",
            "sodbreak/sod-412",
            "sodbreak/SOD-412/Jane",
        ],
    )
    def test_every_shape_names_the_issue(self, branch: str) -> None:
        assert issue_key_of_branch(branch) == "SOD-412"
        assert is_issue_branch(branch, "sod-412") is True

    @pytest.mark.parametrize(
        "branch",
        ["main", "feature/sod-412", "sodbreak/cy-20261231T010203-abcdef", "sodbreak/sod-4120/x"],
    )
    def test_another_branch_names_no_such_issue(self, branch: str) -> None:
        assert is_issue_branch(branch, "SOD-412") is False

    def test_the_key_is_read_whole(self) -> None:
        """``is-5316/x`` is IS-5316 and never IS-53, because the digits are read greedily."""
        assert issue_key_of_branch("sodbreak/is-5316/x") == "IS-5316"
        assert is_issue_branch("sodbreak/is-5316/x", "IS-53") is False

    def test_another_prefix_is_honoured(self) -> None:
        assert issue_key_of_branch("agent/sod-412/default", "agent/") == "SOD-412"
        assert issue_key_of_branch("sodbreak/sod-412/default", "agent/") is None
