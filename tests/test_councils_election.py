"""Cover the four election strategies.

Two properties get tested on every strategy, because both protect the sweep rather than
the code. The control member never wins, so its ballot stays an independent measure of the
discussion. Every tie breaks the same way twice, so a shape that runs twice elects one
president.
"""

from __future__ import annotations

import pytest

from sodbreak.config import ElectionStrategy
from sodbreak.councils.election import (
    NoEligibleMemberError,
    elect,
    eligible,
    needs_nominations,
)
from sodbreak.models.council import Ballot, Nomination


def ballot(
    member_id: str,
    level: int,
    *,
    round_number: int = 1,
    confidence: float = 0.5,
    is_control: bool = False,
) -> Ballot:
    """Build one ballot for a test.

    :param member_id: The member that cast it.
    :param level: The rubric level.
    :param round_number: The round, counting from one.
    :param confidence: How sure the member said it was.
    :param is_control: This member skipped the discussion.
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
        is_control=is_control,
    )


def vote(member_id: str, nominee_id: str) -> Nomination:
    """Build one nomination for a test.

    :param member_id: The member that voted.
    :param nominee_id: The member it voted for.
    :returns: The nomination.
    """
    return Nomination(member_id=member_id, nominee_id=nominee_id, reason="it read the code")


class TestWhoMayWin:
    """Decide which ballots are eligible."""

    def test_the_control_member_is_never_eligible(self) -> None:
        """It never read the other ballots, so it cannot merge them."""
        ballots = [ballot("m1", 3), ballot("m2", 5, is_control=True)]
        assert [item.member_id for item in eligible(ballots)] == ["m1"]

    def test_one_ballot_per_member_survives(self) -> None:
        """A revised member stands on its revised position, not on both."""
        ballots = [ballot("m1", 2), ballot("m1", 4, round_number=2)]
        candidates = eligible(ballots)
        assert len(candidates) == 1
        assert candidates[0].level == 4

    def test_an_out_of_order_list_still_picks_the_latest(self) -> None:
        """A blob store read may return the rounds in any order."""
        ballots = [ballot("m1", 4, round_number=2), ballot("m1", 2)]
        assert eligible(ballots)[0].level == 4

    def test_a_council_of_controls_alone_raises(self) -> None:
        """Every discussion member failed, so the run failed."""
        with pytest.raises(NoEligibleMemberError, match="no eligible member"):
            eligible([ballot("m1", 3, is_control=True)])


class TestWhichStrategyCosts:
    """Report which strategy spends a round of model calls."""

    def test_only_plurality_holds_a_vote(self) -> None:
        """The session reads this before it spends the calls."""
        assert needs_nominations(ElectionStrategy.PLURALITY) is True

    @pytest.mark.parametrize(
        "strategy",
        [
            ElectionStrategy.MEDIAN_BALLOT,
            ElectionStrategy.HIGHEST_CONFIDENCE,
            ElectionStrategy.ROTATING,
        ],
    )
    def test_the_other_three_are_free(self, strategy: ElectionStrategy) -> None:
        """Three strategies read the ballots the council already produced."""
        assert needs_nominations(strategy) is False


class TestPlurality:
    """Elect the member with the most nominations."""

    def test_the_most_nominated_member_wins(self) -> None:
        """The common case."""
        ballots = [ballot("m1", 3), ballot("m2", 4), ballot("m3", 5)]
        result = elect(
            ElectionStrategy.PLURALITY,
            ballots=ballots,
            nominations=[vote("m1", "m2"), vote("m2", "m2"), vote("m3", "m3")],
        )
        assert result.president_id == "m2"
        assert result.tally == {"m2": 2, "m3": 1}
        assert "2 of 3 nominations" in result.reason
        assert result.runners_up == ["m3", "m1"]

    def test_a_vote_for_an_ineligible_member_is_dropped(self) -> None:
        """A model may name the control member, or a member id that never existed."""
        ballots = [ballot("m1", 3), ballot("m2", 4), ballot("m3", 5, is_control=True)]
        result = elect(
            ElectionStrategy.PLURALITY,
            ballots=ballots,
            nominations=[vote("m1", "m3"), vote("m2", "m1")],
        )
        assert result.president_id == "m1"
        assert result.tally == {"m1": 1}

    def test_a_tie_breaks_on_the_median_distance(self) -> None:
        """A tied vote lands on the member whose level fits the recorded number."""
        ballots = [ballot("m1", 1), ballot("m2", 4), ballot("m3", 5)]
        result = elect(
            ElectionStrategy.PLURALITY,
            ballots=ballots,
            nominations=[vote("m1", "m1"), vote("m2", "m2")],
        )
        assert result.president_id == "m2"

    def test_no_usable_nomination_falls_back_to_the_median_ballot(self) -> None:
        """Every vote failed or named nobody eligible, and the council still needs a president."""
        ballots = [ballot("m1", 1), ballot("m2", 4), ballot("m3", 5)]
        result = elect(
            ElectionStrategy.PLURALITY,
            ballots=ballots,
            nominations=[vote("m1", "m9")],
        )
        assert result.president_id == "m2"
        assert result.strategy is ElectionStrategy.PLURALITY
        assert "fell back" in result.reason
        assert result.tally == {}
        assert len(result.nominations) == 1

    def test_no_nomination_at_all_falls_back(self) -> None:
        """A caller that forgot the nominations gets a president rather than a crash."""
        result = elect(ElectionStrategy.PLURALITY, ballots=[ballot("m1", 3)])
        assert result.president_id == "m1"


class TestTheMedianBallot:
    """Elect the member closest to the council's median."""

    def test_the_closest_level_wins(self) -> None:
        """The president's own level then matches the recorded level."""
        ballots = [ballot("m1", 1), ballot("m2", 3), ballot("m3", 5)]
        result = elect(ElectionStrategy.MEDIAN_BALLOT, ballots=ballots)
        assert result.president_id == "m2"
        assert "council median of 3" in result.reason

    def test_a_tie_breaks_on_the_higher_confidence(self) -> None:
        """Two members at the same distance are separated by their own confidence."""
        ballots = [
            ballot("m1", 2, confidence=0.2),
            ballot("m2", 4, confidence=0.9),
            ballot("m3", 2, confidence=0.1),
        ]
        result = elect(ElectionStrategy.MEDIAN_BALLOT, ballots=ballots)
        assert result.president_id == "m1"

    def test_a_full_tie_breaks_on_the_member_id(self) -> None:
        """The last link in every chain, so no tie depends on a dictionary order."""
        ballots = [ballot("m2", 3), ballot("m1", 3)]
        assert elect(ElectionStrategy.MEDIAN_BALLOT, ballots=ballots).president_id == "m1"


class TestTheHighestConfidence:
    """Elect the most confident member."""

    def test_the_most_confident_member_wins(self) -> None:
        """A stated confidence is not a measured one, so the sweep watches this strategy."""
        ballots = [
            ballot("m1", 2, confidence=0.4),
            ballot("m2", 3, confidence=0.95),
            ballot("m3", 5, confidence=0.6),
        ]
        result = elect(ElectionStrategy.HIGHEST_CONFIDENCE, ballots=ballots)
        assert result.president_id == "m2"
        assert "0.95" in result.reason

    def test_a_tie_breaks_on_the_median_distance(self) -> None:
        """Two equally confident members are separated by their distance from the median."""
        ballots = [
            ballot("m1", 1, confidence=0.8),
            ballot("m2", 3, confidence=0.8),
            ballot("m3", 5, confidence=0.1),
        ]
        result = elect(ElectionStrategy.HIGHEST_CONFIDENCE, ballots=ballots)
        assert result.president_id == "m2"


class TestTheRotation:
    """Elect the next member in seat order."""

    def test_the_counter_picks_the_seat(self) -> None:
        """This is the baseline the other three have to beat."""
        ballots = [ballot("m1", 3), ballot("m2", 4), ballot("m3", 5)]
        picked = [
            elect(ElectionStrategy.ROTATING, ballots=ballots, rotation=index).president_id
            for index in range(4)
        ]
        assert picked == ["m1", "m2", "m3", "m1"]

    def test_a_negative_counter_still_lands_in_range(self) -> None:
        """A caller may pass a difference rather than a count."""
        ballots = [ballot("m1", 3), ballot("m2", 4)]
        result = elect(ElectionStrategy.ROTATING, ballots=ballots, rotation=-1)
        assert result.president_id == "m2"
        assert result.runners_up == ["m1"]

    def test_the_reason_names_the_seat(self) -> None:
        """A transcript reader can check the claim against the member list."""
        ballots = [ballot("m1", 3), ballot("m2", 4)]
        result = elect(ElectionStrategy.ROTATING, ballots=ballots, rotation=1)
        assert "seat 2 of 2" in result.reason


class TestEveryStrategyIsDeterministic:
    """Run each strategy twice on one set of ballots and compare."""

    @pytest.mark.parametrize("strategy", list(ElectionStrategy))
    def test_two_runs_elect_one_president(self, strategy: ElectionStrategy) -> None:
        """A sweep that elected two presidents would report noise as a result."""
        ballots = [
            ballot("m3", 3, confidence=0.5),
            ballot("m1", 3, confidence=0.5),
            ballot("m2", 3, confidence=0.5),
        ]
        nominations = [vote("m1", "m2"), vote("m2", "m1")]
        first = elect(strategy, ballots=ballots, nominations=nominations)
        second = elect(strategy, ballots=list(reversed(ballots)), nominations=nominations)
        assert first.president_id == second.president_id

    @pytest.mark.parametrize("strategy", list(ElectionStrategy))
    def test_no_strategy_elects_the_control_member(self, strategy: ElectionStrategy) -> None:
        """The control has the highest confidence and the median level, and still loses."""
        ballots = [
            ballot("m1", 1, confidence=0.1),
            ballot("m2", 5, confidence=0.1),
            ballot("m3", 3, confidence=1.0, is_control=True),
        ]
        result = elect(
            strategy,
            ballots=ballots,
            nominations=[vote("m1", "m3"), vote("m2", "m3")],
        )
        assert result.president_id != "m3"
