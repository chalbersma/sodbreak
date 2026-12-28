"""A Jira issue, its lease, and a question for a human.

Jira supplies the work. One epic selects it, because a project owns one Jira project and one
epic. Every unfinished issue under that epic is work for sodbreak, and
:func:`~sodbreak.jira.queries.epic_queue` composes the query.

A lease stops two workers from claiming one issue. The lease carries a timeout, so a
crashed worker releases its issue rather than holding it forever.

A start delay holds a new issue back. :meth:`WorkItem.is_held` runs the clock from the time
Jira created the issue, which Jira never moves, so an edit does not extend the wait. It is a
separate question from :meth:`WorkItem.is_claimable`, which answers about the lease alone.

A question is how the loop reaches a person. Two things raise one. The loop may need an
answer it cannot derive, and the Act stage may hit an approval gate. Both land in one queue,
so a human reads one list rather than two.

A summary is how the loop reports back. One :class:`IssueSummary` covers one ISO week of
delivered work on one issue, and it holds one :class:`CycleNote` per successful cycle. The
record is the whole input to the Jira comment, so the comment never reads a cycle again.
"""

from __future__ import annotations

import enum
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

__all__ = [
    "CycleNote",
    "IssueSummary",
    "Lease",
    "Question",
    "QuestionKind",
    "QuestionStatus",
    "StageBar",
    "WorkItem",
    "WorkItemStatus",
]


class WorkItemStatus(enum.StrEnum):
    """How one work item stands inside sodbreak.

    This is sodbreak's own view. The Jira status stays in :attr:`WorkItem.jira_status`,
    because a board owner may rename a Jira status at any time and the engine must not
    depend on the name.
    """

    QUEUED = "queued"
    LEASED = "leased"
    RUNNING = "running"
    BLOCKED = "blocked"
    DONE = "done"
    FAILED = "failed"


class QuestionKind(enum.StrEnum):
    """Why the loop needs a person.

    ``APPROVAL`` comes from the Act stage. The harness raises ``ApprovalRequired`` for a
    command that matches its ask list, and the platform turns that into a question.
    ``CLARIFICATION`` comes from a stage that cannot derive an answer from the issue text.
    """

    APPROVAL = "approval"
    CLARIFICATION = "clarification"
    PROMOTION = "promotion"
    DEMOTION = "demotion"


class QuestionStatus(enum.StrEnum):
    """How one question stands."""

    OPEN = "open"
    ANSWERED = "answered"
    EXPIRED = "expired"
    WITHDRAWN = "withdrawn"


class Lease(BaseModel):
    """A time limited claim on one work item.

    :attr:`owner` names the worker. :attr:`expires_at` is what makes a crash recoverable.
    A worker that dies holds the lease only until it lapses.
    """

    owner: str = Field(min_length=1, description="The worker id that holds the claim.")
    acquired_at: datetime
    expires_at: datetime

    def is_expired(self, now: datetime) -> bool:
        """Report whether the lease has lapsed.

        :param now: The time to test against.
        :returns: True when another worker may claim the item.
        """
        return now >= self.expires_at

    def seconds_left(self, now: datetime) -> float:
        """Return how long the lease still holds.

        :param now: The time to measure from.
        :returns: The remaining seconds. A lapsed lease returns 0.0.
        """
        return max(0.0, (self.expires_at - now).total_seconds())

    def renewed(self, now: datetime, seconds: int) -> Lease:
        """Return the same lease with a later expiry.

        A long Act run outlives one lease period, so the worker renews rather than
        reacquires. Reacquiring would let a second worker slip in between.

        :param now: The current time.
        :param seconds: How long the renewed lease holds.
        :returns: A new lease.
        """
        return Lease(
            owner=self.owner,
            acquired_at=self.acquired_at,
            expires_at=now + timedelta(seconds=seconds),
        )


class WorkItem(BaseModel):
    """One Jira issue, mapped onto what the loop needs.

    The loop treats every text field here as untrusted input. Anyone who can comment on an
    issue can write into it, and that text reaches a model prompt. So the Act agent runs
    behind ``PromptInjectionDefender`` and inside a sandbox.
    """

    key: str = Field(min_length=1, description="The Jira issue key, such as SOD-412.")
    summary: str = Field(default="")
    description: str = Field(default="")
    issue_type: str = Field(default="")
    priority: str = Field(default="")
    labels: list[str] = Field(default_factory=list)
    url: str = Field(default="")
    jira_status: str = Field(default="", description="The status name Jira reported.")
    parent_key: str = Field(
        default="",
        description="The epic the issue hangs under. A reader confirms the queue from it.",
    )
    jira_created_at: datetime | None = Field(
        default=None,
        description="When Jira created the issue. The start delay runs from this.",
    )
    jira_updated_at: datetime | None = Field(
        default=None,
        description="When Jira last changed the issue.",
    )
    resolved_at: datetime | None = Field(
        default=None,
        description="When Jira resolved the issue. None means no resolution is recorded.",
    )
    status: WorkItemStatus = WorkItemStatus.QUEUED
    lease: Lease | None = None
    branch: str | None = None
    workspace: str | None = Field(
        default=None,
        description="The worktree path, while one exists.",
    )
    cycle_ids: list[str] = Field(default_factory=list)
    token_multiplier: float | None = Field(
        default=None,
        gt=0.0,
        description="Scale the cycle token ceiling for the next cycle alone, then clear.",
    )
    skip_start_delay: bool = Field(
        default=False,
        description="A person asked to start this issue before the delay elapsed.",
    )
    refresh_from_origin: bool = Field(
        default=False,
        description="Pull the work branch forward from origin before the next cycle starts.",
    )
    updated_at: datetime | None = None

    def is_claimable(self, now: datetime) -> bool:
        """Report whether a worker may claim this item.

        :param now: The current time.
        :returns: True when no live lease holds the item.
        """
        if self.status in (WorkItemStatus.DONE, WorkItemStatus.FAILED):
            return False
        return self.lease is None or self.lease.is_expired(now)

    def held_until(self, delay_seconds: int) -> datetime | None:
        """Return when the start delay ends, or None when no delay applies.

        Three cases return ``None``. A delay of zero turns the feature off. A waived delay
        means a person already asked for the work. And an absent create time fails open,
        because Jira always sets ``created``, so a missing value means a client problem
        rather than a new issue. A frozen queue is the worse failure.

        This answers the clock alone. It still returns a time after the wait ends, so a
        page can print when the issue became claimable. Ask :meth:`is_held` whether the
        wait still holds.

        :param delay_seconds: The configured wait, from ``jira.start_delay_seconds``.
        :returns: The time the wait ends, or ``None``.
        """
        if delay_seconds <= 0 or self.skip_start_delay or self.jira_created_at is None:
            return None
        created = self.jira_created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        return created + timedelta(seconds=delay_seconds)

    def is_held(self, now: datetime, delay_seconds: int) -> bool:
        """Report whether the start delay has yet to elapse.

        A person writes an issue and then keeps editing it. A cycle that starts at once
        plans against half an issue. So a new issue waits.

        This is a second question beside :meth:`is_claimable`, not part of it. That method
        answers whether a lease holds the item, and the work detail page prints its answer.

        :param now: The current time.
        :param delay_seconds: The configured wait, from ``jira.start_delay_seconds``.
        :returns: True when a worker must leave the item alone for now.
        """
        ends = self.held_until(delay_seconds)
        return ends is not None and now < ends

    def branch_name(self, prefix: str = "sodbreak/") -> str:
        """Return the work branch name for this item.

        The branch carries the issue key, so a reviewer can find the issue from the branch
        and the forge layer can refuse anything that is not a work branch.

        :param prefix: The configured branch prefix.
        :returns: The branch name.
        """
        return f"{prefix}{self.key.lower()}"

    def prompt_text(self) -> str:
        """Render the issue as the text a planning stage reads.

        :returns: The summary and the description, joined.
        """
        if not self.description:
            return self.summary
        return f"{self.summary}\n\n{self.description}"

    def recent_cycle_ids(self) -> list[str]:
        """Return the cycle ids with the newest first.

        ``cycle_ids`` grows by append, so it reads oldest first. A person who opens a work
        item wants the last run, and an item that failed several times buries that run at
        the bottom. So the page reads this instead.

        This reverses rather than sorts. A cycle id starts with its timestamp, so a sort
        would usually agree, but the append order is the real sequence and a sort would
        quietly reorder two cycles that started in the same second.

        :returns: A new list, newest first.
        """
        return list(reversed(self.cycle_ids))


class Question(BaseModel):
    """One question waiting on a person.

    An answer arrives either through the web UI or through a Jira comment, and the poller
    reads both. ``DenyUnanswered`` covers the unattended path, so a worker never blocks
    forever on an unanswered approval.

    :attr:`tool_call_id` is what makes an approval applicable. The harness matches a
    deferred result to its request by that id, so an approval that loses it cannot resume
    the run it came from. See :meth:`~sodbreak.loop.stages.ActStage.approvals`.
    """

    id: str = Field(min_length=1)
    issue_key: str = Field(min_length=1)
    kind: QuestionKind = QuestionKind.CLARIFICATION
    text: str = Field(min_length=1)
    context: str = Field(default="", description="What the loop was doing when it asked.")
    options: list[str] = Field(
        default_factory=list,
        description="Allowed answers, when the question is a choice. Empty means free text.",
    )
    cycle_id: str | None = None
    step_id: str | None = None
    tool_call_id: str | None = Field(
        default=None,
        description="The harness tool call an approval answers. None for every other kind.",
    )
    status: QuestionStatus = QuestionStatus.OPEN
    answer: str | None = None
    answered_by: str | None = None
    answered_at: datetime | None = None
    created_at: datetime | None = None
    expires_at: datetime | None = Field(
        default=None,
        description="When an unanswered question becomes a denial. None means it waits.",
    )
    jira_comment_id: str | None = None

    def is_open(self, now: datetime) -> bool:
        """Report whether the question still waits on an answer.

        :param now: The current time.
        :returns: True while the question is open and unexpired.
        """
        if self.status is not QuestionStatus.OPEN:
            return False
        return self.expires_at is None or now < self.expires_at

    def answered(self, answer: str, by: str, at: datetime) -> Question:
        """Return the question with an answer recorded.

        :param answer: The answer text.
        :param by: Who answered.
        :param at: When they answered.
        :raises ValueError: The answer is not one of the offered options.
        :returns: A new instance.
        """
        if self.options and answer not in self.options:
            allowed = ", ".join(self.options)
            raise ValueError(f"answer {answer!r} is not an option. Allowed: {allowed}")
        return self.model_copy(
            update={
                "status": QuestionStatus.ANSWERED,
                "answer": answer,
                "answered_by": by,
                "answered_at": at,
            }
        )


class StageBar(BaseModel):
    """One bar on the Gantt chart, copied out of a stage record.

    The bar is a copy rather than a reference. A comment that reads a cycle again would
    need every cycle of the week in hand, and a pruned cycle would then drop a bar. The
    numbers here are small and they never change, so the summary keeps its own.

    :ivar minutes: How long the stage ran, rounded to a whole minute. A fast stage rounds
        to zero. The chart floors a zero, because Mermaid draws nothing from no duration.
    """

    stage: str = Field(min_length=1)
    started_at: datetime
    minutes: int = Field(ge=0)


class CycleNote(BaseModel):
    """What one successful cycle delivered, in prose a person can read.

    One note is written once and never rewritten. A cycle that runs on Friday must not pay
    a model to restate Monday's work, so the comment assembles the stored notes instead.

    :ivar finished_at: When the cycle finished, in UTC. :meth:`IssueSummary.days` converts
        it, and nothing else reads a zone.
    :ivar headline: The commit subject the cycle already wrote.
    :ivar body: The paragraph the summarizer wrote, or the headline when no model ran.
    """

    cycle_id: str = Field(min_length=1)
    finished_at: datetime
    headline: str = Field(default="")
    body: str = Field(default="")
    pull_request_url: str | None = None
    stage_bars: list[StageBar] = Field(default_factory=list)
    usd: float = Field(default=0.0, ge=0.0)
    tokens: int = Field(default=0, ge=0)


class IssueSummary(BaseModel):
    """One ISO week of delivered work on one issue, and the comment that carries it.

    One comment covers one week. A long lived issue runs many cycles, and one comment per
    cycle would bury the issue. So a cycle inside the week edits the existing comment, and
    a cycle in a new week starts a new one.

    :ivar week: The ISO week, such as ``2026-W52``. The sort key carries the same value.
    :ivar timezone: The IANA zone that named the week and that names each day. The record
        keeps it, so a later change to ``jira.summary_timezone`` cannot regroup a week that
        is already written.
    :ivar issue_cycles: How many cycles have run on the issue to date, across every week.
        The header states it, and storing it keeps the comment a pure function of this
        record.
    :ivar revision: How many times the comment has been written. The chart file name
        carries it, because Jira keeps two attachments of the same name.
    """

    issue_key: str = Field(min_length=1)
    week: str = Field(min_length=1)
    timezone: str = Field(
        default="UTC",
        description="The zone that grouped this week. The channel always sets it.",
    )
    comment_id: str = Field(default="")
    attachment_id: str = Field(default="")
    revision: int = Field(default=0, ge=0)
    issue_cycles: int = Field(default=0, ge=0)
    notes: list[CycleNote] = Field(default_factory=list)
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def zone(self) -> ZoneInfo:
        """Return the zone that names the day.

        :raises ZoneInfoNotFoundError: The stored name is not an IANA zone.
        :returns: The zone.
        """
        return ZoneInfo(self.timezone)

    def holds(self, cycle_id: str) -> bool:
        """Report whether this week already covers one cycle.

        A report may replay, and a second note for one cycle would double the day entry.

        :param cycle_id: The cycle to look for.
        :returns: True when a note for that cycle exists.
        """
        return any(note.cycle_id == cycle_id for note in self.notes)

    def days(self) -> list[tuple[date, list[CycleNote]]]:
        """Group the notes by calendar day, oldest first.

        The comment body and the chart both read this one method, so the two cannot
        disagree about which day a cycle belongs to.

        :returns: One pair per day. Each pair holds the date and its notes, oldest first.
        """
        zone = self.zone()
        grouped: dict[date, list[CycleNote]] = defaultdict(list)
        for note in sorted(self.notes, key=lambda held: held.finished_at):
            moment = note.finished_at
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=UTC)
            grouped[moment.astimezone(zone).date()].append(note)
        return [(day, grouped[day]) for day in sorted(grouped)]
