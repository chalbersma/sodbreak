"""The polling loop for one project.

The project worker holds six jobs. It claims one issue from the queue, it runs that issue,
it reports the outcome back to the queue, it tells the issue what the run delivered, it runs
the Act turns people ask for, and it runs the scores people ask for. Everything else arrives
already built, so this module holds no construction logic and no stage logic.

One process serves every enabled project, and :mod:`sodbreak.worker.fleet` is the loop that
does so. It holds one :class:`ProjectWorker` per project and asks each for one
:meth:`ProjectWorker.poll_once` in turn. :meth:`ProjectWorker.run` is the same loop over one
project alone, and both run the same poll step, so the decisions below hold whichever loop
is running. Each project worker reads its own queues and nothing else's. The status index is
shared, so the turn queue, the score queue, and the work queue all filter by project, and a
worker that claims a turn or a score writes its own id on it.

Eleven behaviours in here need stating, because each one is a decision rather than an
implementation detail.

A claimed issue is not always a cycle
    Three Jira labels ask for something other than a pull request, and
    :meth:`ProjectWorker.run_item` branches on the work kind to serve them. See
    :mod:`sodbreak.loop.errands`. Everything around that branch is shared. One lease, one
    heartbeat, one set of status transitions and one ``except`` cover every kind, because
    none of those depends on what the run produced. A worker that holds no errand context
    fails such an issue rather than running a cycle for it, because a cycle would edit the
    repository and open the pull request the label asked it not to open.

A requested turn runs before a new issue
    A person waiting on a page is worth more than the next issue in the queue. A turn also
    runs one stage rather than four, so it finishes far sooner. See :meth:`ProjectWorker.run_turn`.

A blocked issue keeps its lease
    A blocked cycle waits on a person. Releasing the lease would make the issue claimable
    again at once, and the worker would re-claim it on the next poll and block again. So
    the lease stays, and its expiry doubles as the retry delay. A person has a full lease
    period to answer.

A failed cycle releases the lease, and a failed item is not claimable
    :meth:`~sodbreak.models.work.WorkItem.is_claimable` refuses a ``DONE`` item and a
    ``FAILED`` one. So releasing the lease on a failure returns the record to a clean state
    without feeding the item back into the queue.

A long run renews the lease
    An Act run can outlive one lease period. A lapsed lease lets a second worker claim the
    same issue, and two agents would then write to one branch. So the worker renews in the
    background while a cycle runs. ``worker.heartbeat_fraction`` sets the interval.

One bad cycle does not stop the worker
    The engine already catches a failing stage. It does not catch a failure before the
    first stage, such as git refusing to create the worktree. The loop catches that, marks
    the item failed, and polls again. An unattended worker that dies on one bad issue stops
    working on every other issue too, which is the worse failure.

A Jira that does not answer gets a few more tries
    The queue poll is one Jira search, and a site that times out once raised
    :class:`~sodbreak.jira.client.JiraError` straight out of :meth:`ProjectWorker.run`. One read
    timeout then ended an unattended worker, which is the same bad trade the entry above
    rejects. So the loop now counts consecutive failures and waits between them. See
    :meth:`ProjectWorker._poll_backoff`.

    Only :class:`~sodbreak.jira.client.JiraUnavailableError` waits. A wrong credential and a
    wrong epic are not transient, and retrying either one holds a broken process open for
    minutes before it dies anyway.

    The wait is an ``await`` in the loop rather than a retry inside the Jira client, for two
    reasons. The client is synchronous, so a retry in there would block the event loop and
    stop the heartbeat, and the page would call a waiting worker dead. And waiting here
    returns to the top of the loop, so a person can still pause the queue and a requested
    Act turn still runs while Jira is away.

The worker says whether it runs
    The web process shares nothing with the worker but the two stores, so it cannot see a
    process or a port. The worker writes one :class:`~sodbreak.models.worker.WorkerHeartbeat`
    record on a timer, and the page header reads it. A worker that dies writes nothing, and
    the record then goes stale. See :meth:`ProjectWorker._pulse`.

A failed summary never fails a cycle
    The weekly Jira comment reports work that already shipped. A model that refuses, a Jira
    that rejects the edit, and a chart that does not render are each a cosmetic loss. So
    :meth:`ProjectWorker._summarize` catches everything and the cycle result still reaches the
    caller. The worker is also the process that posts it, because it is the one that holds
    both the Jira client and the renderer.

An idle poll grooms the framework
    A cycle starts only when the queue hands the worker an issue, so the maturity framework
    needs a way to ask for one. :meth:`ProjectWorker._groom` files it. It runs on a poll that
    claimed nothing, so it never delays real work, and an empty queue is the moment the
    answer matters. A groom failure never stops the worker, for the reason above.

A requested score runs before the groom, on the same idle poll
    A person presses a button on the targets page and the worker runs the councils. See
    :meth:`ProjectWorker.run_score`. The score runs first and the groom reads what it wrote, so a
    target that drops below the pass level gets its Jira issue drafted in the same poll
    rather than in the next one. A score failure never stops the worker either. It records
    the reason on the request, and the targets page reads it there.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import enum
import logging
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sodbreak.councils.assessment import Assessor
from sodbreak.councils.prompts import render
from sodbreak.jira.client import JiraUnavailableError
from sodbreak.jira.groom import GroomChannel
from sodbreak.jira.summary import (
    SummaryChannel,
    ask_note,
    failed_note,
    rebase_note,
    rejected_note,
    week_of,
)
from sodbreak.loop.budget import council_limits
from sodbreak.loop.continuations import ContinuationError, ContinuationQueue
from sodbreak.loop.engine import CycleEngine
from sodbreak.loop.errands import ErrandContext, ErrandResult, OpsRun, PlanningRun, errand_for
from sodbreak.loop.rebase import RebaseRun
from sodbreak.loop.rejections import rejections_for
from sodbreak.loop.scoring_requests import ScoreRequestError, ScoreRequestQueue
from sodbreak.loop.spend import SpendLedger
from sodbreak.loop.stages import ScoringStage, commit_subject, next_turn
from sodbreak.models.cycle import AskKind, CycleStatus, StageStatus
from sodbreak.models.work import WorkItemStatus, WorkKind
from sodbreak.models.worker import WorkerHeartbeat, WorkerState
from sodbreak.storage.base import Record, RecordKind, StorageError
from sodbreak.storage.keys import EVERY_TARGET, worker_key

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from pathlib import Path

    from sodbreak.act.protocol import ActExecutor
    from sodbreak.config import Settings
    from sodbreak.forges.base import Forge
    from sodbreak.forges.workspace import WorkspaceManager
    from sodbreak.jira.feedback import FeedbackChannel
    from sodbreak.jira.queue import WorkQueue
    from sodbreak.llm.registry import ModelRegistry
    from sodbreak.loop.engine import CycleResult
    from sodbreak.models.cycle import Continuation, Cycle
    from sodbreak.models.score import ScoreRequest
    from sodbreak.models.target import Target
    from sodbreak.models.work import CycleNote, WorkItem
    from sodbreak.storage.base import BlobStore, RecordStore
    from sodbreak.targets.registry import TargetRegistry

__all__ = [
    "MAX_PULSE_SECONDS",
    "MIN_HEARTBEAT_SECONDS",
    "PollKind",
    "PollOutcome",
    "ProjectWorker",
    "UnitKind",
    "WorkUnit",
    "WorkerReport",
    "WorkerStop",
    "heartbeat_interval",
    "pulse_interval",
    "stop_task",
]

LOGGER = logging.getLogger(__name__)

#: The shortest lease renewal interval the worker uses, whatever the configuration says.
MIN_HEARTBEAT_SECONDS = 1.0

#: The longest gap between two heartbeat writes, whatever ``worker.poll_seconds`` says. A
#: worker that polls once an hour would otherwise look dead for most of that hour.
MAX_PULSE_SECONDS = 60.0


class WorkerStop(enum.StrEnum):
    """Why the polling loop ended.

    Every value except :attr:`INTERRUPT` is a normal exit. A caller reads this to decide
    the process exit code.
    """

    MAX_CYCLES = "max_cycles"
    MAX_POLLS = "max_polls"
    IDLE = "idle"
    PAUSED = "paused"
    INTERRUPT = "interrupt"
    UNIT = "unit"
    NOTHING_TO_DO = "nothing_to_do"


class PollKind(enum.StrEnum):
    """What one poll of one project did.

    The loop reads this to decide what to count, whether to stop, and whether to sleep. The
    fleet reads it to decide whether to move on to the next project.

    ``PAUSED`` and ``IDLE`` are both polls that claimed nothing, and both count as idle. They
    stay apart because a drained run stops with a different word for each. ``WAITING`` is a
    poll Jira did not answer, which is neither idle nor a claim, and it carries the delay to
    wait before asking again.
    """

    PAUSED = "paused"
    TURN = "turn"
    ITEM = "item"
    IDLE = "idle"
    WAITING = "waiting"
    SCORE = "score"
    GROOM = "groom"


class UnitKind(enum.StrEnum):
    """One named unit of work an ephemeral worker is started for.

    The dispatcher starts one Kubernetes Job per unit, and the Job runs
    :meth:`ProjectWorker.run_unit` for exactly that unit. ``ISSUE`` is a Jira issue by key,
    ``ASK`` an ask by id, ``SCORE`` a requested score by target id, and ``GROOM`` the
    framework groom, which has no id of its own.
    """

    ISSUE = "issue"
    ASK = "ask"
    SCORE = "score"
    GROOM = "groom"


@dataclass(slots=True, frozen=True)
class WorkUnit:
    """One named unit of work.

    :ivar kind: What kind of unit.
    :ivar id: The issue key, the ask id, the target id, or ``groom``.
    :ivar issue: The issue whose branch the unit works in, when it works in one. An issue
        unit names itself and an ask names the issue of its cycle. The dispatcher reads it,
        so one issue gets one Job at a time whatever the Job runs. Nothing else does.
    """

    kind: UnitKind
    id: str
    issue: str | None = None

    def label(self) -> str:
        """Render the unit for a log line or a Job name.

        :returns: ``kind:id``.
        """
        return f"{self.kind.value}:{self.id}"


@dataclass(slots=True, frozen=True)
class PollOutcome:
    """What one :meth:`ProjectWorker.poll_once` call did.

    :ivar kind: What the poll did.
    :ivar delay: How long to wait before polling this project again. Only a ``WAITING`` poll
        sets it, and the loop sleeps for it in place of the usual poll interval.
    """

    kind: PollKind
    delay: float = 0.0

    @property
    def claimed(self) -> bool:
        """Report whether the poll took a unit of work.

        :returns: True for a turn and for an item.
        """
        return self.kind in (PollKind.TURN, PollKind.ITEM)

    @property
    def idle(self) -> bool:
        """Report whether the poll had nothing to claim.

        :returns: True for a paused project and for an empty queue.
        """
        return self.kind in (PollKind.PAUSED, PollKind.IDLE)


@dataclass(slots=True)
class WorkerReport:
    """What one worker run produced.

    :ivar cycles: One result per cycle that ran, in run order.
    :ivar turns: One result per requested Act turn that ran, in run order.
    :ivar errands: One result per ops or planning errand that ran, in run order. These are
        kept apart from :attr:`cycles` because an errand ran no stage and produced no pull
        request, so every count in here that reads a cycle record would read nothing.
    :ivar polls: How many times the worker asked the queue for work.
    :ivar idle_polls: How many of those polls claimed nothing.
    :ivar stop: Why the loop ended.
    """

    cycles: list[CycleResult] = field(default_factory=list)
    turns: list[CycleResult] = field(default_factory=list)
    errands: list[ErrandResult] = field(default_factory=list)
    polls: int = 0
    idle_polls: int = 0
    stop: WorkerStop = WorkerStop.IDLE

    @property
    def claims(self) -> int:
        """Count the items this worker took off the queue and ran.

        ``max_cycles`` counts this rather than :attr:`cycles` alone. One claim is one item,
        whatever kind it was, so a run bounded at one item stops after one errand as well as
        after one cycle.

        :returns: The count.
        """
        return len(self.cycles) + len(self.errands)

    @property
    def done(self) -> int:
        """Count the cycles that finished every stage.

        :returns: The count.
        """
        return sum(1 for result in self.cycles if result.cycle.status is CycleStatus.DONE)

    @property
    def blocked(self) -> int:
        """Count the cycles that stopped on a question for a person.

        :returns: The count.
        """
        return sum(1 for result in self.cycles if result.blocked)

    @property
    def failed(self) -> int:
        """Count the cycles that gave up.

        :returns: The count.
        """
        return sum(1 for result in self.cycles if result.failed)

    def usd(self) -> float:
        """Add up what every cycle, every turn and every errand spent.

        A cycle reads its stage records, because the engine charges the budget there. A
        turn reads its one outcome instead. The turn appends its stage record to a cycle
        this worker may also have run, so reading the records twice would count that cycle
        twice. An errand carries its own usage and writes no stage record at all.

        :returns: The total, in US dollars.
        """
        cycles = sum(record.usage.usd for result in self.cycles for record in result.cycle.stages)
        turns = sum(outcome.usage.usd for result in self.turns for outcome in result.outcomes)
        errands = sum(result.usage.usd for result in self.errands)
        return cycles + turns + errands

    def summary(self) -> str:
        """Render the run as one line, for a log entry or the CLI.

        :returns: The summary.
        """
        return (
            f"{len(self.cycles)} cycles, {self.done} done, {self.blocked} blocked, "
            f"{self.failed} failed, {len(self.turns)} turns, {len(self.errands)} errands, "
            f"{self.polls} polls, {self.usd():.4f} usd, stopped on {self.stop}"
        )


@dataclass(slots=True)
class ProjectWorker:
    """Poll one project's queue, run one cycle per claimed issue, and report the outcome.

    Every collaborator in here is bound to one project. The engine carries that project's
    settings, the queue polls its Jira site, and the two ask queues filter the shared status
    index down to its cycles. :attr:`project_id` reads the project off the engine, so the
    worker and the engine cannot disagree about whose work this is.

    :ivar queue: The work queue that holds the lease.
    :ivar engine: The cycle engine. One engine serves every cycle, because the engine
        creates its own workspace for each one.
    :ivar poll_seconds: How long to wait after a poll that claimed nothing.
    :ivar backoff_seconds: How long to wait after each consecutive queue poll Jira did not
        answer. The length is the retry count, so one more failure than this list is long
        ends the run. An empty tuple ends the run on the first failure.
    :ivar heartbeat_seconds: How often to renew the lease while a cycle runs. ``0.0``
        renews nothing, which suits a short dry run.
    :ivar pulse_seconds: How often to write this worker's own heartbeat record. ``0.0``
        writes nothing, which keeps every direct construction and every test quiet.
    :ivar dry_run: Push nothing and open no pull request.
    :ivar summary: The weekly Jira comment channel, or ``None`` to write no comment.
    :ivar groom: The framework issue channel, or ``None`` to draft no issue.
    :ivar errands: What an ops or planning errand needs, or ``None`` to run none. A worker
        with no context refuses an errand rather than running a cycle for it, because a
        cycle would edit the repository and open a pull request, which is what the label
        asked it not to do. :meth:`from_settings` always builds one.
    :ivar state: What the worker does right now.
    :ivar cycle_id: The cycle running now, when a requested turn names one.
    :ivar issue_key: The issue running now, when a claim holds one.
    :ivar note: What the last poll refused, for the next heartbeat to carry. ``None`` means
        nothing went wrong.
    :ivar poll_failures: How many queue polls in a row Jira did not answer. A poll that
        answers resets it, so a blip on a Monday does not count against one on a Friday.
    """

    queue: WorkQueue
    engine: CycleEngine
    poll_seconds: float = 30.0
    backoff_seconds: tuple[float, ...] = (30.0, 30.0, 90.0, 200.0)
    heartbeat_seconds: float = 0.0
    pulse_seconds: float = 0.0
    dry_run: bool = False
    summary: SummaryChannel | None = None
    sweep_seconds: float = 900.0
    groom: GroomChannel | None = None
    errands: ErrandContext | None = None
    spend: SpendLedger | None = None

    # The loop writes these four, and :meth:`_pulse` reads them. Keeping them here puts
    # every heartbeat write on one timer rather than scattering writes through the loop.
    state: WorkerState = field(default=WorkerState.IDLE, init=False)
    cycle_id: str | None = field(default=None, init=False)
    issue_key: str | None = field(default=None, init=False)
    note: str | None = field(default=None, init=False)

    #: How many queue polls in a row Jira did not answer.
    poll_failures: int = field(default=0, init=False)
    #: When the weekly summary last swept origin, on the monotonic clock. ``None`` means never.
    _last_sweep: float | None = field(default=None, init=False)

    @property
    def project_id(self) -> str:
        """Return the project this worker serves.

        :returns: The project id the engine's settings carry.
        """
        return str(self.engine.settings.project.id)

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        queue: WorkQueue,
        registry: ModelRegistry,
        targets: TargetRegistry,
        root: Path,
        records: RecordStore | None = None,
        blobs: BlobStore | None = None,
        executor: ActExecutor | None = None,
        git: WorkspaceManager | None = None,
        forge: Forge | None = None,
        feedback: FeedbackChannel | None = None,
        use_cache: bool = True,
        test_models: bool = False,
        dry_run: bool = False,
    ) -> ProjectWorker:
        """Build the worker and its engine from the resolved settings.

        :param settings: The resolved settings.
        :param queue: The work queue.
        :param registry: The role to model mapping.
        :param targets: The loaded target library.
        :param root: The tree to score when there is no workspace.
        :param records: The record store.
        :param blobs: The blob store.
        :param executor: The Act implementation. ``None`` skips the Act stage.
        :param git: The workspace manager. ``None`` works in ``root``.
        :param forge: The forge that opens the pull request.
        :param feedback: The question channel.
        :param use_cache: Allow a verdict cache hit.
        :param test_models: Every model is a test model, so no cost ceiling applies.
        :param dry_run: Push nothing and open no pull request.
        :returns: The worker.
        """
        engine = CycleEngine(
            settings=settings,
            registry=registry,
            targets=targets,
            root=root,
            records=records,
            blobs=blobs,
            executor=executor,
            git=git,
            forge=forge,
            feedback=feedback,
            use_cache=use_cache,
            test_models=test_models,
            remove_workspace=settings.worker.remove_workspace,
        )
        # The queue already holds both collaborators the channel needs, so building it here
        # adds no argument to every caller.
        summary = SummaryChannel.from_settings(
            settings,
            records=queue.records,
            client=queue.client,
            registry=registry,
            git=git,
            test_models=test_models,
        )
        return cls(
            queue=queue,
            engine=engine,
            poll_seconds=settings.worker.poll_seconds,
            sweep_seconds=float(settings.jira.summary_sweep_seconds),
            backoff_seconds=tuple(settings.worker.jira_backoff_seconds),
            heartbeat_seconds=heartbeat_interval(settings),
            pulse_seconds=pulse_interval(settings),
            dry_run=dry_run,
            summary=summary,
            spend=SpendLedger(queue.records, settings.project.id),
            groom=GroomChannel.from_settings(
                settings, records=queue.records, queue=queue, targets=targets
            ),
            # The errands take the queue's own Jira client rather than a second one. The
            # client holds the session, and an ops comment and a filed planning child belong
            # on the same session as every other write this worker makes.
            errands=ErrandContext(
                settings=settings,
                registry=registry,
                root=root,
                git=git,
                blobs=blobs,
                client=queue.client,
                feedback=feedback,
                test_models=test_models,
                dry_run=dry_run,
            ),
        )

    # --- one issue -----------------------------------------------------------------------

    async def run_item(self, item: WorkItem) -> CycleResult | ErrandResult | None:
        """Run one claimed issue, and report the outcome to the queue.

        This is the one place the work kind matters. An unlabelled issue is a
        :attr:`~sodbreak.models.work.WorkKind.CYCLE` and runs the four stages, as every
        issue did before the kinds existed. An ``sb:ops``, ``sb:ticket`` or ``sb:report``
        issue runs one errand instead. See :mod:`sodbreak.loop.errands`.

        Everything around the branch is shared on purpose. The lease, the heartbeat, the
        worker state, the status transitions and the ``except`` that fails the item cover
        every kind, because none of those depends on what the run did. A second loop for
        errands would be the one that forgot to renew a lease.

        :param item: The leased work item.
        :returns: What the run produced, or None when it could not start.
        """
        runner = self._errand_for(item)
        if runner is None and item.kind is not WorkKind.CYCLE:
            LOGGER.error(
                "%s is %s work and this worker runs no errand, so the item is failed rather "
                "than run as a cycle",
                item.key,
                item.kind,
            )
            self.queue.set_status(item.key, WorkItemStatus.FAILED, release=True)
            return None
        self.queue.set_status(item.key, WorkItemStatus.RUNNING)
        beat = self._start_heartbeat(item.key)
        # The engine names the cycle itself, so this worker reports the issue alone until
        # the run returns. An operator reading the header wants to know work happens, and
        # the issue key is what the queue page already shows.
        self._state_is(WorkerState.RUNNING, issue_key=item.key)
        try:
            if runner is not None:
                errand = await runner.run(item)
            else:
                await self._note_rejections(item)
                result = await self.engine.run(work_item=item, dry_run=self.dry_run)
        except Exception:
            LOGGER.exception("the run for %s raised, so the item is failed", item.key)
            self.queue.set_status(item.key, WorkItemStatus.FAILED, release=True)
            return None
        finally:
            await stop_task(beat)
            self._state_is(WorkerState.IDLE)
        if runner is not None:
            self._report_errand(item, errand)
            self._spend(errand.usage, kind="errand")
            return errand
        self._report(item, result)
        self._spend(result.cycle.usage(), kind="cycle")
        if result.failed:
            await self._note(item.key, failed_note(result.cycle, headline=item.summary))
        await self._summarize(item, result)
        return result

    # --- the weekly summary rows -----------------------------------------------------------

    def _spend(self, usage: object, *, kind: str) -> None:
        """Add one finished run to the project's day, and never raise doing it.

        A dry run spends nothing real, so it records nothing. A ledger that cannot write
        logs and moves on, because a bill a few cents short is a smaller fault than a run
        that fails after it delivered.

        :param usage: What the run spent, a :class:`~sodbreak.models.usage.Usage`.
        :param kind: The run kind, one of :data:`~sodbreak.models.spend.SPEND_KINDS`.
        """
        if self.spend is None or self.dry_run:
            return
        try:
            self.spend.add(usage, kind=kind)
        except Exception:
            LOGGER.exception("the spend ledger raised for a %s run", kind)

    def _spend_all(self, usages: list[object], *, kind: str) -> None:
        """Add several usages as one run of one kind.

        A requested score runs one council per target, and the ledger counts the request as
        one score rather than one per target, so the day's run count reads as what a person
        asked for.

        :param usages: What each part spent.
        :param kind: The run kind.
        """
        from sodbreak.models.usage import Usage

        total = Usage()
        for one in usages:
            if isinstance(one, Usage):
                total = total + one
        self._spend(total, kind=kind)

    async def _note(self, issue_key: str | None, note: CycleNote) -> None:
        """Add one row to the issue's weekly Jira comment, and never raise doing it.

        A failed cycle, a rejection, an ask, and a rebase each add a row beside the
        delivered cycles, so the person who filed the ticket reads the whole week. The
        comment reports work that already happened, so a failure here logs and returns,
        for the reason :meth:`_summarize` gives.

        :param issue_key: The Jira issue key, or ``None`` for a cycle no issue supplied,
            which has no comment to add to.
        :param note: The row.
        """
        if self.summary is None or self.dry_run or not issue_key:
            return
        try:
            await self.summary.note(issue_key, note)
        except Exception:
            LOGGER.exception(
                "the weekly summary row for %s failed, so the comment is stale", issue_key
            )

    async def _note_rejections(self, item: WorkItem) -> None:
        """Add a row for every rejection the issue carries, once each.

        This runs when a cycle starts rather than when a person presses the button, because
        the web process holds no Jira client. The week already holding the row skips it, so
        only the newest rejection lands here on each cycle.

        :param item: The claimed work item.
        """
        if self.summary is None or self.dry_run or self.engine.records is None:
            return
        if not item.discard_commits:
            return
        try:
            rejections = rejections_for(self.engine.records, item.key)
        except StorageError:
            LOGGER.exception("the rejections of %s could not be read for the summary", item.key)
            return
        for rejection in rejections:
            await self._note(
                item.key,
                rejected_note(
                    rejection.cycle_id, by=rejection.by, at=rejection.at, note=rejection.note
                ),
            )

    def _errand_for(self, item: WorkItem) -> OpsRun | PlanningRun | None:
        """Pick the errand runner one claimed issue asks for.

        :param item: The leased work item.
        :returns: The runner, or None for a cycle and for a worker that runs no errand.
        """
        if self.errands is None:
            return None
        return errand_for(item.kind, self.errands)

    async def _summarize(self, item: WorkItem, result: CycleResult) -> None:
        """Add one delivered cycle to its weekly Jira comment.

        This runs after :meth:`_report`, so it reads the work item back from the queue. The
        report appends the cycle id, and the item in hand is stale by one cycle, so the
        running count the comment states would be short by one.

        Nothing in here may raise. The work already shipped, and a missing comment is a
        cosmetic loss, so a failure logs and the cycle result still reaches the caller.

        :param item: The work item the cycle ran for.
        :param result: What the cycle produced.
        """
        if self.summary is None or self.dry_run:
            return
        if result.cycle.status is not CycleStatus.DONE:
            return
        try:
            fresh = self.queue.stored(item.key)
            work_item = fresh[0] if fresh is not None else item
            plan = result.state.plan
            headline = "" if plan is None else commit_subject(plan, work_item)
            await self.summary.record(result.cycle, work_item, plan, headline=headline)
        except Exception:
            LOGGER.exception("the weekly summary for %s failed, so the comment is stale", item.key)

    def _groom(self) -> None:
        """Draft an issue for every failing target, and file the requested ones.

        This runs on a poll that claimed nothing, so a groom never delays real work. An
        empty queue is also the moment the answer matters, because a filed issue is what
        fills the queue again.

        Nothing in here may raise. A groom failure must never stop the worker, so a fault
        logs and the loop sleeps as it would have anyway. The report carries the reason, and
        a person reads it on the targets page.
        """
        if self.groom is None:
            return
        try:
            report = self.groom.run_once(dry_run=self.dry_run)
        except Exception:
            LOGGER.exception("the groom pass failed, so no framework issue changed")
            return
        if report.failing:
            LOGGER.info("groom: %s", report.summarize())
        for note in report.notes:
            LOGGER.info("groom: %s", note)

    async def _sweep(self) -> None:
        """Read origin for commits people pushed and close yesterday's paragraphs.

        This runs beside the groom, on a poll that claimed nothing, and at most once per
        ``jira.summary_sweep_seconds``, because the groom runs on every idle poll and the
        sweep opens a network connection. In cronjob mode a groom Job runs this once.

        Nothing in here may raise. The comment reports work that already happened, so a
        fault logs and the loop goes on.
        """
        if self.summary is None or self.dry_run:
            return
        now = time.monotonic()
        if self._last_sweep is not None and now - self._last_sweep < self.sweep_seconds:
            return
        self._last_sweep = now
        try:
            items = self._items_to_sweep()
            report = await self.summary.sweep(items)
        except Exception:
            LOGGER.exception("the weekly summary sweep failed, so no comment changed")
            return
        if report.gathered or report.closed or report.errors:
            LOGGER.info(report.summarize())

    def _items_to_sweep(self) -> list[WorkItem]:
        """List the issues whose branches the sweep reads.

        Every item that is not finished, and every finished one still inside the window a
        closing paragraph can need, which is the current and the previous ISO week.

        :param: None.
        :returns: The items, each once.
        """
        found: dict[str, WorkItem] = {}
        floor = dt.datetime.now(tz=dt.UTC) - dt.timedelta(days=14)
        for status in WorkItemStatus:
            for item in self.queue.by_status(status):
                if status in (WorkItemStatus.DONE, WorkItemStatus.FAILED):
                    stamp = item.updated_at
                    if stamp is not None and stamp.tzinfo is None:
                        stamp = stamp.replace(tzinfo=dt.UTC)
                    if stamp is not None and stamp < floor:
                        continue
                found.setdefault(item.key, item)
        return list(found.values())

    def _report(self, item: WorkItem, result: CycleResult) -> None:
        """Write the cycle outcome back onto the work item.

        :param item: The work item the cycle ran for.
        :param result: What the cycle produced.
        """
        if result.blocked:
            status, release = WorkItemStatus.BLOCKED, False
        elif result.failed:
            status, release = WorkItemStatus.FAILED, True
        else:
            status, release = WorkItemStatus.DONE, True
        self.queue.set_status(item.key, status, release=release, cycle_id=result.cycle.id)
        LOGGER.info(
            "%s is %s after cycle %s: %s",
            item.key,
            status,
            result.cycle.id,
            result.stage_summary(),
        )

    def _report_errand(self, item: WorkItem, result: ErrandResult) -> None:
        """Write one errand outcome back onto the work item.

        The three statuses mean what they mean for a cycle. A blocked errand keeps its lease
        because a person has to answer before anything else happens, and no ``cycle_id``
        reaches the item because an errand ran no cycle.

        What the errand left behind is written first and the status second. A page that read
        a ``DONE`` item with no report key would show a finished planning issue carrying
        nothing, so the pointer lands before the status that sends a person looking for it.

        :param item: The work item the errand ran for.
        :param result: What the errand produced.
        """
        if result.report_key or result.filed:
            self.queue.record_errand(item.key, report_key=result.report_key, filed=result.filed)
        if result.blocked:
            status, release = WorkItemStatus.BLOCKED, False
        elif result.failed:
            status, release = WorkItemStatus.FAILED, True
        else:
            status, release = WorkItemStatus.DONE, True
        self.queue.set_status(item.key, status, release=release)
        LOGGER.info("%s is %s after an errand: %s", item.key, status, result.summarize())
        for note in result.notes:
            LOGGER.warning("the errand for %s delivered with a note: %s", item.key, note)

    # --- one requested turn --------------------------------------------------------------

    @property
    def turns(self) -> ContinuationQueue | None:
        """Return the queue of Act turns people asked for.

        :returns: One queue over the engine's record store, bound to this project, or None
            when the engine holds no store. A worker with no store runs nothing a person
            asked for, because nothing durable holds the ask.
        """
        if self.engine.records is None:
            return None
        return ContinuationQueue(records=self.engine.records, project_id=self.project_id)

    async def run_turn(self, ask: Continuation) -> CycleResult | None:
        """Run one Act turn a person asked for.

        The turn runs Act alone and leaves the worktree in place. It spends no retry from
        ``max_act_runs``, and it reads ``budget.turn_tokens`` rather than
        ``max_cycle_tokens``. Both of those ceilings bound an autonomous loop rather than a
        person. See :meth:`~sodbreak.loop.budget.CycleBudget.for_turn`.

        A turn that raises records the reason on the ask rather than on the work item. The
        cycle is history by now, and the person who asked reads the page rather than the
        queue.

        :param ask: The claimed turn.
        :returns: What the turn produced, or None when it could not run.
        """
        queue = self.turns
        if queue is None:  # pragma: no cover - claim() cannot return a turn without a store
            return None
        cycle = self.engine.load_cycle(ask.cycle_id)
        if cycle is None:
            self._finish_turn(queue, ask, error=f"no cycle {ask.cycle_id!r} is in the store")
            return None
        if ask.kind.runs_an_errand:
            await self._run_errand_ask(queue, ask, cycle)
            return None
        if ask.kind is AskKind.REBASE:
            await self._run_rebase_ask(queue, ask, cycle)
            return None
        if ask.kind is AskKind.SUMMARY:
            await self._run_summary_ask(queue, ask, cycle)
            return None
        # Read the turn number before the run. The engine numbers the turn the same way, and
        # a run that fails before it writes a transcript records no label to count.
        number = next_turn(cycle)
        instruction = ask.message
        if ask.kind is AskKind.PR:
            # The person's words, wrapped in the framing that says "finish and deliver". The
            # framing lives in the prompt library, so a person can reword it without a release.
            instruction = render("pr.ask", message=ask.message)
        self._state_is(WorkerState.RUNNING, issue_key=cycle.work_item_key, cycle_id=ask.cycle_id)
        started = dt.datetime.now(tz=dt.UTC)
        try:
            result = await self.engine.continue_act(
                cycle,
                instruction=instruction,
                work_item=self._stored_item(cycle.work_item_key),
            )
        except Exception as exc:
            LOGGER.exception("turn on cycle %s raised", ask.cycle_id)
            self._finish_turn(queue, ask, error=f"{type(exc).__name__}: {exc}")
            return None
        finally:
            self._state_is(WorkerState.IDLE)
        outcome = result.outcomes[-1]
        error = outcome.error if outcome.status is StageStatus.FAILED else None
        if error is None and ask.kind is AskKind.PR and not result.cycle.pull_request_url:
            # A pull request ask succeeds when a pull request exists. A turn that edited and
            # stopped delivered nothing a reviewer can merge, so it reads as failed.
            error = "the turn ended with no pull request, so nothing was delivered"
        self._finish_turn(queue, ask, turn=number, error=error)
        self._spend(outcome.usage, kind="turn")
        await self._note(
            cycle.work_item_key,
            ask_note(
                cycle.id,
                kind=str(ask.kind),
                by=ask.asked_by,
                started=started,
                finished=dt.datetime.now(tz=dt.UTC),
                headline=_headline(ask.message),
                reason=error or "",
                usd=outcome.usage.usd,
            ),
        )
        LOGGER.info(
            "cycle %s ran a %s ask for %s: %s",
            ask.cycle_id,
            ask.kind,
            ask.asked_by,
            result.stage_summary(),
        )
        return result

    def rebase_run(self) -> RebaseRun:
        """Build the run one rebase ask executes.

        A method rather than a field, so a test replaces it with one that holds a scripted
        resolver. The real one asks the rebaser model, and only when git stops on a
        conflict.

        :returns: The run, over this worker's engine.
        """
        from sodbreak.act.rebase import ConflictResolver

        engine = self.engine
        return RebaseRun(
            engine=engine,
            resolver=ConflictResolver(settings=engine.settings, registry=engine.registry),
            dry_run=self.dry_run,
        )

    async def _run_rebase_ask(
        self, queue: ContinuationQueue, ask: Continuation, cycle: Cycle
    ) -> None:
        """Rebase the cycle's branch onto the default branch, and record what happened.

        The run adopts the cycle's worktree, so it holds the issue's lease the way a turn
        does: by running while nothing else works in that worktree, which
        :meth:`_cycle_is_free` already guards at the claim.

        :param queue: The ask queue.
        :param ask: The claimed ask.
        :param cycle: The cycle it was asked of.
        """
        item = self._stored_item(cycle.work_item_key)
        self._state_is(WorkerState.RUNNING, issue_key=cycle.work_item_key, cycle_id=ask.cycle_id)
        try:
            result = await self.rebase_run().run(cycle, item)
        except Exception as exc:
            LOGGER.exception("the rebase ask on cycle %s raised", ask.cycle_id)
            self._finish_turn(queue, ask, error=f"{type(exc).__name__}: {exc}")
            return
        finally:
            self._state_is(WorkerState.IDLE)
        self._finish_turn(queue, ask, error=result.error, result_text=result.summarize())
        self._spend(result.usage, kind="rebase")
        # The commits a person pushed that the rebase carried along are not rows of the
        # rebase. The channel gathers them off origin on this publish, at their own time.
        await self._note(
            cycle.work_item_key,
            rebase_note(
                cycle.id,
                at=dt.datetime.now(tz=dt.UTC),
                headline=result.summarize(),
                reason=result.error or "",
                usd=result.usage.usd,
            ),
        )
        LOGGER.info(
            "cycle %s ran a rebase ask for %s: %s", ask.cycle_id, ask.asked_by, result.summarize()
        )

    async def _run_summary_ask(
        self, queue: ContinuationQueue, ask: Continuation, cycle: Cycle
    ) -> None:
        """Post the weekly comment for the cycle's issue again, from the stored week.

        The message names the ISO week, such as ``2026-W52``. An empty or unshaped message
        means the current week in the summary's zone. The commits on every branch of the
        issue are gathered first and today's paragraph is brought up to date, and no ask row
        is written into the week it is reposting.

        :param queue: The ask queue.
        :param ask: The claimed ask.
        :param cycle: The cycle it was asked of.
        """
        issue_key = cycle.work_item_key
        if not issue_key:
            self._finish_turn(queue, ask, error="the cycle has no issue, so there is no week")
            return
        if self.summary is None or self.dry_run:
            self._finish_turn(queue, ask, error="this worker writes no weekly summary")
            return
        week = ask.message.strip()
        if not WEEK_SHAPE.match(week):
            week = week_of(dt.datetime.now(tz=dt.UTC), self.summary.timezone)
        try:
            posted = await self.summary.republish(issue_key, week)
        except Exception as exc:
            LOGGER.exception("the summary ask on cycle %s raised", ask.cycle_id)
            self._finish_turn(queue, ask, error=f"{type(exc).__name__}: {exc}")
            return
        if posted is None:
            self._finish_turn(
                queue, ask, error=f"the store holds no rows for {issue_key} in {week}"
            )
            return
        rows = len(posted.notes)
        where = f"comment {posted.comment_id}" if posted.comment_id else "no comment, no Jira"
        self._finish_turn(
            queue,
            ask,
            result_text=f"posted week {week} with {rows} row{'s' if rows != 1 else ''} as {where}",
        )
        LOGGER.info("cycle %s reposted the %s summary for %s", ask.cycle_id, week, issue_key)

    async def _run_errand_ask(
        self, queue: ContinuationQueue, ask: Continuation, cycle: Cycle
    ) -> None:
        """Run the errand one ask names, over the cycle's issue, and record what it delivered.

        A report, a tickets, and an ops ask reuse the three errand runners a Jira label
        starts, with the person's message threaded into the prompt. The issue is the stored
        one, so no Jira call happens before the run. The runner posts its own Jira comment,
        as it does for a labelled issue, and the ask record carries the report key, the filed
        issues, or the one sentence the run concluded with, so the cycle page can show it.

        :param queue: The ask queue.
        :param ask: The claimed ask.
        :param cycle: The cycle it was asked of.
        """
        if self.errands is None:
            self._finish_turn(queue, ask, error="this worker runs no errand")
            return
        item = self._stored_item(cycle.work_item_key)
        if item is None:
            self._finish_turn(
                queue, ask, error="the cycle has no stored issue to run an errand against"
            )
            return
        runner: OpsRun | PlanningRun
        if ask.kind is AskKind.OPS:
            runner = OpsRun(self.errands)
        else:
            kind = WorkKind.TICKET if ask.kind is AskKind.TICKETS else WorkKind.REPORT
            runner = PlanningRun(self.errands, kind=kind)
        self._state_is(WorkerState.RUNNING, issue_key=item.key, cycle_id=ask.cycle_id)
        started = dt.datetime.now(tz=dt.UTC)
        try:
            result = await runner.run(item, instruction=ask.message)
        except Exception as exc:
            LOGGER.exception("the %s ask on cycle %s raised", ask.kind, ask.cycle_id)
            self._finish_turn(queue, ask, error=f"{type(exc).__name__}: {exc}")
            return
        finally:
            self._state_is(WorkerState.IDLE)
        error = result.error if result.failed else None
        self._finish_turn(
            queue,
            ask,
            error=error,
            result_key=result.report_key,
            filed=list(result.filed),
            result_text=result.summary,
        )
        self._spend(result.usage, kind="errand")
        await self._note(
            item.key,
            ask_note(
                cycle.id,
                kind=str(ask.kind),
                by=ask.asked_by,
                started=started,
                finished=dt.datetime.now(tz=dt.UTC),
                headline=result.summary or _headline(ask.message),
                reason=error or "",
                usd=result.usage.usd,
            ),
        )
        LOGGER.info(
            "cycle %s ran a %s ask for %s: %s",
            ask.cycle_id,
            ask.kind,
            ask.asked_by,
            result.summarize(),
        )

    def _claim_turn(self) -> Continuation | None:
        """Take one waiting turn, skipping a cycle another worker still runs.

        A turn and a cycle work in one worktree, so two agents in one worktree would write
        over each other. A busy issue therefore leaves its turn queued, and the next poll
        tries again once the lease clears.

        :returns: The claimed turn, or None when nothing is ready.
        """
        queue = self.turns
        if queue is None:
            return None
        return queue.claim(accept=self._cycle_is_free, by=self.queue.owner)

    def _cycle_is_free(self, ask: Continuation) -> bool:
        """Report whether nothing else is working in this cycle's worktree.

        :param ask: The waiting turn.
        :returns: True when the turn may run now.
        """
        cycle = self.engine.load_cycle(ask.cycle_id)
        if cycle is None:
            return True
        item = self._stored_item(cycle.work_item_key)
        if item is None:
            return True
        return item.status not in (WorkItemStatus.LEASED, WorkItemStatus.RUNNING)

    def _stored_item(self, issue_key: str | None) -> WorkItem | None:
        """Read one work item from the store, with no Jira call.

        A turn needs the issue key to adopt the same worktree the cycle used. The queue
        holds the item already, so a turn costs no request to Jira.

        :param issue_key: The Jira issue key, or None for a scheduled cycle.
        :returns: The item, or None when there is none.
        """
        if issue_key is None:
            return None
        found = self.queue.stored(issue_key)
        return None if found is None else found[0]

    def _finish_turn(
        self,
        queue: ContinuationQueue,
        ask: Continuation,
        *,
        turn: int = 0,
        error: str | None = None,
        result_key: str = "",
        filed: list[str] | None = None,
        result_text: str = "",
    ) -> None:
        """Record how one ask ended, and never raise doing it.

        A lost conditional write means a person deleted or retried the ask while it ran.
        That is not worth ending the worker for, so this logs it and returns.

        :param queue: The continuation queue.
        :param ask: The claimed ask.
        :param turn: Which turn number the Act stage ran.
        :param error: Why the run failed, when it did.
        :param result_key: The blob key of the report a report ask wrote.
        :param filed: The Jira issues a tickets ask filed.
        :param result_text: What an errand ask concluded.
        """
        try:
            queue.finish(
                ask,
                turn=turn,
                error=error,
                result_key=result_key,
                filed=filed,
                result_text=result_text,
            )
        except ContinuationError as exc:
            LOGGER.warning("the turn on cycle %s could not record its end: %s", ask.cycle_id, exc)

    # --- one requested score -------------------------------------------------------------

    @property
    def scores(self) -> ScoreRequestQueue | None:
        """Return the queue of scores people asked for.

        :returns: One queue over the engine's record store, or None when the engine holds
            no store. Both sides of a requested score need a durable record, so a worker
            with no store runs none.
        """
        if self.engine.records is None:
            return None
        return ScoreRequestQueue(records=self.engine.records, project_id=self.project_id)

    async def run_score(self, ask: ScoreRequest) -> int:
        """Run one score a person asked for.

        A request names one target, or :data:`~sodbreak.storage.keys.EVERY_TARGET` for every
        active one. The sweep reads the project maturity now rather than when the person
        asked, so a goal raised in between widens the sweep rather than stranding it.

        The councils read the tree the worker holds, which is ``CycleEngine.root``. A
        requested score makes no worktree and no branch, because it judges what is there
        rather than changing it.

        Nothing in here may raise. A score that fails must not stop the worker, so the reason
        lands on the request and the targets page reads it there. A council that refuses, a
        target file that no longer parses, and a store that rejects the write are each a
        failure of one request rather than of the worker.

        :param ask: The claimed request.
        :returns: How many targets the run scored. Zero means the run recorded a reason.
        """
        queue = self.scores
        if queue is None:  # pragma: no cover - claim() returns nothing without a store
            return 0
        self._state_is(WorkerState.RUNNING)
        try:
            targets, empty = self._score_targets(ask)
            if not targets:
                self._finish_score(queue, ask, error=empty)
                return 0
            assessor = self._assessor()
            # ScoringStage.exemptions() reads the stored verdicts and needs no stage context,
            # so the instance here holds that one method rather than a stage about to run.
            # Copying the body instead would let an approved exemption lapse on a requested
            # score alone, and the status would then flip to fail for no new reason.
            exemptions = ScoringStage().exemptions(assessor, targets)
            results = await assessor.assess_many(targets, self.engine.root, exemptions=exemptions)
        except Exception as exc:
            LOGGER.exception("the requested score of %s raised", ask.target_id)
            self._finish_score(queue, ask, error=f"{type(exc).__name__}: {exc}")
            return 0
        finally:
            self._state_is(WorkerState.IDLE)
        self._finish_score(queue, ask, scored=len(results))
        self._spend_all([one.usage for one in results], kind="score")
        levels = ", ".join(f"{one.verdict.target_id}={one.verdict.level}" for one in results)
        LOGGER.info(
            "the score %s asked for ran %d councils: %s",
            ask.asked_by,
            len(results),
            levels,
        )
        return len(results)

    def _score_targets(self, ask: ScoreRequest) -> tuple[list[Target], str]:
        """Work out which targets one request covers.

        An empty list is a normal answer rather than a fault. A person can ask for a sweep at
        a maturity that activates nothing, and a target can leave the library between the ask
        and the claim. So this returns the reason alongside the list, because the request
        records it and the page shows it.

        :param ask: The claimed request.
        :returns: The targets to score, and what to record when there are none.
        """
        registry = self.engine.targets
        if ask.target_id == EVERY_TARGET:
            maturity = self.engine.project_state().maturity
            return (
                registry.active(maturity),
                f"maturity {maturity} activates no target, so nothing was scored",
            )
        found = [registry.get(ask.target_id)] if ask.target_id in registry else []
        return found, f"no target {ask.target_id!r} is loaded, so nothing was scored"

    def _assessor(self) -> Assessor:
        """Build the assessor one requested score runs.

        The cycle id stays empty, so every record lands in the standalone partition
        ``sodbreak council run`` already writes to. A requested score belongs to no cycle,
        and inventing one would put a row on the cycles page for work that ran no stage.

        The verdict cache stays as the engine has it. A hit means the evidence digest, the
        personas, the models and the shape are all unchanged, so the council would reach the
        same level for the same reasons. A person who changed the code misses the cache
        without having to ask.

        :returns: The assessor, bound to no cycle.
        """
        engine = self.engine
        settings = engine.settings
        return Assessor(
            shape=settings.council_shape("default"),
            registry=engine.registry,
            records=engine.records,
            blobs=engine.blobs,
            project_id=self.project_id,
            shape_name="default",
            pass_level=settings.project.pass_level,
            use_cache=engine.use_cache,
            usage_limits=council_limits(settings, test_models=engine.test_models),
            concurrency=engine.concurrency,
        )

    def _claim_score(self) -> ScoreRequest | None:
        """Take the oldest waiting score, and never raise doing it.

        :returns: The claimed request, or None when nothing waits, another worker won the
            claim, or the store refused the read.
        """
        queue = self.scores
        if queue is None:
            return None
        try:
            return queue.claim(by=self.queue.owner)
        except StorageError:
            LOGGER.exception("the score queue could not be read, so no requested score ran")
            return None

    def _finish_score(
        self,
        queue: ScoreRequestQueue,
        ask: ScoreRequest,
        *,
        scored: int = 0,
        error: str | None = None,
    ) -> None:
        """Record how one score ended, and never raise doing it.

        A lost conditional write means a person asked again while the councils ran. A store
        fault means the record is stale. Neither is worth ending the worker for, because the
        councils have already run and the verdicts are already written.

        :param queue: The score queue.
        :param ask: The claimed request.
        :param scored: How many targets the run scored.
        :param error: Why the run scored nothing, when it did.
        """
        try:
            queue.finish(ask, scored=scored, error=error)
        except (ScoreRequestError, StorageError) as exc:
            LOGGER.warning("the score of %s could not record its end: %s", ask.target_id, exc)

    def _start_heartbeat(self, issue_key: str) -> asyncio.Task[None] | None:
        """Start the lease renewal task for one issue.

        :param issue_key: The Jira issue key.
        :returns: The task, or None when renewal is off.
        """
        if self.heartbeat_seconds <= 0.0:
            return None
        return asyncio.create_task(self._heartbeat(issue_key))

    async def _heartbeat(self, issue_key: str) -> None:
        """Renew the lease until the task is cancelled.

        A renewal that returns ``None`` means this worker no longer holds the lease. The
        loop stops there rather than reacquiring. Reacquiring would open a window for a
        second worker between the release and the claim.

        :param issue_key: The Jira issue key.
        """
        while True:
            await asyncio.sleep(self.heartbeat_seconds)
            if self.queue.renew(issue_key) is None:
                LOGGER.warning("the lease on %s is gone, so renewal stops", issue_key)
                return

    # --- this worker's own heartbeat -----------------------------------------------------

    def _state_is(
        self,
        state: WorkerState,
        *,
        issue_key: str | None = None,
        cycle_id: str | None = None,
        note: str | None = None,
    ) -> None:
        """Record what this worker does now, for the next heartbeat to carry.

        Every argument defaults to ``None``, so a call that names only a state clears the
        other three. That is what a caller wants. A worker that starts a cycle is no longer
        refusing anything, and a note left behind would outlive the thing it described.

        :param state: What the worker does now.
        :param issue_key: The issue running now, or None.
        :param cycle_id: The cycle running now, or None.
        :param note: What the last poll refused, or None.
        """
        self.state = state
        self.issue_key = issue_key
        self.cycle_id = cycle_id
        self.note = note

    def _start_pulse(self, report: WorkerReport) -> asyncio.Task[None] | None:
        """Start the task that writes this worker's heartbeat.

        :param report: The running report, which supplies the counters.
        :returns: The task, or None when the heartbeat is off.
        """
        if self.pulse_seconds <= 0.0:
            return None
        return asyncio.create_task(self._pulse(report))

    async def _pulse(self, report: WorkerReport) -> None:
        """Write this worker's heartbeat until the task is cancelled.

        This runs on its own timer rather than inside the poll loop. The loop does not poll
        while a cycle runs, and an Act run takes minutes. A heartbeat tied to the poll would
        go stale during the one period real work happens, so the page would report a fault
        on a healthy worker.

        :param report: The running report, which supplies the counters.
        """
        while True:
            await asyncio.sleep(self.pulse_seconds)
            self._write_pulse(report)

    def _write_pulse(
        self,
        report: WorkerReport,
        *,
        state: WorkerState | None = None,
        note: str | None = None,
    ) -> None:
        """Write one heartbeat record.

        A store that refuses the write logs a warning and nothing else. A worker that died
        because it could not describe itself would be a worse outcome than a page that
        cannot say whether it runs.

        :param report: The running report, which supplies the counters.
        :param state: The state to write. ``None`` writes :attr:`state`.
        :param note: Why the worker stopped, or what the last poll refused. ``None`` writes
            :attr:`note`, so a note the loop set survives every later beat on the timer.
            :meth:`_pulse` passes nothing and must not erase what the loop recorded.
        """
        if self.pulse_seconds <= 0.0:
            return
        busy = self.cycle_id is not None or self.issue_key is not None
        beat = WorkerHeartbeat(
            worker_id=self.queue.owner,
            state=self.state if state is None else state,
            interval_seconds=self.pulse_seconds,
            polls=report.polls,
            cycles=len(report.cycles),
            cycle_id=self.cycle_id,
            issue_key=self.issue_key,
            project_id=self.project_id if busy else None,
            projects=[self.project_id],
            note=self.note if note is None else note,
            updated_at=dt.datetime.now(tz=dt.UTC),
        )
        pk, sk = worker_key(beat.worker_id)
        # A plain put, not a conditional one. One worker owns one record, so no second
        # writer can race it. The record carries no status, which keeps it out of the
        # sparse index the queue pages read.
        record = Record(pk=pk, sk=sk, kind=RecordKind.WORKER, data=beat.model_dump(mode="json"))
        try:
            self.queue.records.put(record)
        except StorageError as exc:
            LOGGER.warning("this worker could not write its heartbeat: %s", exc)

    def _queue_is_paused(self) -> bool:
        """Report whether a person has held the queue.

        The switch lives on the project record, so this is one read against the store both
        processes already share. The web process writes it and this reads it, which needs no
        route from a worker to the web process and keeps working when the web process is
        down.

        A read that fails answers ``False`` rather than raising. Every queue this loop polls
        lives in the same store, so a store this worker cannot read is a worker that can do
        no work anyway. Holding on a failed read would report a pause nobody asked for, and
        raising would end the run over a fault the next poll may not see.

        :returns: True when the queue is paused.
        """
        try:
            return self.engine.project_state().queue_paused
        except StorageError as exc:
            LOGGER.warning("this worker could not read the queue switch: %s", exc)
            return False

    # --- a Jira that does not answer -----------------------------------------------------

    def _poll_backoff(self, exc: JiraUnavailableError) -> float | None:
        """Decide how long to wait after a queue poll Jira did not answer.

        This counts the failure, records the state and the reason for the next heartbeat,
        and returns the wait. A worker that has used the whole schedule gets ``None``, and
        the loop then lets the exception go.

        The state becomes :attr:`~sodbreak.models.worker.WorkerState.WAITING` rather than
        ``IDLE``. The two look the same from outside, because neither is running a cycle,
        and they mean opposite things. ``IDLE`` says the queue is empty, which is a claim
        this worker cannot make about a queue it could not read.

        :param exc: What the poll raised.
        :returns: The seconds to wait, or ``None`` to give up.
        """
        self.poll_failures += 1
        total = len(self.backoff_seconds)
        if self.poll_failures > total:
            LOGGER.error(
                "Jira did not answer the queue poll %d times in a row, so this worker stops: %s",
                self.poll_failures,
                exc,
            )
            return None
        delay = self.backoff_seconds[self.poll_failures - 1]
        LOGGER.warning(
            "Jira did not answer the queue poll, try %d of %d. Waiting %.0f seconds: %s",
            self.poll_failures,
            total,
            delay,
            exc,
        )
        self._state_is(
            WorkerState.WAITING,
            note=(
                f"Jira did not answer the queue poll. This worker waits {delay:.0f} seconds "
                f"and asks again, on try {self.poll_failures} of {total}. {exc}"
            ),
        )
        return delay

    def _poll_answered(self) -> None:
        """Clear the backoff after a queue poll Jira did answer.

        A worker runs for weeks, so the count has to measure one outage rather than add up
        every blip since it started.
        """
        if not self.poll_failures:
            return
        LOGGER.info(
            "Jira answered the queue poll again, after %d that it did not",
            self.poll_failures,
        )
        self.poll_failures = 0
        self._state_is(WorkerState.IDLE)

    # --- the loop ------------------------------------------------------------------------

    async def poll_once(self, report: WorkerReport, *, jql: str | None = None) -> PollOutcome:
        """Poll this project once, run whatever one poll claims, and say what happened.

        The poll reads two queues, and a poll that claims nothing reads a third. It takes
        one requested Act turn first, and it asks Jira for an issue only when no turn waits.
        A person waiting on a page is worth more than the next issue, and a turn runs one
        stage rather than four. A poll that finds no issue then runs one requested score and
        grooms the framework, in that order.

        A paused queue stops every one of those pickups before the first claim. A cycle that
        was already running when the pause arrived finishes, because a poll starts only
        after the last one returned. :meth:`~sodbreak.web.writer.StoreWriter.pause_queue` is
        what a person presses.

        A queue poll Jira did not answer returns :attr:`PollKind.WAITING` with the delay to
        wait, up to :attr:`backoff_seconds` times. Such a poll claims nothing, and it is not
        an idle poll either, because an empty queue and an unreadable one are different
        answers. See :meth:`_poll_backoff`.

        This method counts nothing on the report but the work it ran. The caller counts the
        poll, because the fleet polls several projects in one of its own polls.

        :param report: The running report. A turn, a cycle, or an errand lands on it.
        :param jql: The query to poll. ``None`` composes one from ``jira.epic``.
        :raises JiraUnavailableError: Jira did not answer the queue poll once more than
            :attr:`backoff_seconds` allows for.
        :returns: What the poll did.
        """
        if self._queue_is_paused():
            self._state_is(WorkerState.PAUSED)
            return PollOutcome(PollKind.PAUSED)
        if self.state is WorkerState.PAUSED:
            # The pause lifted. Say so now rather than when a cycle starts, because an empty
            # queue would otherwise leave the page reading `paused`.
            self._state_is(WorkerState.IDLE)
        ask = self._claim_turn()
        if ask is not None:
            turn = await self.run_turn(ask)
            if turn is not None:
                report.turns.append(turn)
            return PollOutcome(PollKind.TURN)
        try:
            item = self.queue.next_item(jql)
        except JiraUnavailableError as exc:
            delay = self._poll_backoff(exc)
            if delay is None:
                raise
            return PollOutcome(PollKind.WAITING, delay)
        self._poll_answered()
        if item is None:
            # The score first, then the groom. The groom reads the verdicts the score just
            # wrote, so a target that dropped below the pass level gets its issue drafted in
            # this poll rather than in the next one.
            score = self._claim_score()
            if score is not None:
                await self.run_score(score)
            self._groom()
            await self._sweep()
            return PollOutcome(PollKind.IDLE)
        result = await self.run_item(item)
        if isinstance(result, ErrandResult):
            report.errands.append(result)
        elif result is not None:
            report.cycles.append(result)
        return PollOutcome(PollKind.ITEM)

    async def run_unit(
        self, report: WorkerReport, unit: WorkUnit, *, jql: str | None = None
    ) -> PollOutcome:
        """Claim and run exactly one named unit, and say what happened.

        This is what an ephemeral worker does: the dispatcher started it for one unit, and
        it takes that unit through the same lease a polling worker would, so two Jobs
        started for one unit leave one of them with nothing to do. The pause switch applies
        here as it does to a poll. An issue the store has not seen yet is fetched first, so
        a Job started for a fresh issue does not fail on a record the dispatcher wrote a
        second too late.

        :param report: The running report. A cycle, a turn, or an errand lands on it.
        :param unit: The unit to run.
        :param jql: The query the refresh uses when the issue is not stored yet.
        :returns: ``PAUSED`` or ``IDLE`` when nothing ran, the matching kind otherwise.
        """
        if self._queue_is_paused():
            self._state_is(WorkerState.PAUSED)
            return PollOutcome(PollKind.PAUSED)
        owner = self.queue.owner
        if unit.kind is UnitKind.ISSUE:
            if self.queue.stored(unit.id) is None:
                self.queue.refresh(jql)
            item = self.queue.claim(unit.id)
            if item is None:
                self._state_is(WorkerState.IDLE, note=f"{unit.id} was not claimable")
                return PollOutcome(PollKind.IDLE)
            result = await self.run_item(item)
            if isinstance(result, ErrandResult):
                report.errands.append(result)
            elif result is not None:
                report.cycles.append(result)
            return PollOutcome(PollKind.ITEM)
        if unit.kind is UnitKind.ASK:
            turns = self.turns
            ask = (
                turns.claim_one(unit.id, by=owner, accept=self._cycle_is_free)
                if turns is not None
                else None
            )
            if ask is None:
                self._state_is(WorkerState.IDLE, note=f"ask {unit.id} was not claimable")
                return PollOutcome(PollKind.IDLE)
            turn = await self.run_turn(ask)
            if turn is not None:
                report.turns.append(turn)
            return PollOutcome(PollKind.TURN)
        if unit.kind is UnitKind.SCORE:
            scores = self.scores
            score = scores.claim_one(unit.id, by=owner) if scores is not None else None
            if score is None:
                self._state_is(WorkerState.IDLE, note=f"score {unit.id} was not claimable")
                return PollOutcome(PollKind.IDLE)
            await self.run_score(score)
            return PollOutcome(PollKind.SCORE)
        self._groom()
        await self._sweep()
        return PollOutcome(PollKind.GROOM)

    async def run(
        self,
        *,
        max_cycles: int = 0,
        max_polls: int = 0,
        stop_when_idle: bool = False,
        jql: str | None = None,
        unit: WorkUnit | None = None,
        ephemeral: bool = False,
    ) -> WorkerReport:
        """Poll this one project until a stop condition holds, or run one unit and stop.

        With ``unit`` the loop does not run. The worker claims and runs that one unit
        through :meth:`run_unit`, reports ``WorkerStop.UNIT`` when it ran and
        ``WorkerStop.NOTHING_TO_DO`` when the claim found nothing, and exits. With
        ``ephemeral`` a clean exit removes this worker's heartbeat rather than leaving a
        ``STOPPED`` record, so a finished Job leaves the dashboard reading the dispatcher
        rather than a dead worker. A death still writes the record, because the note it
        carries is the only account a page gets of it.

        Each poll is one :meth:`poll_once`. Neither a turn nor a score counts toward
        ``max_cycles``, because neither is a cycle. Both count one poll, so ``max_polls``
        still bounds the whole run.

        A paused queue still polls, still counts, and still writes the heartbeat, so a held
        worker reads as live rather than as dead. What it does not do is claim.

        A queue poll Jira did not answer waits the delay the poll returned and polls again.
        Such a poll counts, and it claims nothing, and it is not an idle poll either, so
        ``stop_when_idle`` does not end the run on one.

        :param max_cycles: Stop after this many cycles. ``0`` means no limit.
        :param max_polls: Stop after this many polls. ``0`` means no limit.
        :param stop_when_idle: Stop on the first poll that claims nothing, rather than
            waiting. An operator that wants to drain the queue once sets this.
        :param jql: The query to poll. ``None`` composes one from ``jira.epic``.
        :param unit: One named unit to run instead of polling. See :meth:`run_unit`.
        :param ephemeral: Remove the heartbeat on a clean exit.
        :raises JiraUnavailableError: Jira did not answer the queue poll once more than
            :attr:`backoff_seconds` allows for.
        :returns: What the run produced. A keyboard interrupt returns the partial report
            rather than raising, so an operator who stops a worker still reads the total.
        """
        report = WorkerReport()
        note: str | None = None
        # Write once before the first poll. A worker that waits a whole interval would leave
        # the page saying nothing runs while it starts, which is the wrong answer.
        self._write_pulse(report)
        pulse = self._start_pulse(report)
        try:
            if unit is not None:
                report.polls += 1
                outcome = await self.run_unit(report, unit, jql=jql)
                report.stop = (
                    WorkerStop.PAUSED
                    if outcome.kind is PollKind.PAUSED
                    else WorkerStop.NOTHING_TO_DO
                    if outcome.kind is PollKind.IDLE
                    else WorkerStop.UNIT
                )
            else:
                await self._poll_until(
                    report,
                    max_cycles=max_cycles,
                    max_polls=max_polls,
                    stop_when_idle=stop_when_idle,
                    jql=jql,
                )
        except KeyboardInterrupt:
            report.stop = WorkerStop.INTERRUPT
        except Exception as exc:
            # Record why, then let it go. The loop has no answer for a fault it did not
            # expect, and a worker that hid one would keep the container alive while doing
            # nothing. The note is the only account a page gets of a death like this.
            note = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            await stop_task(pulse)
            self._state_is(WorkerState.STOPPED)
            if ephemeral and note is None:
                self._delete_pulse()
            else:
                self._write_pulse(report, note=note or str(report.stop))
        LOGGER.info("worker finished: %s", report.summary())
        return report

    async def _poll_until(
        self,
        report: WorkerReport,
        *,
        max_cycles: int,
        max_polls: int,
        stop_when_idle: bool,
        jql: str | None,
    ) -> None:
        """Run the polling loop until a stop condition holds.

        :param report: The running report.
        :param max_cycles: Stop after this many cycles. ``0`` means no limit.
        :param max_polls: Stop after this many polls. ``0`` means no limit.
        :param stop_when_idle: Stop on the first poll that claims nothing.
        :param jql: The query to poll.
        """
        while True:
            report.polls += 1
            outcome = await self.poll_once(report, jql=jql)
            if outcome.kind is PollKind.WAITING:
                # Write now rather than wait for the pulse timer. The whole point of the
                # note is that a person reading the page during the outage sees it.
                self._write_pulse(report)
                if 0 < max_polls <= report.polls:
                    report.stop = WorkerStop.MAX_POLLS
                    break
                await asyncio.sleep(outcome.delay)
                continue
            if outcome.idle:
                report.idle_polls += 1
                if stop_when_idle:
                    report.stop = (
                        WorkerStop.PAUSED if outcome.kind is PollKind.PAUSED else WorkerStop.IDLE
                    )
                    break
            elif outcome.kind is PollKind.ITEM and 0 < max_cycles <= report.claims:
                report.stop = WorkerStop.MAX_CYCLES
                break
            if 0 < max_polls <= report.polls:
                report.stop = WorkerStop.MAX_POLLS
                break
            if outcome.idle:
                await asyncio.sleep(self.poll_seconds)

    def _delete_pulse(self) -> None:
        """Remove this worker's heartbeat, because an ephemeral worker is leaving cleanly.

        A store that refuses logs a warning and nothing else, for the same reason a failed
        write does.
        """
        pk, sk = worker_key(self.queue.owner)
        try:
            self.queue.records.delete(pk, sk)
        except StorageError as exc:
            LOGGER.warning("this worker could not remove its heartbeat: %s", exc)


#: How many characters of an ask's message the weekly summary row carries as its headline.
HEADLINE_CHARS = 80

#: What a summary ask's message has to look like to name a week. Anything else means now.
WEEK_SHAPE = re.compile(r"^\d{4}-W\d{2}$")


def _headline(message: str) -> str:
    """Shorten what a person asked to the one line a summary row shows.

    :param message: The ask's message.
    :returns: The first line, cut to :data:`HEADLINE_CHARS` with a marker when it was cut.
    """
    first = message.strip().splitlines()[0] if message.strip() else "an ask"
    if len(first) <= HEADLINE_CHARS:
        return first
    return first[: HEADLINE_CHARS - 1].rstrip() + "…"


def heartbeat_interval(settings: Settings) -> float:
    """Work out how often the worker renews its lease.

    :param settings: The resolved settings.
    :returns: The interval in seconds, never below :data:`MIN_HEARTBEAT_SECONDS`.
    """
    share = settings.jira.lease_seconds * settings.worker.heartbeat_fraction
    return max(share, MIN_HEARTBEAT_SECONDS)


def pulse_interval(settings: Settings) -> float:
    """Work out how often the worker writes its own heartbeat.

    The poll interval is the natural rate, because a worker that polls every 30 seconds is
    plainly alive every 30 seconds. A long poll interval is the exception. A worker that
    polls once an hour still writes every :data:`MAX_PULSE_SECONDS`, so a page notices a
    death in minutes rather than in hours.

    :param settings: The resolved settings.
    :returns: The interval in seconds, never above :data:`MAX_PULSE_SECONDS`.
    """
    return min(settings.worker.poll_seconds, MAX_PULSE_SECONDS)


async def stop_task(task: asyncio.Task[None] | None) -> None:
    """Cancel one background task and wait for it to finish.

    The lease renewal and this worker's own heartbeat both run this way.

    :param task: The task, or None when the writer was off.
    """
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        return
