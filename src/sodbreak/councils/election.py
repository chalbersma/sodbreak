"""Elect the member that writes the final rationale.

Four strategies ship, because the right one is unknown and the sweep tool has to compare
them. :func:`elect` dispatches on the configured strategy.

Three of the four need no model call. ``median_ballot``, ``highest_confidence``, and
``rotating`` read the ballots the council already produced. Only ``plurality`` asks the
members to vote, which costs one call per member. So a sweep can price the vote and decide
whether it buys anything.

Two rules hold across every strategy.

**The control member cannot become president.** It never read the other ballots, so it
cannot merge them. Letting it write the verdict would also destroy the control, because its
ballot would stop being an independent measure of the discussion.

**Every tie breaks deterministically.** A sweep that ran one shape twice and elected two
different presidents would report a difference that came from a dictionary order rather
than from the shape. So each strategy states its tie-break chain, and the last link is
always the member id.
"""

from __future__ import annotations

import statistics
from collections import Counter
from dataclasses import dataclass, field

from sodbreak.config import ElectionStrategy
from sodbreak.models.council import Ballot, Nomination

__all__ = [
    "ElectionResult",
    "NoEligibleMemberError",
    "elect",
    "eligible",
    "needs_nominations",
]


class NoEligibleMemberError(ValueError):
    """No member may hold the presidency.

    This happens when every ballot came from the control member, which means the
    discussion members all failed. A council in that state cannot produce a verdict, so the
    caller has to record a run failure rather than a level.
    """


@dataclass(slots=True)
class ElectionResult:
    """Who won, how, and by how much.

    :ivar president_id: The elected member.
    :ivar strategy: The strategy that elected it.
    :ivar reason: One sentence a transcript reader can check.
    :ivar tally: Votes per member. Empty for a strategy that holds no vote.
    :ivar nominations: The ballots members cast, when the strategy held a vote.
    :ivar runners_up: Every other eligible member, in the order the strategy ranked them.
    """

    president_id: str
    strategy: ElectionStrategy
    reason: str = ""
    tally: dict[str, int] = field(default_factory=dict)
    nominations: list[Nomination] = field(default_factory=list)
    runners_up: list[str] = field(default_factory=list)


def needs_nominations(strategy: ElectionStrategy) -> bool:
    """Report whether a strategy asks the members to vote.

    The session reads this before it spends a round of model calls. Three strategies read
    the existing ballots instead, so the session skips the vote entirely.

    :param strategy: The configured strategy.
    :returns: True only for ``plurality``.
    """
    return strategy is ElectionStrategy.PLURALITY


def eligible(ballots: list[Ballot]) -> list[Ballot]:
    """Return the ballots that may win the presidency.

    One ballot per member, the latest round, and no control member.

    :param ballots: Every ballot the council produced.
    :raises NoEligibleMemberError: No discussion member cast a ballot.
    :returns: The eligible ballots, in member id order.
    """
    latest: dict[str, Ballot] = {}
    for ballot in ballots:
        if ballot.is_control:
            continue
        held = latest.get(ballot.member_id)
        if held is None or ballot.round > held.round:
            latest[ballot.member_id] = ballot
    if not latest:
        raise NoEligibleMemberError(
            "no eligible member cast a ballot, so the council cannot elect a president"
        )
    return [latest[member_id] for member_id in sorted(latest)]


def elect(
    strategy: ElectionStrategy,
    *,
    ballots: list[Ballot],
    nominations: list[Nomination] | None = None,
    rotation: int = 0,
) -> ElectionResult:
    """Elect a president with the configured strategy.

    :param strategy: Which strategy to run.
    :param ballots: Every ballot the council produced.
    :param nominations: The members' votes. ``plurality`` needs these. The other
        strategies ignore them.
    :param rotation: Which seat ``rotating`` starts from. Pass a cycle counter, so the
        presidency moves between cycles rather than between runs of one cycle.
    :raises NoEligibleMemberError: No discussion member cast a ballot.
    :returns: The result.
    """
    candidates = eligible(ballots)
    if strategy is ElectionStrategy.PLURALITY:
        return _plurality(candidates, nominations or [])
    if strategy is ElectionStrategy.HIGHEST_CONFIDENCE:
        return _highest_confidence(candidates)
    if strategy is ElectionStrategy.ROTATING:
        return _rotating(candidates, rotation)
    return _median_ballot(candidates)


def _plurality(candidates: list[Ballot], nominations: list[Nomination]) -> ElectionResult:
    """Elect the member that collected the most nominations.

    A vote for an ineligible member is dropped rather than counted. A member may nominate
    itself, which the prompt says plainly, because a rule nobody states gets broken by
    accident.

    A tie breaks on the median distance first, then on confidence, then on the member id.
    So a tied vote lands on the member closest to the council's own number, which is the
    member whose rationale fits the recorded level.

    :param candidates: The eligible ballots.
    :param nominations: The votes the members cast.
    :returns: The result.
    """
    allowed = {ballot.member_id for ballot in candidates}
    counted = Counter(item.nominee_id for item in nominations if item.nominee_id in allowed)
    if not counted:
        fallback = _median_ballot(candidates)
        fallback.strategy = ElectionStrategy.PLURALITY
        fallback.nominations = list(nominations)
        fallback.reason = (
            "No usable nomination arrived, so the council fell back to the ballot closest "
            f"to its median. {fallback.reason}"
        )
        return fallback
    ranked = sorted(
        candidates,
        key=lambda ballot: (-counted[ballot.member_id], *_median_key(ballot, candidates)),
    )
    winner = ranked[0]
    return ElectionResult(
        president_id=winner.member_id,
        strategy=ElectionStrategy.PLURALITY,
        reason=(
            f"`{winner.member_id}` collected {counted[winner.member_id]} of "
            f"{sum(counted.values())} nominations."
        ),
        tally=dict(counted),
        nominations=list(nominations),
        runners_up=[ballot.member_id for ballot in ranked[1:]],
    )


def _median_ballot(candidates: list[Ballot]) -> ElectionResult:
    """Elect the member whose level sits closest to the council's median.

    This strategy costs no model call, and it has one property the others lack. The
    president's own level already matches the recorded level, so its rationale cannot
    contradict the number the verdict carries.

    A tie breaks on the higher confidence, then on the member id.

    :param candidates: The eligible ballots.
    :returns: The result.
    """
    ranked = sorted(candidates, key=lambda ballot: _median_key(ballot, candidates))
    winner = ranked[0]
    median = statistics.median_low(sorted(ballot.level for ballot in candidates))
    return ElectionResult(
        president_id=winner.member_id,
        strategy=ElectionStrategy.MEDIAN_BALLOT,
        reason=(
            f"`{winner.member_id}` picked level {winner.level}, which is closest to the "
            f"council median of {median}."
        ),
        runners_up=[ballot.member_id for ballot in ranked[1:]],
    )


def _highest_confidence(candidates: list[Ballot]) -> ElectionResult:
    """Elect the most confident member.

    This strategy is the one worth watching rather than trusting. A model states its
    confidence, and a stated confidence is not a measured one. The sweep records how often
    this strategy picks a wrong level, so the golden set says whether confidence tracks
    accuracy in this system.

    A tie breaks on the median distance, then on the member id.

    :param candidates: The eligible ballots.
    :returns: The result.
    """
    ranked = sorted(
        candidates,
        key=lambda ballot: (-ballot.confidence, *_median_key(ballot, candidates)),
    )
    winner = ranked[0]
    return ElectionResult(
        president_id=winner.member_id,
        strategy=ElectionStrategy.HIGHEST_CONFIDENCE,
        reason=(
            f"`{winner.member_id}` reported the highest confidence at {winner.confidence:.2f}."
        ),
        runners_up=[ballot.member_id for ballot in ranked[1:]],
    )


def _rotating(candidates: list[Ballot], rotation: int) -> ElectionResult:
    """Elect the next member in seat order.

    This is the baseline the other three have to beat. It carries no judgment at all, so a
    strategy that cannot beat it on the golden set is buying nothing for its model calls.

    :param candidates: The eligible ballots.
    :param rotation: The cycle counter. A negative value still lands in range.
    :returns: The result.
    """
    index = rotation % len(candidates)
    winner = candidates[index]
    return ElectionResult(
        president_id=winner.member_id,
        strategy=ElectionStrategy.ROTATING,
        reason=(
            f"`{winner.member_id}` holds seat {index + 1} of {len(candidates)}, and the "
            f"rotation counter is {rotation}."
        ),
        runners_up=[ballot.member_id for ballot in candidates[index + 1 :] + candidates[:index]],
    )


def _median_key(ballot: Ballot, candidates: list[Ballot]) -> tuple[int, float, str]:
    """Return the shared tie-break chain.

    Every strategy ends on this chain, so no tie depends on a dictionary order.

    :param ballot: The ballot to rank.
    :param candidates: Every eligible ballot, for the median.
    :returns: The distance from the median, the negated confidence, and the member id.
    """
    median = statistics.median_low(sorted(item.level for item in candidates))
    return (abs(ballot.level - median), -ballot.confidence, ballot.member_id)
