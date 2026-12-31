"""Rubric levels, compliance status, and the scorecard.

A ballot picks a rubric level from 1 to 5 and a direction against the last verdict. It
never picks a number from 0 to 100. Models calibrate absolute scales badly. They cluster
in a narrow band, and a small code change swings the number more than the change deserves.
A noisy primary measure would sink the council experiment, because every comparison would
then measure noise.

The 0 to 100 score stays in the data model, because the dashboard and the promotion rule
want one number. :func:`level_to_score` derives it. Level 1 maps to 0 and level 5 maps
to 100.

:var MIN_LEVEL: The lowest rubric level.
:var MAX_LEVEL: The highest rubric level.
:var RUBRIC_LEVELS: Every valid rubric level, in order.
:var MIN_MATURITY: The lowest project maturity.
:var MAX_MATURITY: The highest project maturity.
"""

from __future__ import annotations

import enum
from datetime import date, datetime

from pydantic import BaseModel, Field, model_validator

__all__ = [
    "MAX_LEVEL",
    "MAX_MATURITY",
    "MIN_LEVEL",
    "MIN_MATURITY",
    "RUBRIC_LEVELS",
    "ComplianceStatus",
    "Direction",
    "Exemption",
    "MaturityMove",
    "MaturityProposal",
    "ProjectState",
    "ScoreRequest",
    "ScoreRequestStatus",
    "Scorecard",
    "TargetScore",
    "level_to_score",
    "score_to_level",
]

#: The lowest rubric level. A target at this level meets none of its intent.
MIN_LEVEL = 1

#: The highest rubric level. A target at this level fully meets its intent.
MAX_LEVEL = 5

#: Every valid rubric level, in order. A target file has to anchor all of them.
RUBRIC_LEVELS: tuple[int, ...] = (1, 2, 3, 4, 5)

#: The lowest project maturity. Every target at maturity 1 is active here.
MIN_MATURITY = 1

#: The highest project maturity. Every shipped target is active here.
MAX_MATURITY = 10


class ComplianceStatus(enum.StrEnum):
    """The outcome of scoring one target.

    ``EXEMPT`` counts as a pass for the promotion quorum. That is what the exempt state is
    for. An exemption carries an owner and an expiry, so it lapses rather than persists.
    """

    PASS = "pass"
    FAIL = "fail"
    EXEMPT = "exempt"


class Direction(enum.StrEnum):
    """How a target moved since the last verdict.

    A relative judgment is far more reliable than an absolute one, and the loop needs the
    direction more than it needs the level.
    """

    BETTER = "better"
    SAME = "same"
    WORSE = "worse"


def level_to_score(level: int) -> int:
    """Convert a rubric level to the 0 to 100 score the dashboard shows.

    :param level: A rubric level from :data:`MIN_LEVEL` to :data:`MAX_LEVEL`.
    :raises ValueError: The level sits outside the rubric range.
    :returns: A score from 0 to 100.
    """
    if level not in RUBRIC_LEVELS:
        raise ValueError(f"rubric level must be 1 to 5, got {level!r}")
    return (level - MIN_LEVEL) * 25


def score_to_level(score: float) -> int:
    """Convert a 0 to 100 score back to the nearest rubric level.

    The web UI needs this to render a stored score against the rubric anchors. The
    conversion loses nothing, because every stored score came from a level.

    :param score: A score from 0 to 100.
    :raises ValueError: The score sits outside 0 to 100.
    :returns: The nearest rubric level.
    """
    if not 0 <= score <= 100:
        raise ValueError(f"score must be 0 to 100, got {score!r}")
    return min(RUBRIC_LEVELS, key=lambda level: abs(level_to_score(level) - score))


class Exemption(BaseModel):
    """A recorded decision to let one target fail without blocking the project.

    An exemption needs an owner and an expiry. Without those it is indistinguishable from
    a silently ignored failure, which is how a compliance gate stops meaning anything.
    """

    reason: str = Field(min_length=1)
    approved_by: str = Field(min_length=1)
    until: date | None = Field(
        default=None,
        description="The last day the exemption applies. None means it never lapses.",
    )

    def is_active(self, today: date) -> bool:
        """Report whether the exemption still applies.

        :param today: The date to test against.
        :returns: True while the exemption applies.
        """
        return self.until is None or today <= self.until


class TargetScore(BaseModel):
    """One target's standing, as the scorecard records it.

    :ivar level: The rubric level the council settled on.
    :ivar score: The derived 0 to 100 score. :func:`level_to_score` fills it.
    """

    target_id: str = Field(min_length=1)
    level: int = Field(ge=MIN_LEVEL, le=MAX_LEVEL)
    score: int = Field(default=0, ge=0, le=100)
    status: ComplianceStatus = ComplianceStatus.FAIL
    direction: Direction = Direction.SAME
    cached: bool = Field(
        default=False,
        description="The verdict came from the cache, so it rests on no fresh judgment.",
    )
    exemption: Exemption | None = None

    @model_validator(mode="after")
    def _derive_the_score(self) -> TargetScore:
        """Fill the derived score from the level.

        The score is derived, never supplied. A caller that passes both could otherwise
        store a score that contradicts its own level.

        :returns: The model, with :attr:`score` consistent with :attr:`level`.
        """
        self.score = level_to_score(self.level)
        return self


class Scorecard(BaseModel):
    """Every verdict from one cycle, plus the promotion arithmetic.

    The promotion rule is a quorum with hysteresis, not a unanimity requirement. A
    unanimity requirement lets one hard target freeze the project forever, and some
    targets are hard for reasons outside the agent's reach.
    """

    cycle_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    maturity: int = Field(ge=1, le=10)
    scores: list[TargetScore] = Field(default_factory=list)

    def passing(self, pass_level: int) -> list[TargetScore]:
        """Return the scores that count as a pass.

        An exempt target counts as passing whatever its level, because that is what the
        exempt state is for.

        :param pass_level: The rubric level that counts as a pass.
        :returns: The passing scores.
        """
        return [
            score
            for score in self.scores
            if score.status is ComplianceStatus.EXEMPT or score.level >= pass_level
        ]

    def quorum(self, pass_level: int) -> float:
        """Return the share of targets that pass, from 0.0 to 1.0.

        :param pass_level: The rubric level that counts as a pass.
        :returns: The passing share. An empty scorecard returns 0.0.
        """
        if not self.scores:
            return 0.0
        return len(self.passing(pass_level)) / len(self.scores)

    def blocking_failures(self) -> list[TargetScore]:
        """Return the targets in outright failure.

        A quorum alone could hide a real problem, so these block a promotion whatever the
        quorum says.

        :returns: The scores whose status is ``FAIL``.
        """
        return [score for score in self.scores if score.status is ComplianceStatus.FAIL]

    def fresh(self) -> list[TargetScore]:
        """Return the scores that came from a fresh council run.

        A cached verdict never counts toward a promotion streak, so promotion always rests
        on a fresh judgment.

        :returns: The scores that did not come from the cache.
        """
        return [score for score in self.scores if not score.cached]

    def mean_score(self) -> float:
        """Return the mean score across every target.

        The dashboard plots the score per maturity band rather than one global average,
        because raising maturity activates new targets that start low by definition. This
        value exists for one band, not for the whole project.

        :returns: The mean. An empty scorecard returns 0.0.
        """
        if not self.scores:
            return 0.0
        return sum(score.score for score in self.scores) / len(self.scores)

    def is_fresh(self) -> bool:
        """Report whether every verdict came from a council run.

        A promotion rests on this. One cached verdict is enough to hold the streak,
        because a promotion has no undo and a cache hit rests on no fresh judgment.

        :returns: True when no score came from the cache. An empty scorecard returns False.
        """
        return bool(self.scores) and len(self.fresh()) == len(self.scores)


class MaturityMove(enum.StrEnum):
    """Which way the project maturity may move."""

    HOLD = "hold"
    PROMOTE = "promote"
    DEMOTE = "demote"


class MaturityProposal(BaseModel):
    """A proposed change to the project maturity.

    Promotion is the one decision in the loop with no undo that matters, so it reaches a
    person as a proposal. Demotion is a proposal too. A project that quietly drops a band
    hides the regression that caused it.
    """

    project_id: str = Field(min_length=1)
    cycle_id: str = Field(min_length=1, description="The cycle whose scorecard raised it.")
    move: MaturityMove = MaturityMove.HOLD
    from_maturity: int = Field(ge=MIN_MATURITY, le=MAX_MATURITY)
    to_maturity: int = Field(ge=MIN_MATURITY, le=MAX_MATURITY)
    reason: str = Field(default="", description="One line a person reads before deciding.")
    applied: bool = Field(
        default=False,
        description="The move has happened. Either a person confirmed it, or confirmation is off.",
    )


class ProjectState(BaseModel):
    """The project maturity, the streaks the promotion rule counts, and the queue switch.

    The rule is a quorum with hysteresis. A single good cycle moves nothing, and a single
    bad cycle demotes nothing. :attr:`passing_streak` and :attr:`failing_streak` carry the
    hysteresis across cycles, so they have to be durable.

    :attr:`queue_paused` is the one field here a worker reads on every poll rather than once
    a cycle. It lives on this record because the record is already the thing both processes
    share. The web process writes it and a worker reads it, which is the reverse of the
    heartbeat, and neither process has to reach the other over the network.
    """

    project_id: str = Field(min_length=1)
    maturity: int = Field(default=MIN_MATURITY, ge=MIN_MATURITY, le=MAX_MATURITY)
    queue_paused: bool = Field(
        default=False,
        description=(
            "Hold every new pickup. A cycle already running finishes, and the worker claims "
            "nothing new until this clears."
        ),
    )
    paused_at: datetime | None = Field(
        default=None,
        description="When the pause was set. It stays behind after a resume, as a record.",
    )
    paused_by: str | None = Field(
        default=None,
        description="Who set the pause or lifted it. It goes into the log line too.",
    )
    passing_streak: int = Field(
        default=0,
        ge=0,
        description="Consecutive cycles that met the quorum on a fresh scorecard.",
    )
    failing_streak: int = Field(
        default=0,
        ge=0,
        description="Consecutive cycles that fell below the quorum.",
    )
    last_cycle_id: str | None = None
    last_quorum: float = Field(default=0.0, ge=0.0, le=1.0)
    proposal: MaturityProposal | None = Field(
        default=None,
        description="The open proposal. A cycle that no longer qualifies withdraws it.",
    )
    updated_at: datetime | None = None


class ScoreRequestStatus(enum.StrEnum):
    """How one requested score stands."""

    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class ScoreRequest(BaseModel):
    """A score a person asked for, and whether a worker has run it.

    A council run takes minutes and a web request answers in milliseconds, so the web
    process writes one of these and a worker runs it on its next idle poll. That is the same
    route :class:`~sodbreak.models.cycle.Continuation` takes, for the same reason.

    The targets page is where a person asks. A cycle scores on its own schedule, and a
    person who changed something, or who raised the maturity goal, wants the answer now
    rather than after the next cycle.

    :attr:`target_id` carries :data:`~sodbreak.storage.keys.EVERY_TARGET` for a sweep of the
    whole registry. One model and one queue serve both, because the claim and the failure
    path are identical and the only difference is how many councils run.
    """

    project_id: str = Field(min_length=1)
    target_id: str = Field(
        min_length=1,
        description="The target to score, or ALL for every active target.",
    )
    status: ScoreRequestStatus = ScoreRequestStatus.QUEUED
    asked_by: str = Field(default="web", description="Who asked. It goes into the log line.")
    claimed_by: str = Field(
        default="",
        description="The worker that claimed it. Empty until one does, so a page can say who.",
    )
    scored: int = Field(
        default=0,
        ge=0,
        description="How many targets the run scored. Zero means none yet.",
    )
    error: str | None = Field(default=None, description="Why the run failed, when it did.")
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def is_waiting(self) -> bool:
        """Report whether a worker has yet to claim this score.

        :returns: True while the request sits in the queue.
        """
        return self.status is ScoreRequestStatus.QUEUED

    def is_finished(self) -> bool:
        """Report whether the request needs no more work.

        :returns: True when the run is done or failed.
        """
        return self.status in (ScoreRequestStatus.DONE, ScoreRequestStatus.FAILED)
