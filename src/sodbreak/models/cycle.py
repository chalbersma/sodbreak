"""One cycle of Improve, Plan, Act, and Observe.

The four stages always run in that order, and :data:`STAGE_ORDER` holds it. Improve scores
the project. Plan writes the next plan. Act carries it out and opens a pull request.
Observe scores the project again and compares.

A cycle is the unit the budget applies to. :mod:`sodbreak.loop.budget` enforces the cycle
ceilings itself, because the harness sees one run at a time and cannot see a total across
several runs.

:var STAGE_ORDER: The four stages, in the order they run.
:var TOKEN_LIMIT_SHARE: The share of its token allowance a stage reaches to count as limited.
:var CONTINUE_LABEL: What a conversational Act turn labels its transcript with.
"""

from __future__ import annotations

import enum
from datetime import datetime

from pydantic import BaseModel, Field

from sodbreak.models.usage import Usage

__all__ = [
    "CONTINUE_LABEL",
    "STAGE_ORDER",
    "TOKEN_LIMIT_SHARE",
    "ActUnverified",
    "AskKind",
    "Continuation",
    "ContinuationStatus",
    "Cycle",
    "CycleStatus",
    "Stage",
    "StageRecord",
    "StageStatus",
]


class Stage(enum.StrEnum):
    """One of the four stages of a cycle, or the one step a person asks for afterwards.

    ``REBASE`` is not in :data:`STAGE_ORDER`. No cycle runs it on its own. A person asks a
    finished cycle for it, and the worker records what happened as a stage record so the
    cycle page shows it beside the four stages that ran.
    """

    IMPROVE = "improve"
    PLAN = "plan"
    ACT = "act"
    OBSERVE = "observe"
    REBASE = "rebase"


#: The stages in the order they run. The engine walks this tuple.
STAGE_ORDER: tuple[Stage, ...] = (Stage.IMPROVE, Stage.PLAN, Stage.ACT, Stage.OBSERVE)

#: The share of its token allowance a stage reaches to count as limited.
#:
#: A stage never uses its allowance exactly. The harness checks the total before each
#: request, so a run stops on the request that would cross the line rather than on the token
#: that crosses it. One observed Act run finished at 0.9928 of its allowance, which is 14,146
#: tokens short on a ceiling near two million.
#:
#: So the threshold sits at 0.95. That is low enough to catch a run the harness stopped, and
#: high enough that a stage which simply did a lot of work does not trip it.
TOKEN_LIMIT_SHARE: float = 0.95

#: What a conversational Act turn labels its transcript with. The turn number follows it.
#:
#: The label is how a stage record says a person asked for that run. Nothing else records it,
#: and two rules read it. ``max_act_runs`` bounds the autonomous retries rather than the
#: turns, and the next turn number counts the turns already written.
CONTINUE_LABEL: str = "transcript:continue:"


class StageStatus(enum.StrEnum):
    """How one stage of a cycle ended."""

    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    SKIPPED = "skipped"
    FAILED = "failed"


class CycleStatus(enum.StrEnum):
    """How one cycle stands.

    ``BLOCKED`` means the cycle waits on a human. An approval request and an unanswered
    question both land here, and the question queue in the web UI is how they clear.
    """

    PENDING = "pending"
    RUNNING = "running"
    BLOCKED = "blocked"
    DONE = "done"
    FAILED = "failed"


class ContinuationStatus(enum.StrEnum):
    """How one requested turn stands."""

    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class AskKind(enum.StrEnum):
    """What a person asked one cycle for.

    Every kind travels as one :class:`Continuation`, because every kind is a person asking a
    worker to do one thing on one cycle and read the answer on the cycle page. The worker
    dispatches on the kind. ``TURN`` runs one more Act turn in the saved conversation, and
    it is what the ask meant before kinds existed. ``PR`` runs a turn framed to finish the
    work and deliver a pull request. ``REPORT``, ``TICKETS``, and ``OPS`` run the three
    errands over the cycle's issue, narrowed to what the person asked. ``REBASE`` rebases the
    work branch onto the default branch and resolves what conflicts. ``SUMMARY`` posts the
    weekly Jira comment for the cycle's issue again, from the stored week the message names,
    which is how a person repairs a comment a Jira outage lost or reads one before the week
    ends.
    """

    TURN = "turn"
    PR = "pr"
    REPORT = "report"
    TICKETS = "tickets"
    OPS = "ops"
    REBASE = "rebase"
    SUMMARY = "summary"

    @property
    def runs_an_errand(self) -> bool:
        """Report whether the worker answers this ask with an errand rather than a turn.

        :returns: True for a report, a tickets, and an ops ask.
        """
        return self in (AskKind.REPORT, AskKind.TICKETS, AskKind.OPS)


class Continuation(BaseModel):
    """What a person told one cycle to do, and whether a worker has run it.

    The web process must not run an agent turn inside a request. A turn takes minutes and a
    request answers in milliseconds. So a person writes one of these, the worker claims it
    on its next poll, and the page polls until the status moves.

    :attr:`turn` records which turn the worker ran, so the page can link the transcript the
    turn wrote. It stays at zero until a worker finishes the run. An errand ask runs no
    turn, and records what it delivered on :attr:`result_key`, :attr:`filed_issue_keys`,
    and :attr:`result_text` instead.
    """

    id: str = Field(min_length=1)
    cycle_id: str = Field(min_length=1)
    project_id: str = Field(
        default="",
        description=(
            "The project the cycle belongs to, copied from the cycle so a worker filters the "
            "waiting turns without a second read. Empty means an older record."
        ),
    )
    kind: AskKind = Field(
        default=AskKind.TURN,
        description="What the person asked for. A record from before kinds existed is a turn.",
    )
    message: str = Field(min_length=1, description="What the person told the Act run to do.")
    result_key: str = Field(
        default="", description="The blob key of the report a report ask wrote, when one did."
    )
    filed_issue_keys: list[str] = Field(
        default_factory=list, description="The Jira issues a tickets ask filed."
    )
    result_text: str = Field(
        default="", description="What an errand ask concluded, in the model's one sentence."
    )
    status: ContinuationStatus = ContinuationStatus.QUEUED
    asked_by: str = Field(default="web", description="Who asked. It goes into the log line.")
    claimed_by: str = Field(
        default="",
        description="The worker that claimed it. Empty until one does, so a page can say who.",
    )
    turn: int = Field(default=0, ge=0, description="Which turn ran it. Zero means none yet.")
    error: str | None = Field(default=None, description="Why the turn failed, when it did.")
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def is_waiting(self) -> bool:
        """Report whether a worker has yet to claim this turn.

        :returns: True while the turn sits in the queue.
        """
        return self.status is ContinuationStatus.QUEUED

    def is_finished(self) -> bool:
        """Report whether the turn needs no more work.

        :returns: True when the turn is done or failed.
        """
        return self.status in (ContinuationStatus.DONE, ContinuationStatus.FAILED)


class ActUnverified(BaseModel):
    """One Act run edited code and never got a check to pass.

    The Act stage refuses to commit a run that carries one of these. A commit that breaks
    the linter is worse than no commit, because a person then finds the break by reading CI
    rather than by reading a stage record.

    Three paths end here, and all three are correct.

    1. The checks ran and one of them failed. :attr:`failed_commands` names it.
    2. The run edited code and ran no check at all, through every redirect the gate had.
       :attr:`failed_commands` is then empty, which is the signal to read.
    3. The run reached a token ceiling. ``WrapUpAtLimits`` makes the final request answer
       with no tools, so no check can run after it. The record then reads both
       :meth:`StageRecord.hit_token_limit` and this, and a retry raises the ceiling.

    The worktree keeps the edits either way, so a retry under ``max_act_runs`` loses no
    work.

    This sits here rather than in :mod:`sodbreak.act.protocol` so that
    :class:`StageRecord` can carry one. :mod:`sodbreak.models` is the lowest layer, and it
    imports no stage code. :mod:`sodbreak.act.protocol` re-exports the name.
    """

    attempts: int = Field(
        default=0,
        ge=0,
        description="How many times the gate sent the model back to its tools.",
    )
    failed_commands: list[str] = Field(
        default_factory=list,
        description="Every check whose latest run since the last edit failed.",
    )

    def summary(self) -> str:
        """Render the one line the stage record carries.

        :returns: A short sentence for the dashboard.
        """
        if not self.failed_commands:
            return f"no check ran after {self.attempts} redirects"
        named = ", ".join(self.failed_commands)
        return f"these checks failed after {self.attempts} redirects: {named}"


class StageRecord(BaseModel):
    """What happened in one stage.

    :attr:`blob_keys` points at the large output. A transcript, a diff, and an evidence
    pack all live in the blob store, and the record holds the key. This keeps the record
    small and the audit trail complete.
    """

    cycle_id: str = Field(min_length=1)
    index: int = Field(ge=0, description="Position in the cycle, counting from zero.")
    stage: Stage
    status: StageStatus = StageStatus.PENDING
    started_at: datetime | None = None
    finished_at: datetime | None = None
    usage: Usage = Field(default_factory=Usage)
    blob_keys: dict[str, str] = Field(
        default_factory=dict,
        description="A label mapped to a blob store key, such as transcript or diff.",
    )
    summary: str = Field(default="", description="One line for the dashboard.")
    error: str | None = Field(default=None, description="Why the stage failed, when it did.")
    token_limit: int | None = Field(
        default=None,
        ge=0,
        description="The tokens this stage was allowed, which is what the cycle had left.",
    )
    unverified: ActUnverified | None = Field(
        default=None,
        description="Set when the Act run edited code and got no check to pass. Nothing committed.",
    )
    conversation_id: str | None = Field(
        default=None,
        description="The Act conversation this stage saved, which `sodbreak cycle say` re-opens.",
    )

    def is_continuation(self) -> bool:
        """Report whether a person asked for this run rather than the engine.

        A conversational turn labels its transcript with :data:`CONTINUE_LABEL`, so the
        label is the record of who asked. ``max_act_runs`` reads this and skips a turn,
        because that ceiling bounds an autonomous retry loop rather than a person.

        :returns: True when this record came from a turn a person started.
        """
        return any(label.startswith(CONTINUE_LABEL) for label in self.blob_keys)

    def elapsed_seconds(self) -> float | None:
        """Return the wall time the stage took.

        :returns: The elapsed seconds, or None while the stage has not finished.
        """
        if self.started_at is None or self.finished_at is None:
            return None
        return (self.finished_at - self.started_at).total_seconds()

    def token_share(self) -> float | None:
        """Report how much of its token allowance this stage used.

        :returns: The share, from 0.0 upward, or None when no allowance was recorded.
        """
        if not self.token_limit:
            return None
        return self.usage.total_tokens / self.token_limit

    def hit_token_limit(self) -> bool:
        """Report whether this stage stopped because it ran out of tokens.

        Nothing raises on this path, which is why the flag has to be derived. ``Act`` runs
        under ``WrapUpAtLimits``, so a run that nears its ceiling returns a partial report
        rather than an error. The stage then reads ``failed`` because plan steps failed, and
        no record says the ceiling was the reason.

        So this compares what the stage used against what it was allowed. A stage at or
        above :data:`TOKEN_LIMIT_SHARE` of its allowance had no room to continue, whatever
        its report says.

        :returns: True when the stage used its whole token allowance.
        """
        share = self.token_share()
        return share is not None and share >= TOKEN_LIMIT_SHARE


class Cycle(BaseModel):
    """One pass of the four stages."""

    id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    maturity: int = Field(ge=1, le=10, description="The project maturity this cycle ran at.")
    status: CycleStatus = CycleStatus.PENDING
    work_item_key: str | None = Field(
        default=None,
        description="The Jira issue that supplied the work. None for a scheduled cycle.",
    )
    stages: list[StageRecord] = Field(default_factory=list)
    dry_run: bool = Field(
        default=False,
        description="Run every stage but open no pull request and push no branch.",
    )
    branch: str | None = None
    discarded_commits: bool = Field(
        default=False,
        description="This cycle threw the branch away, so every push it makes needs a lease.",
    )
    pull_request_url: str | None = None
    rejected_at: datetime | None = Field(
        default=None,
        description=(
            "When a person rejected what this cycle delivered. The next cycle on the issue "
            "then starts from the default branch and reads the rejection note."
        ),
    )
    rejected_by: str = Field(default="", description="Who rejected it.")
    created_at: datetime | None = None
    finished_at: datetime | None = None

    def stage_record(self, stage: Stage) -> StageRecord | None:
        """Return the record for one stage.

        Observe and Improve both score the project, so a later design may run one stage
        twice. This returns the first match, which is the one the engine wrote.

        :param stage: The stage to look up.
        :returns: The record, or None when the stage has not started.
        """
        for record in self.stages:
            if record.stage is stage:
                return record
        return None

    def usage(self) -> Usage:
        """Return the cost of every stage so far.

        :returns: The rolled up usage.
        """
        return Usage.total([record.usage for record in self.stages])

    def limited_stages(self) -> list[StageRecord]:
        """Return every stage that used its whole token allowance.

        The cycle detail page reads this to decide whether to explain the retry form. A
        template cannot call :meth:`StageRecord.hit_token_limit` through ``selectattr``,
        because Jinja takes the bound method rather than its result.

        :returns: The limited stage records, in the order they ran.
        """
        return [record for record in self.stages if record.hit_token_limit()]

    def unverified_stages(self) -> list[StageRecord]:
        """Return every stage that edited code and got no check to pass.

        The cycle detail page reads this to explain why a run with edits in it committed
        nothing.

        :returns: The unverified stage records, in the order they ran.
        """
        return [record for record in self.stages if record.unverified is not None]

    def conversation_id(self) -> str | None:
        """Return the Act conversation this cycle may continue.

        A cycle runs Act more than once. A retry and an answered approval both write their
        own record, so the newest saved conversation is the one a further turn continues.
        Reading the records rather than a counter is what makes a resumed cycle honest,
        which is the same reason
        :meth:`~sodbreak.loop.budget.CycleBudget.from_cycle` reads them.

        :returns: The conversation id, or ``None`` when no Act run saved one.
        """
        for record in reversed(self.stages):
            if record.stage is Stage.ACT and record.conversation_id:
                return record.conversation_id
        return None

    def is_finished(self) -> bool:
        """Report whether the cycle needs no more work.

        :returns: True when the cycle is done or failed.
        """
        return self.status in (CycleStatus.DONE, CycleStatus.FAILED)

    def next_stage(self) -> Stage | None:
        """Return the stage the engine should run next.

        :returns: The next stage, or None when every stage has finished.
        """
        finished = {
            record.stage
            for record in self.stages
            if record.status in (StageStatus.DONE, StageStatus.SKIPPED)
        }
        for stage in STAGE_ORDER:
            if stage not in finished:
                return stage
        return None
