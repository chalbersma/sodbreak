"""A ballot, a verdict, and one transcript event.

These models carry the central experiment, so three of their fields deserve a note up
front.

:attr:`Verdict.council_score` is the median of the final round ballots, not the president's
number. A president is one sample, and letting one member set the number throws away the
others and adds variance for nothing. :attr:`Verdict.president_score` sits beside it as a
separate field, so the sweep tool can measure both against the golden set and the data can
settle which aggregator wins.

:attr:`Verdict.spread_r1` is the disagreement among the round one ballots, taken before any
member reads another ballot. Discussion makes models agree, and agreement is not accuracy.
A council that talks itself into confident consensus produces a low spread and a wrong
answer, which is the worst combination, because the low spread suppresses the review flag.

:attr:`Verdict.control_delta` comes from the control member, which votes in round one and
never reads the discussion. Its final ballot shows what the discussion was worth. The cost
is zero extra calls, because that member simply skips the later rounds.

:var TRANSCRIPT_EVENTS: Every event type a transcript file may hold.
"""

from __future__ import annotations

import enum
from datetime import datetime

from pydantic import BaseModel, Field, model_validator

from sodbreak.config import Aggregator, ElectionStrategy
from sodbreak.models.score import (
    MAX_LEVEL,
    MIN_LEVEL,
    ComplianceStatus,
    Direction,
    Exemption,
    level_to_score,
)
from sodbreak.models.usage import Usage

__all__ = [
    "TRANSCRIPT_EVENTS",
    "Ballot",
    "Citation",
    "CouncilRun",
    "Dissent",
    "Nomination",
    "TranscriptEvent",
    "TranscriptEventType",
    "Verdict",
]


class TranscriptEventType(enum.StrEnum):
    """One line type in a council transcript file."""

    BRIEF = "brief"
    BALLOT = "ballot"
    DISCUSSION = "discussion"
    REVISION = "revision"
    NOMINATION = "nomination"
    ELECTION = "election"
    VERDICT = "verdict"
    DISSENT = "dissent"


#: Every event type, as a tuple. The web UI filters a transcript view by this list.
TRANSCRIPT_EVENTS: tuple[TranscriptEventType, ...] = tuple(TranscriptEventType)


class Citation(BaseModel):
    """A pointer to the evidence that justifies a rubric level.

    A council that gets the level right for the wrong reason is not working. A planted
    violation in the golden set records the exact line a correct council should cite, so
    citation accuracy becomes measurable rather than assumed.
    """

    path: str = Field(min_length=1)
    line: int | None = Field(default=None, ge=1)
    quote: str = Field(default="", description="The quoted text, kept short.")

    def locator(self) -> str:
        """Render the citation as a clickable location.

        :returns: ``path:line`` when a line is known, otherwise the path alone.
        """
        return f"{self.path}:{self.line}" if self.line else self.path


class Ballot(BaseModel):
    """One member's judgment on one target, in one round.

    A ballot carries a rubric level and a direction. It never carries a number from 0 to
    100. Both judgments are easier than a number, and both are more reliable.
    """

    council_id: str = Field(min_length=1)
    target_id: str = Field(min_length=1)
    member_id: str = Field(min_length=1)
    role: str = Field(min_length=1, description="The role name from the [models] table.")
    model: str = Field(default="", description="The resolved pydantic-ai model string.")
    round: int = Field(ge=1)
    level: int = Field(ge=MIN_LEVEL, le=MAX_LEVEL)
    direction: Direction = Direction.SAME
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    rationale: str = Field(default="")
    citations: list[Citation] = Field(default_factory=list)
    revised_from: int | None = Field(
        default=None,
        ge=MIN_LEVEL,
        le=MAX_LEVEL,
        description="The level this ballot replaced. A revision needs a reason in the rationale.",
    )
    is_control: bool = Field(
        default=False,
        description="This member skipped the discussion, so its ballot measures the discussion.",
    )
    created_at: datetime | None = None

    @property
    def score(self) -> int:
        """Return the derived 0 to 100 score for this ballot.

        :returns: The score.
        """
        return level_to_score(self.level)

    def is_revision(self) -> bool:
        """Report whether the member changed its level during the discussion.

        :returns: True when the ballot revised an earlier level.
        """
        return self.revised_from is not None and self.revised_from != self.level


class Nomination(BaseModel):
    """One member's vote for the president."""

    member_id: str = Field(min_length=1)
    nominee_id: str = Field(min_length=1)
    reason: str = Field(default="")


class Dissent(BaseModel):
    """A ballot the verdict did not adopt.

    The record holds the summary and the transcript holds the full text. So the dashboard
    can show who disagreed without fetching a blob.
    """

    member_id: str = Field(min_length=1)
    level: int = Field(ge=MIN_LEVEL, le=MAX_LEVEL)
    reason: str = Field(default="")


class Verdict(BaseModel):
    """The council's final judgment on one target.

    Build this through the aggregator in :mod:`sodbreak.councils.aggregate` rather than by
    hand, because the aggregator is what keeps :attr:`council_score` consistent with
    :attr:`level`.
    """

    target_id: str = Field(min_length=1)
    council_id: str = Field(min_length=1)
    cycle_id: str = Field(default="", description="Empty for a standalone council run.")

    level: int = Field(ge=MIN_LEVEL, le=MAX_LEVEL)
    council_score: int = Field(default=0, ge=0, le=100)
    president_score: int | None = Field(default=None, ge=0, le=100)
    president_id: str | None = None
    aggregator: Aggregator = Aggregator.MEDIAN
    election: ElectionStrategy = ElectionStrategy.PLURALITY

    status: ComplianceStatus = ComplianceStatus.FAIL
    direction: Direction = Direction.SAME
    reason: str = Field(default="")
    recommendations: list[str] = Field(default_factory=list)
    citations: list[Citation] = Field(default_factory=list)
    dissents: list[Dissent] = Field(default_factory=list)
    exemption: Exemption | None = None

    spread_r1: float = Field(
        default=0.0,
        ge=0.0,
        description="Disagreement among the round one ballots. The honest signal.",
    )
    spread_final: float = Field(
        default=0.0,
        ge=0.0,
        description="Disagreement after the discussion. A large gap to spread_r1 needs a look.",
    )
    control_delta: float | None = Field(
        default=None,
        description="The control member's level, less the final level. None without a control.",
    )

    evidence_hash: str = Field(
        default="",
        description="Content hash of the evidence pack. SARIF publishes it as a fingerprint.",
    )
    cache_key: str = Field(
        default="",
        description="What the verdict cache compares. It covers the evidence, the prompts, "
        "the models, and the shape. See sodbreak.councils.cache.",
    )
    cached: bool = Field(
        default=False,
        description="Copied forward from the last verdict, so it rests on no fresh judgment.",
    )
    transcript_key: str = Field(
        default="",
        description="The blob store key holding the JSON Lines transcript.",
    )
    usage: Usage = Field(default_factory=Usage)
    created_at: datetime | None = None

    @model_validator(mode="after")
    def _derive_the_council_score(self) -> Verdict:
        """Keep the recorded score consistent with the recorded level.

        :returns: The model, with :attr:`council_score` derived from :attr:`level`.
        """
        self.council_score = level_to_score(self.level)
        return self

    def discussion_moved_people(self, threshold: float = 1.0) -> bool:
        """Report whether the discussion changed the level by a notable amount.

        A large gap between the round one spread and the final spread means the discussion
        moved people a long way. That deserves a human look, whatever the final number.

        :param threshold: How large a gap counts as notable, in rubric levels.
        :returns: True when the gap reaches the threshold.
        """
        return abs(self.spread_r1 - self.spread_final) >= threshold

    def counts_toward_promotion(self) -> bool:
        """Report whether this verdict may count toward a promotion streak.

        A cached verdict never counts, so promotion always rests on a fresh judgment.

        :returns: True for a fresh verdict.
        """
        return not self.cached


class CouncilRun(BaseModel):
    """The record of one council run, apart from its verdict.

    The ballots and the transcript live elsewhere. This model holds what the dashboard
    needs to list a run: who took part, how long it took, and what it cost.
    """

    council_id: str = Field(min_length=1)
    target_id: str = Field(min_length=1)
    cycle_id: str = Field(default="")
    project_id: str = Field(
        default="",
        description=(
            "The project the council scored. The council key carries no project, so a page "
            "checks this before it shows the run. Empty means an older record."
        ),
    )
    shape_name: str = Field(default="default", description="The key under [council].")
    members: int = Field(ge=1)
    rounds: int = Field(ge=1)
    model_mix: list[str] = Field(default_factory=list)
    control_member_id: str | None = None
    ballots: int = Field(default=0, ge=0)
    usage: Usage = Field(default_factory=Usage)
    elapsed_seconds: float = Field(default=0.0, ge=0.0)
    started_at: datetime | None = None
    finished_at: datetime | None = None


class TranscriptEvent(BaseModel):
    """One line of a council transcript.

    One council writes one JSON Lines file. One line per event keeps the file appendable
    while a council runs, so the web UI can stream it.
    """

    type: TranscriptEventType
    at: datetime
    council_id: str = Field(min_length=1)
    member_id: str | None = None
    round: int | None = Field(default=None, ge=1)
    payload: dict[str, object] = Field(default_factory=dict)

    def to_jsonl(self) -> str:
        """Render the event as one line of JSON.

        :returns: One line, with no trailing newline.
        """
        return self.model_dump_json()
