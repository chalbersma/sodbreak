"""Cover the aggregator.

Three behaviors here carry the experiment, so each one gets its own assertion rather than
riding along inside a larger test. An even council rounds its median down. The round one
spread is measured before the discussion. The control member's distance from the final
level is recorded.
"""

from __future__ import annotations

import datetime as dt

import pytest

from sodbreak.config import Aggregator, ElectionStrategy
from sodbreak.councils.aggregate import (
    EmptyCouncilError,
    build_verdict,
    control_delta,
    dissents_from,
    final_round,
    median_level,
    president_level,
    spread,
    status_for,
)
from sodbreak.models.council import Ballot, Citation
from sodbreak.models.score import ComplianceStatus, Direction, Exemption


def ballot(
    member_id: str,
    level: int,
    *,
    round_number: int = 1,
    confidence: float = 0.5,
    is_control: bool = False,
    rationale: str = "because",
) -> Ballot:
    """Build one ballot for a test.

    :param member_id: The member that cast it.
    :param level: The rubric level.
    :param round_number: The round, counting from one.
    :param confidence: How sure the member said it was.
    :param is_control: This member skipped the discussion.
    :param rationale: The reasoning text.
    :returns: The ballot.
    """
    return Ballot(
        council_id="c1",
        target_id="demo-target",
        member_id=member_id,
        role="councilor.fast",
        round=round_number,
        level=level,
        confidence=confidence,
        rationale=rationale,
        is_control=is_control,
    )


class TestTheFinalRound:
    """Reduce every ballot to one position per member."""

    def test_the_latest_round_wins(self) -> None:
        """A member that revised its level holds the revised one."""
        ballots = [
            ballot("m1", 2),
            ballot("m1", 4, round_number=2),
            ballot("m2", 3),
        ]
        assert [(item.member_id, item.level) for item in final_round(ballots)] == [
            ("m1", 4),
            ("m2", 3),
        ]

    def test_the_control_member_keeps_its_round_one_level(self) -> None:
        """The control skips the discussion, so its only ballot is its position."""
        ballots = [ballot("m1", 5, round_number=2), ballot("m2", 1, is_control=True)]
        levels = {item.member_id: item.level for item in final_round(ballots)}
        assert levels == {"m1": 5, "m2": 1}

    def test_an_out_of_order_list_still_picks_the_latest(self) -> None:
        """A blob store read may return the rounds in any order."""
        ballots = [ballot("m1", 4, round_number=2), ballot("m1", 2)]
        assert final_round(ballots)[0].level == 4

    def test_the_order_is_the_member_id(self) -> None:
        """A stable order keeps a transcript and a dissent list reproducible."""
        ballots = [ballot("m3", 1), ballot("m1", 2), ballot("m2", 3)]
        assert [item.member_id for item in final_round(ballots)] == ["m1", "m2", "m3"]


class TestTheMedian:
    """Turn a set of levels into one integer."""

    def test_an_odd_council_takes_the_middle(self) -> None:
        """The common case."""
        assert median_level([ballot("m1", 2), ballot("m2", 4), ballot("m3", 5)]) == 4

    def test_an_even_council_rounds_down(self) -> None:
        """The two errors are not symmetric, so a split vote takes the lower level.

        Rounding 3, 3, 4, 4 up to 4 would call the project compliant on a tie.
        """
        ballots = [ballot("m1", 3), ballot("m2", 3), ballot("m3", 4), ballot("m4", 4)]
        assert median_level(ballots) == 3

    def test_one_ballot_is_its_own_median(self) -> None:
        """A council that lost four members still produces a number."""
        assert median_level([ballot("m1", 2)]) == 2

    def test_no_ballot_raises(self) -> None:
        """An empty council is a run failure, not a level of 1."""
        with pytest.raises(EmptyCouncilError, match="zero ballots"):
            median_level([])


class TestTheSpread:
    """Measure how far apart the members sit."""

    def test_full_agreement_is_zero(self) -> None:
        """Three members at one level disagree by nothing."""
        assert spread([ballot("m1", 3), ballot("m2", 3), ballot("m3", 3)]) == 0.0

    def test_one_ballot_is_zero(self) -> None:
        """A population deviation of one value is undefined, so the guard returns zero."""
        assert spread([ballot("m1", 3)]) == 0.0

    def test_no_ballot_is_zero(self) -> None:
        """A failed council records a spread rather than raising."""
        assert spread([]) == 0.0

    def test_the_measure_is_the_population_deviation(self) -> None:
        """A sample deviation would make two council sizes incomparable.

        Levels 1 and 5 sit 2.0 from their mean under the population form, and about 2.83
        under the sample form. The sweep compares sizes, so the population form is right.
        """
        assert spread([ballot("m1", 1), ballot("m2", 5)]) == pytest.approx(2.0)


class TestTheControlDelta:
    """Measure what the discussion was worth."""

    def test_no_control_member_records_nothing(self) -> None:
        """A shape may turn the control off, and zero would read as agreement."""
        assert control_delta([ballot("m1", 3)], 3) is None

    def test_the_delta_is_the_control_less_the_final(self) -> None:
        """A control below the council means the discussion raised the level."""
        ballots = [ballot("m1", 4, round_number=2), ballot("m2", 2, is_control=True)]
        assert control_delta(ballots, 4) == pytest.approx(-2.0)

    def test_the_latest_control_ballot_wins(self) -> None:
        """A control member that somehow voted twice holds its last position."""
        ballots = [
            ballot("m2", 2, is_control=True),
            ballot("m2", 3, round_number=2, is_control=True),
        ]
        assert control_delta(ballots, 3) == pytest.approx(0.0)


class TestThePresidentLevel:
    """Read the president's own number, for the record beside the median."""

    def test_no_president_records_nothing(self) -> None:
        """A council may fail its election, and the verdict still records a level."""
        assert president_level([ballot("m1", 3)], None) is None

    def test_a_president_with_no_ballot_records_nothing(self) -> None:
        """A caller may name a member that never voted."""
        assert president_level([ballot("m1", 3)], "m9") is None

    def test_the_latest_ballot_wins(self) -> None:
        """A president that revised its level holds the revised one."""
        ballots = [ballot("m1", 2), ballot("m1", 5, round_number=2)]
        assert president_level(ballots, "m1") == 5


class TestTheStatus:
    """Decide whether one level counts as a pass."""

    def test_a_level_at_the_pass_level_passes(self) -> None:
        """The boundary is inclusive, which the configuration comment states."""
        assert status_for(4, 4) is ComplianceStatus.PASS

    def test_a_level_below_the_pass_level_fails(self) -> None:
        """The common case."""
        assert status_for(3, 4) is ComplianceStatus.FAIL

    def test_an_active_exemption_wins_over_the_level(self) -> None:
        """This is what the exempt state is for."""
        exemption = Exemption(
            reason="the vendor cannot support it yet",
            approved_by="a-human",
            until=dt.date(2030, 1, 1),
        )
        status = status_for(1, 4, exemption, dt.date(2029, 1, 1))
        assert status is ComplianceStatus.EXEMPT

    def test_a_lapsed_exemption_does_not(self) -> None:
        """An exemption expires rather than persists."""
        exemption = Exemption(
            reason="the vendor cannot support it yet",
            approved_by="a-human",
            until=dt.date(2020, 1, 1),
        )
        assert status_for(1, 4, exemption, dt.date(2029, 1, 1)) is ComplianceStatus.FAIL

    def test_the_date_defaults_to_today(self) -> None:
        """A caller that passes no date gets today in UTC, not a crash."""
        exemption = Exemption(reason="r", approved_by="a-human", until=None)
        assert status_for(1, 4, exemption) is ComplianceStatus.EXEMPT


class TestTheDissents:
    """Record who disagreed with the adopted level."""

    def test_only_the_members_that_disagreed_appear(self) -> None:
        """A member that held the adopted level did not dissent."""
        ballots = [ballot("m1", 3), ballot("m2", 5, rationale="it is fine")]
        dissents = dissents_from(ballots, 3)
        assert [(item.member_id, item.level, item.reason) for item in dissents] == [
            ("m2", 5, "it is fine")
        ]

    def test_full_agreement_records_no_dissent(self) -> None:
        """The usual outcome on a clean target."""
        assert dissents_from([ballot("m1", 4), ballot("m2", 4)], 4) == []


class TestTheVerdictBuilder:
    """Assemble the verdict from the ballots and the president's text."""

    def test_the_median_aggregator_records_the_median(self) -> None:
        """The default. A president is one sample, so it does not set the number."""
        ballots = [ballot("m1", 2), ballot("m2", 4), ballot("m3", 5)]
        verdict = build_verdict(
            target_id="demo-target",
            council_id="c1",
            ballots=ballots,
            round_one=ballots,
            aggregator=Aggregator.MEDIAN,
            election=ElectionStrategy.PLURALITY,
            pass_level=4,
            president_id="m1",
            reason="the rationale",
            recommendations=["add a logger"],
            citations=[Citation(path="a.py", line=3, quote="x")],
            direction=Direction.BETTER,
            evidence_hash="abc",
            transcript_key="transcripts/c1.jsonl",
        )
        assert verdict.level == 4
        assert verdict.council_score == 75
        assert verdict.president_score == 25
        assert verdict.status is ComplianceStatus.PASS
        assert verdict.direction is Direction.BETTER
        assert [item.member_id for item in verdict.dissents] == ["m1", "m3"]
        assert verdict.evidence_hash == "abc"
        assert verdict.transcript_key == "transcripts/c1.jsonl"

    def test_the_president_aggregator_records_the_president(self) -> None:
        """The other arm of the experiment. Both numbers stay recorded either way."""
        ballots = [ballot("m1", 2), ballot("m2", 4), ballot("m3", 5)]
        verdict = build_verdict(
            target_id="demo-target",
            council_id="c1",
            ballots=ballots,
            round_one=ballots,
            aggregator=Aggregator.PRESIDENT,
            election=ElectionStrategy.MEDIAN_BALLOT,
            pass_level=4,
            president_id="m1",
        )
        assert verdict.level == 2
        assert verdict.president_score == 25
        assert verdict.status is ComplianceStatus.FAIL

    def test_the_president_draft_level_wins_over_its_ballot(self) -> None:
        """The president reports a level in its verdict text, and that is its position."""
        ballots = [ballot("m1", 2), ballot("m2", 4), ballot("m3", 5)]
        verdict = build_verdict(
            target_id="demo-target",
            council_id="c1",
            ballots=ballots,
            round_one=ballots,
            aggregator=Aggregator.PRESIDENT,
            election=ElectionStrategy.PLURALITY,
            pass_level=4,
            president_id="m1",
            president_draft_level=5,
        )
        assert verdict.level == 5
        assert verdict.president_score == 100

    def test_the_president_aggregator_falls_back_to_the_median(self) -> None:
        """A failed election leaves no president, and the verdict still records a level."""
        ballots = [ballot("m1", 2), ballot("m2", 4), ballot("m3", 5)]
        verdict = build_verdict(
            target_id="demo-target",
            council_id="c1",
            ballots=ballots,
            round_one=ballots,
            aggregator=Aggregator.PRESIDENT,
            election=ElectionStrategy.PLURALITY,
            pass_level=4,
        )
        assert verdict.level == 4
        assert verdict.president_score is None

    def test_the_two_spreads_are_recorded_apart(self) -> None:
        """Discussion makes models agree, and agreement is not accuracy.

        So the round one spread is the honest signal, and the final spread sits beside it.
        """
        round_one = [ballot("m1", 1), ballot("m2", 5), ballot("m3", 3)]
        later = [
            ballot("m1", 3, round_number=2),
            ballot("m2", 3, round_number=2),
            ballot("m3", 3, round_number=2),
        ]
        verdict = build_verdict(
            target_id="demo-target",
            council_id="c1",
            ballots=round_one + later,
            round_one=round_one,
            aggregator=Aggregator.MEDIAN,
            election=ElectionStrategy.PLURALITY,
            pass_level=4,
        )
        assert verdict.spread_r1 > 0.0
        assert verdict.spread_final == 0.0
        assert verdict.discussion_moved_people() is True

    def test_an_absent_round_one_falls_back_to_the_final_round(self) -> None:
        """A cached or replayed verdict may hold one round only."""
        ballots = [ballot("m1", 1), ballot("m2", 5)]
        verdict = build_verdict(
            target_id="demo-target",
            council_id="c1",
            ballots=ballots,
            round_one=[],
            aggregator=Aggregator.MEDIAN,
            election=ElectionStrategy.PLURALITY,
            pass_level=4,
        )
        assert verdict.spread_r1 == pytest.approx(2.0)

    def test_an_empty_council_raises(self) -> None:
        """A council with no ballot cannot produce a verdict."""
        with pytest.raises(EmptyCouncilError):
            build_verdict(
                target_id="demo-target",
                council_id="c1",
                ballots=[],
                round_one=[],
                aggregator=Aggregator.MEDIAN,
                election=ElectionStrategy.PLURALITY,
                pass_level=4,
            )
