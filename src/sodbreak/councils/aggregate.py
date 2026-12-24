"""Turn a set of ballots into one recorded score.

Three decisions live here, and each one protects the experiment rather than the code.

**The recorded score is the median.** A president is one sample. Letting one member set the
number throws away the others and adds variance for nothing. The median is robust to one
outlier and it is the standard aggregator for this shape of data. The president's number
sits beside it in :attr:`~sodbreak.models.council.Verdict.president_score`, so the sweep
measures both against the golden set and the data settles which one wins.

**An even council takes the lower median.** ``statistics.median`` would return 3.5 for four
ballots at 3, 3, 4, 4, and a rubric level is an integer. Rounding up would call the project
compliant on a split vote. The two errors are not symmetric: calling good code bad wastes a
cycle, and calling bad code good ships a vulnerability. So the tie goes to the lower level.

**Disagreement is measured before the discussion.** Discussion makes models agree, and
agreement is not accuracy. A council that talks itself into confident consensus produces a
low spread and a wrong answer, which is the worst combination, because the low spread
suppresses the review flag. :func:`spread` runs on the round one ballots, and the final
spread is recorded separately.
"""

from __future__ import annotations

import datetime as dt
import statistics

from sodbreak.config import Aggregator, ElectionStrategy
from sodbreak.models.council import Ballot, Citation, Dissent, Verdict
from sodbreak.models.score import ComplianceStatus, Direction, Exemption, level_to_score

__all__ = [
    "EmptyCouncilError",
    "build_verdict",
    "control_delta",
    "dissents_from",
    "final_round",
    "median_level",
    "president_level",
    "spread",
    "status_for",
]


class EmptyCouncilError(ValueError):
    """A council produced no ballot.

    Every aggregate needs at least one ballot. An empty council means a model call failed
    for every member, which is a run failure rather than a level of 1.
    """


def final_round(ballots: list[Ballot]) -> list[Ballot]:
    """Return each member's last ballot.

    A council writes one ballot per member per round. The aggregate reads the final
    position of each member, not every ballot it ever cast.

    The control member is included. It skipped the discussion, so its last ballot is its
    round one ballot, and that is the position it holds.

    :param ballots: Every ballot the council produced.
    :returns: One ballot per member, in member id order.
    """
    latest: dict[str, Ballot] = {}
    for ballot in ballots:
        held = latest.get(ballot.member_id)
        if held is None or ballot.round > held.round:
            latest[ballot.member_id] = ballot
    return [latest[member_id] for member_id in sorted(latest)]


def median_level(ballots: list[Ballot]) -> int:
    """Return the median rubric level, rounding a tie down.

    :param ballots: The ballots to aggregate. Usually one round's worth.
    :raises EmptyCouncilError: The list is empty.
    :returns: The median level, as an integer.
    """
    if not ballots:
        raise EmptyCouncilError("a council cannot aggregate zero ballots")
    return int(statistics.median_low(sorted(ballot.level for ballot in ballots)))


def spread(ballots: list[Ballot]) -> float:
    """Return how far apart the ballots sit, in rubric levels.

    The measure is the population standard deviation. A sample deviation would divide by
    one less than the count, which overstates the spread of a three member council and
    makes two council sizes incomparable. The sweep compares sizes, so the population form
    is the right one.

    :param ballots: The ballots to measure. Pass the round one ballots for the honest
        signal.
    :returns: The standard deviation. One ballot returns 0.0.
    """
    levels = [float(ballot.level) for ballot in ballots]
    if len(levels) < 2:
        return 0.0
    return statistics.pstdev(levels)


def control_delta(ballots: list[Ballot], final_level: int) -> float | None:
    """Return how far the control member sits from the council's level.

    The control member votes in round one and never reads the discussion. So this number
    is what the discussion was worth, and it costs no extra model call.

    :param ballots: Every ballot the council produced.
    :param final_level: The level the council settled on.
    :returns: The control member's level less the final level, or ``None`` when the shape
        held no control member.
    """
    controls = [ballot for ballot in ballots if ballot.is_control]
    if not controls:
        return None
    last = max(controls, key=lambda ballot: ballot.round)
    return float(last.level - final_level)


def president_level(ballots: list[Ballot], president_id: str | None) -> int | None:
    """Return the president's own level, for the record beside the median.

    :param ballots: Every ballot the council produced.
    :param president_id: The elected member, or ``None`` when no election ran.
    :returns: The president's final level, or ``None`` when it cast no ballot.
    """
    if president_id is None:
        return None
    own = [ballot for ballot in ballots if ballot.member_id == president_id]
    if not own:
        return None
    return max(own, key=lambda ballot: ballot.round).level


def status_for(
    level: int,
    pass_level: int,
    exemption: Exemption | None = None,
    today: dt.date | None = None,
) -> ComplianceStatus:
    """Decide whether one level counts as a pass.

    An active exemption wins over the level, because that is what the exempt state is for.
    A lapsed exemption does not, so an exemption expires rather than persists.

    :param level: The rubric level the council settled on.
    :param pass_level: The level that counts as a pass.
    :param exemption: A recorded decision to let this target fail.
    :param today: The date to test an expiry against. Defaults to today in UTC.
    :returns: The status.
    """
    if exemption is not None:
        when = today or dt.datetime.now(tz=dt.UTC).date()
        if exemption.is_active(when):
            return ComplianceStatus.EXEMPT
    return ComplianceStatus.PASS if level >= pass_level else ComplianceStatus.FAIL


def dissents_from(ballots: list[Ballot], adopted_level: int) -> list[Dissent]:
    """Return one dissent per member that did not hold the adopted level.

    The record holds the summary and the transcript holds the full text. So the dashboard
    shows who disagreed without fetching a blob.

    :param ballots: The final round ballots.
    :param adopted_level: The level the verdict recorded.
    :returns: The dissents, in member id order.
    """
    return [
        Dissent(member_id=ballot.member_id, level=ballot.level, reason=ballot.rationale)
        for ballot in sorted(ballots, key=lambda item: item.member_id)
        if ballot.level != adopted_level
    ]


def build_verdict(
    *,
    target_id: str,
    council_id: str,
    ballots: list[Ballot],
    round_one: list[Ballot],
    aggregator: Aggregator,
    election: ElectionStrategy,
    pass_level: int,
    president_id: str | None = None,
    president_draft_level: int | None = None,
    reason: str = "",
    recommendations: list[str] | None = None,
    citations: list[Citation] | None = None,
    direction: Direction = Direction.SAME,
    cycle_id: str = "",
    evidence_hash: str = "",
    cache_key: str = "",
    transcript_key: str = "",
    exemption: Exemption | None = None,
) -> Verdict:
    """Assemble the verdict from the ballots and the president's text.

    The ``aggregator`` argument picks which number becomes the recorded level. The other
    number is still recorded, so neither choice loses data.

    :param target_id: The target under judgment.
    :param council_id: The council that ran.
    :param ballots: Every ballot the council produced.
    :param round_one: The round one ballots, for the honest spread.
    :param aggregator: Which number the verdict records as its level.
    :param election: The strategy that elected the president, for the record.
    :param pass_level: The rubric level that counts as a pass.
    :param president_id: The elected member.
    :param president_draft_level: The level the president reported in its verdict text.
    :param reason: The president's reasoning.
    :param recommendations: What the project should change next.
    :param citations: The evidence the verdict rests on.
    :param direction: How the target moved since the last verdict.
    :param cycle_id: The cycle this ran inside. Empty for a standalone run.
    :param evidence_hash: The pack digest. SARIF publishes it as a fingerprint.
    :param cache_key: What the verdict cache compares. See :mod:`sodbreak.councils.cache`.
    :param transcript_key: The blob key holding the transcript.
    :param exemption: A recorded decision to let this target fail.
    :raises EmptyCouncilError: The council produced no ballot.
    :returns: The verdict.
    """
    final = final_round(ballots)
    median = median_level(final)
    own = president_level(ballots, president_id)
    if president_draft_level is not None:
        own = president_draft_level
    level = median
    if aggregator is Aggregator.PRESIDENT and own is not None:
        level = own
    return Verdict(
        target_id=target_id,
        council_id=council_id,
        cycle_id=cycle_id,
        level=level,
        president_score=None if own is None else level_to_score(own),
        president_id=president_id,
        aggregator=aggregator,
        election=election,
        status=status_for(level, pass_level, exemption),
        direction=direction,
        reason=reason,
        recommendations=list(recommendations or []),
        citations=list(citations or []),
        dissents=dissents_from(final, level),
        exemption=exemption,
        spread_r1=spread(round_one or final),
        spread_final=spread(final),
        control_delta=control_delta(ballots, level),
        evidence_hash=evidence_hash,
        cache_key=cache_key,
        transcript_key=transcript_key,
        created_at=dt.datetime.now(tz=dt.UTC),
    )
