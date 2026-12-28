"""Tests for the polling loop.

Every collaborator arrives already built, so this module hands the worker a fake queue and
a fake engine. The loop then runs with no Jira, no git, no model, and no clock to wait on.

Seven behaviours carry a decision rather than an implementation detail, and each one has its
own class below. A requested turn runs before a new issue. A blocked issue keeps its lease. A
failed cycle releases it. A long run renews it. One bad cycle does not stop the loop. A
delivered cycle reports itself to its issue, and a failure to report never fails the cycle.
And the worker writes down whether it runs, because nothing else can see it.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from typing import TYPE_CHECKING, Any

import pytest

from sodbreak.config import Settings, load_settings
from sodbreak.jira.groom import GroomReport
from sodbreak.jira.summary import SummaryChannel
from sodbreak.llm.registry import ModelRegistry
from sodbreak.loop.continuations import ContinuationQueue
from sodbreak.loop.engine import CycleResult
from sodbreak.loop.stages import CycleState, StageOutcome
from sodbreak.models.cycle import (
    Continuation,
    ContinuationStatus,
    Cycle,
    CycleStatus,
    Stage,
    StageRecord,
    StageStatus,
)
from sodbreak.models.plan import Plan, PlanStep
from sodbreak.models.score import ProjectState
from sodbreak.models.usage import Usage
from sodbreak.models.work import Lease, WorkItem, WorkItemStatus
from sodbreak.models.worker import WorkerHeartbeat, WorkerState
from sodbreak.storage.base import Record, RecordKind, StorageError
from sodbreak.storage.keys import WORKER_PARTITION, continuation_key, cycle_key, worker_prefix
from sodbreak.storage.memory import MemoryRecordStore
from sodbreak.targets.registry import TargetRegistry
from sodbreak.worker import Worker, WorkerReport, WorkerStop
from sodbreak.worker.runner import (
    MAX_PULSE_SECONDS,
    MIN_HEARTBEAT_SECONDS,
    heartbeat_interval,
    pulse_interval,
)

if TYPE_CHECKING:
    from pathlib import Path


def make_item(key: str = "SOD-1") -> WorkItem:
    """Build one leased work item.

    :param key: The Jira issue key.
    :returns: The item.
    """
    return WorkItem(key=key, summary="Add the missing logger", status=WorkItemStatus.LEASED)


def make_cycle(
    cycle_id: str = "cy-1",
    *,
    status: CycleStatus = CycleStatus.DONE,
    work_item_key: str = "SOD-1",
    usd: float = 0.25,
) -> Cycle:
    """Build one finished cycle with one stage record.

    :param cycle_id: The cycle id.
    :param status: How the cycle ended.
    :param work_item_key: The issue the cycle ran for.
    :param usd: What the one stage record spent.
    :returns: The cycle.
    """
    return Cycle(
        id=cycle_id,
        project_id="sodbreak",
        maturity=1,
        status=status,
        work_item_key=work_item_key,
        branch=f"sodbreak/{work_item_key}",
        stages=[
            StageRecord(
                cycle_id=cycle_id,
                stage=Stage.IMPROVE,
                index=1,
                status=StageStatus.DONE,
                summary="scored 1 target",
                usage=Usage(requests=2, input_tokens=100, output_tokens=20, usd=usd),
            )
        ],
    )


def make_result(**overrides: Any) -> CycleResult:
    """Build what a fake engine returns.

    :param overrides: Anything a test replaces, such as ``status`` or ``usd``.
    :returns: The result.
    """
    cycle = make_cycle(**overrides)
    return CycleResult(
        cycle=cycle,
        state=CycleState(),
        project=ProjectState(project_id="sodbreak", maturity=1),
    )


def make_turn(
    *,
    status: StageStatus = StageStatus.DONE,
    usd: float = 0.1,
    error: str | None = None,
) -> CycleResult:
    """Build what a fake engine returns from one Act turn.

    A turn carries exactly one outcome, and the worker reads the last one. A result with no
    outcome would never come back from a real turn.

    :param status: How the Act stage ended.
    :param usd: What the turn cost.
    :param error: Why the stage failed, when it did.
    :returns: The result.
    """
    return CycleResult(
        cycle=make_cycle(),
        state=CycleState(),
        project=ProjectState(project_id="sodbreak", maturity=1),
        outcomes=[
            StageOutcome(
                status=status,
                summary="the agent fixed the lint error",
                usage=Usage(requests=2, input_tokens=100, output_tokens=20, usd=usd),
                error=error,
            )
        ],
    )


def ask_turn(
    records: MemoryRecordStore,
    cycle_id: str = "cy-1",
    message: str = "fix the lint error",
) -> Continuation:
    """Queue one requested turn the way the web process does.

    :param records: The record store the worker reads.
    :param cycle_id: The cycle to continue.
    :param message: What the person said.
    :returns: The queued turn.
    """
    pk, sk = cycle_key(cycle_id)
    records.put(Record(pk=pk, sk=sk, kind=RecordKind.CYCLE, data={}))
    return ContinuationQueue(records=records).ask(cycle_id, message)


class FakeQueue:
    """Stand in for the work queue, and record every status change."""

    def __init__(
        self,
        items: list[WorkItem | None] | None = None,
        *,
        records: MemoryRecordStore | None = None,
    ) -> None:
        """Hold the items the loop will claim.

        :param items: One entry per poll. ``None`` means the poll claimed nothing. The
            list runs out and then every poll claims nothing.
        :param records: Where the worker writes its own heartbeat.
        """
        self.owner = "box-123"
        self.records = records if records is not None else MemoryRecordStore()
        # The real queue holds a Jira client, and `Worker.from_settings` reads it to build
        # the summary channel. None builds a channel that stores a week and posts nothing.
        self.client = None
        self.items = list(items or [])
        self.statuses: list[tuple[str, WorkItemStatus, bool, str | None]] = []
        self.renewals: list[str] = []
        self.renew_returns: WorkItem | None = make_item()
        self.jqls: list[str | None] = []
        self.held: dict[str, WorkItem] = {}

    def stored(self, issue_key: str) -> tuple[WorkItem, int] | None:
        """Read one item the store already holds, with no Jira call.

        :param issue_key: The Jira issue key.
        :returns: The item and its version, or None when the store holds none.
        """
        found = self.held.get(issue_key)
        return None if found is None else (found, 1)

    def next_item(self, jql: str | None = None) -> WorkItem | None:
        """Claim the next item the test scripted.

        :param jql: The query the worker passed.
        :returns: The item, or None.
        """
        self.jqls.append(jql)
        return self.items.pop(0) if self.items else None

    def set_status(
        self,
        issue_key: str,
        status: WorkItemStatus,
        *,
        release: bool = False,
        cycle_id: str | None = None,
    ) -> WorkItem | None:
        """Record the status change the worker asked for.

        :param issue_key: The Jira issue key.
        :param status: The new status.
        :param release: Drop the lease.
        :param cycle_id: The cycle to append.
        :returns: None. The worker ignores the return value.
        """
        self.statuses.append((issue_key, status, release, cycle_id))
        return None

    def renew(self, issue_key: str) -> WorkItem | None:
        """Record a lease renewal.

        :param issue_key: The Jira issue key.
        :returns: The item while this worker holds the lease, otherwise None.
        """
        self.renewals.append(issue_key)
        return self.renew_returns

    def final(self, issue_key: str) -> tuple[str, WorkItemStatus, bool, str | None]:
        """Return the last status change for one issue.

        :param issue_key: The Jira issue key.
        :returns: The recorded tuple.
        """
        return [entry for entry in self.statuses if entry[0] == issue_key][-1]


class FakeEngine:
    """Stand in for the cycle engine, and record what it was asked to run."""

    def __init__(
        self,
        results: list[CycleResult | BaseException] | None = None,
        *,
        delay: float = 0.0,
        records: MemoryRecordStore | None = None,
        turns: list[CycleResult | BaseException] | None = None,
        cycles: dict[str, Cycle] | None = None,
    ) -> None:
        """Hold the canned answers.

        A ``BaseException`` entry rather than an ``Exception`` one lets a test script a
        ``KeyboardInterrupt``, which the worker must not swallow.

        :param results: One entry per call. An exception entry raises instead.
        :param delay: How long each run takes, so a test can watch the heartbeat.
        :param records: The record store the turn queue reads. ``None`` means the worker
            runs no turn, which is the shape every cycle test wants.
        :param turns: One entry per :meth:`continue_act` call.
        :param cycles: What :meth:`load_cycle` returns, keyed by cycle id.
        """
        self.results = list(results or [make_result()])
        self.delay = delay
        self.records = records
        self.turns = list(turns or [make_result()])
        self.cycles = dict(cycles or {})
        self.calls: list[dict[str, Any]] = []
        self.said: list[dict[str, Any]] = []

    async def run(
        self,
        *,
        cycle: Cycle | None = None,
        work_item: WorkItem | None = None,
        dry_run: bool = False,
    ) -> CycleResult:
        """Return the next canned answer.

        :param cycle: The cycle to resume. The worker never passes one.
        :param work_item: The claimed issue.
        :param dry_run: Push nothing and open no pull request.
        :raises BaseException: The test scripted a failure before the first stage.
        :returns: The canned result.
        """
        self.calls.append({"cycle": cycle, "work_item": work_item, "dry_run": dry_run})
        if self.delay:
            await asyncio.sleep(self.delay)
        answer = self.results.pop(0) if self.results else make_result()
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def load_cycle(self, cycle_id: str) -> Cycle | None:
        """Return the stored cycle a turn continues.

        :param cycle_id: The cycle id.
        :returns: The cycle, or None when the test seeded none.
        """
        return self.cycles.get(cycle_id)

    async def continue_act(
        self,
        cycle: Cycle,
        *,
        instruction: str,
        work_item: WorkItem | None = None,
    ) -> CycleResult:
        """Return the next canned turn.

        :param cycle: The cycle to continue.
        :param instruction: What the person said.
        :param work_item: The issue the cycle ran for.
        :raises BaseException: The test scripted a failure.
        :returns: The canned result.
        """
        self.said.append({"cycle": cycle, "instruction": instruction, "work_item": work_item})
        if self.delay:
            await asyncio.sleep(self.delay)
        answer = self.turns.pop(0) if self.turns else make_result()
        if isinstance(answer, BaseException):
            raise answer
        return answer


class RaisingSummary:
    """Stand in for a summary channel that cannot reach Jira.

    One refusal covers every way the weekly comment fails. The model declines, Jira rejects
    the edit, and the chart does not render. The worker treats all three the same way.
    """

    async def record(self, *args: Any, **kwargs: Any) -> None:
        """Refuse the cycle.

        :param args: What the worker passed.
        :param kwargs: What the worker passed.
        :raises RuntimeError: Always.
        """
        msg = "jira refused the comment"
        raise RuntimeError(msg)


def make_worker(
    queue: FakeQueue,
    engine: FakeEngine,
    **overrides: Any,
) -> Worker:
    """Build a worker over the two fakes.

    :param queue: The fake queue.
    :param engine: The fake engine.
    :param overrides: Anything a test replaces.
    :returns: The worker.
    """
    options: dict[str, Any] = {"poll_seconds": 0.0, "heartbeat_seconds": 0.0}
    options.update(overrides)
    return Worker(queue=queue, engine=engine, **options)  # type: ignore[arg-type]


@pytest.fixture
def settings(no_config_file: Path) -> Settings:
    """Load the defaults in a directory holding no configuration file.

    :param no_config_file: The temporary working directory.
    :returns: The resolved settings.
    """
    return load_settings(None)


class TestTheHeartbeatInterval:
    """A lapsed lease lets a second worker claim an issue the first one is working on."""

    def test_the_interval_is_a_share_of_the_lease(self, settings: Settings) -> None:
        settings.jira.lease_seconds = 600
        settings.worker.heartbeat_fraction = 0.5
        assert heartbeat_interval(settings) == pytest.approx(300.0)

    def test_a_short_lease_still_renews_no_faster_than_the_floor(self, settings: Settings) -> None:
        """A one second lease with a tenth fraction would otherwise renew ten times a second."""
        settings.jira.lease_seconds = 1
        settings.worker.heartbeat_fraction = 0.1
        assert heartbeat_interval(settings) == pytest.approx(MIN_HEARTBEAT_SECONDS)


class TestTheReport:
    """The report is what an operator reads, and what a scheduled job exits on."""

    def test_an_empty_report_counts_nothing(self) -> None:
        report = WorkerReport()
        assert (report.done, report.blocked, report.failed) == (0, 0, 0)
        assert report.usd() == pytest.approx(0.0)

    def test_the_counts_split_by_cycle_status(self) -> None:
        report = WorkerReport(
            cycles=[
                make_result(cycle_id="cy-1"),
                make_result(cycle_id="cy-2", status=CycleStatus.BLOCKED),
                make_result(cycle_id="cy-3", status=CycleStatus.FAILED),
            ]
        )
        assert (report.done, report.blocked, report.failed) == (1, 1, 1)

    def test_the_spend_adds_up_the_stage_records(self) -> None:
        """The engine charges the budget on the stage record, so that is where the cost is."""
        report = WorkerReport(
            cycles=[make_result(cycle_id="cy-1", usd=0.25), make_result(cycle_id="cy-2", usd=0.5)]
        )
        assert report.usd() == pytest.approx(0.75)

    def test_the_spend_adds_up_the_turn_outcomes(self) -> None:
        """A turn reads its outcome rather than the stage records a cycle already carries."""
        report = WorkerReport(turns=[make_turn(usd=0.1), make_turn(usd=0.2)])
        assert report.usd() == pytest.approx(0.3)

    def test_a_turn_changes_no_cycle_count(self) -> None:
        """A turn appends a stage record to a finished cycle, so the cycle counts stay put."""
        report = WorkerReport(cycles=[make_result()], turns=[make_turn()])
        assert (report.done, report.blocked, report.failed) == (1, 0, 0)

    def test_the_spend_counts_one_cycle_once(self) -> None:
        """A turn runs on a cycle this worker may also have run, so a double read would drift."""
        report = WorkerReport(cycles=[make_result(usd=0.25)], turns=[make_turn(usd=0.1)])
        assert report.usd() == pytest.approx(0.35)

    def test_the_summary_names_every_count(self) -> None:
        report = WorkerReport(cycles=[make_result()], polls=3, stop=WorkerStop.MAX_CYCLES)
        line = report.summary()
        assert "1 cycles" in line
        assert "0 turns" in line
        assert "3 polls" in line
        assert "stopped on max_cycles" in line


class TestRunningOneItem:
    """One claimed issue, from the status change to the report."""

    async def test_the_item_goes_running_before_the_cycle_starts(self) -> None:
        queue, engine = FakeQueue(), FakeEngine()
        await make_worker(queue, engine).run_item(make_item())
        assert queue.statuses[0] == ("SOD-1", WorkItemStatus.RUNNING, False, None)

    async def test_the_claimed_item_reaches_the_engine(self) -> None:
        queue, engine = FakeQueue(), FakeEngine()
        item = make_item()
        await make_worker(queue, engine).run_item(item)
        assert engine.calls[0]["work_item"] is item

    async def test_the_dry_run_flag_reaches_the_engine(self) -> None:
        queue, engine = FakeQueue(), FakeEngine()
        await make_worker(queue, engine, dry_run=True).run_item(make_item())
        assert engine.calls[0]["dry_run"] is True

    async def test_a_finished_cycle_marks_the_item_done_and_releases_the_lease(self) -> None:
        queue, engine = FakeQueue(), FakeEngine()
        await make_worker(queue, engine).run_item(make_item())
        assert queue.final("SOD-1") == ("SOD-1", WorkItemStatus.DONE, True, "cy-1")

    async def test_the_cycle_id_lands_on_the_item(self) -> None:
        """A reviewer reads the issue, so the issue has to name the cycle that ran."""
        queue, engine = FakeQueue(), FakeEngine([make_result(cycle_id="cy-42")])
        await make_worker(queue, engine).run_item(make_item())
        assert queue.final("SOD-1")[3] == "cy-42"


class TestTheWeeklySummary:
    """One delivered cycle joins the weekly Jira comment on its own issue.

    The comment reports work that already shipped, so nothing on this path may fail a
    cycle. Five properties carry the weight. A delivered cycle writes a week. A dry run and
    an unfinished cycle write nothing. The running count reads the item the queue holds
    rather than the stale one in hand. The headline is the line the cycle already wrote.
    And a channel that raises still returns the result.

    The channel these tests build holds a record store and no Jira client, so it stores a
    week and posts nothing. :mod:`tests.test_jira_summary` covers what it posts.
    """

    @staticmethod
    def build(**overrides: Any) -> tuple[FakeQueue, FakeEngine, SummaryChannel]:
        """Build the two fakes and one channel over the store they share.

        :param overrides: Anything a test replaces on the cycle, such as ``status``.
        :returns: The queue, the engine, and the channel.
        """
        records = MemoryRecordStore()
        queue = FakeQueue(records=records)
        engine = FakeEngine([make_result(**overrides)])
        return queue, engine, SummaryChannel(records=records)

    async def test_a_delivered_cycle_writes_its_week(self) -> None:
        queue, engine, channel = self.build()
        await make_worker(queue, engine, summary=channel).run_item(make_item())
        assert [week.issue_key for week in channel.weeks("SOD-1")] == ["SOD-1"]

    async def test_the_week_holds_the_cycle_that_ran(self) -> None:
        queue, engine, channel = self.build(cycle_id="cy-42")
        await make_worker(queue, engine, summary=channel).run_item(make_item())
        assert channel.weeks("SOD-1")[0].holds("cy-42")

    async def test_a_dry_run_writes_nothing(self) -> None:
        """A dry run changes no repository, so it has nothing to report to anyone."""
        queue, engine, channel = self.build()
        await make_worker(queue, engine, summary=channel, dry_run=True).run_item(make_item())
        assert channel.weeks("SOD-1") == []

    async def test_a_failed_cycle_writes_nothing(self) -> None:
        """The comment reports delivered work, and a failed cycle delivered none."""
        queue, engine, channel = self.build(status=CycleStatus.FAILED)
        await make_worker(queue, engine, summary=channel).run_item(make_item())
        assert channel.weeks("SOD-1") == []

    async def test_a_blocked_cycle_writes_nothing(self) -> None:
        """A blocked cycle asked a question, and the question has its own comment."""
        queue, engine, channel = self.build(status=CycleStatus.BLOCKED)
        await make_worker(queue, engine, summary=channel).run_item(make_item())
        assert channel.weeks("SOD-1") == []

    async def test_an_absent_channel_runs_the_cycle_anyway(self) -> None:
        """A process that reaches no Jira builds no channel, and it still runs cycles."""
        queue, engine = FakeQueue(), FakeEngine()
        result = await make_worker(queue, engine).run_item(make_item())
        assert result is not None

    async def test_the_running_count_reads_the_item_the_queue_holds(self) -> None:
        """The report appends the cycle id, so the item in hand is short by one cycle."""
        queue, engine, channel = self.build()
        queue.held["SOD-1"] = make_item().model_copy(update={"cycle_ids": ["cy-0", "cy-1"]})
        await make_worker(queue, engine, summary=channel).run_item(make_item())
        assert channel.weeks("SOD-1")[0].issue_cycles == 2

    async def test_an_empty_store_falls_back_to_the_item_in_hand(self) -> None:
        """The queue holds nothing for a brand new issue, and the week still counts one."""
        queue, engine, channel = self.build()
        await make_worker(queue, engine, summary=channel).run_item(make_item())
        assert channel.weeks("SOD-1")[0].issue_cycles == 1

    async def test_the_headline_is_the_commit_subject(self) -> None:
        """A reader of the issue gets the line the reader of the git log already gets."""
        records = MemoryRecordStore()
        queue = FakeQueue(records=records)
        engine = FakeEngine(
            [
                CycleResult(
                    cycle=make_cycle(),
                    state=CycleState(
                        plan=Plan(
                            cycle_id="cy-1",
                            steps=[PlanStep(id="step-1", intent="Write the logger")],
                        )
                    ),
                    project=ProjectState(project_id="sodbreak", maturity=1),
                )
            ]
        )
        channel = SummaryChannel(records=records)
        await make_worker(queue, engine, summary=channel).run_item(make_item())
        # A person wrote the issue title, so it wins over the plan step intent.
        assert channel.weeks("SOD-1")[0].notes[0].headline == "feat(cycle): Add the missing logger"

    async def test_a_cycle_with_no_plan_reports_the_issue_title(self) -> None:
        """A cycle can finish with no stored plan, and the week still names the work."""
        queue, engine, channel = self.build()
        await make_worker(queue, engine, summary=channel).run_item(make_item())
        assert channel.weeks("SOD-1")[0].notes[0].headline == "Add the missing logger"

    async def test_a_raising_channel_still_returns_the_result(self) -> None:
        """The work shipped. A comment that never posts is a cosmetic loss."""
        queue, engine, _ = self.build()
        result = await make_worker(queue, engine, summary=RaisingSummary()).run_item(make_item())
        assert result is not None

    async def test_a_raising_channel_leaves_the_item_done(self) -> None:
        queue, engine, _ = self.build()
        await make_worker(queue, engine, summary=RaisingSummary()).run_item(make_item())
        assert queue.final("SOD-1")[1] is WorkItemStatus.DONE

    async def test_a_raising_channel_says_what_broke(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Nothing else can see the failure, because the cycle reports success."""
        queue, engine, _ = self.build()
        with caplog.at_level(logging.ERROR):
            await make_worker(queue, engine, summary=RaisingSummary()).run_item(make_item())
        assert "SOD-1" in caplog.text


class TestARequestedTurn:
    """A person asked one cycle for another Act turn, and the worker runs it.

    A turn runs one stage in a worktree a cycle already used. So two properties carry the
    weight. The turn reaches the engine with the same work item, and a busy cycle leaves its
    turn queued rather than starting a second agent in one worktree.
    """

    @staticmethod
    def build(**overrides: Any) -> tuple[FakeQueue, FakeEngine, MemoryRecordStore]:
        """Build a queue, an engine, and the store they share.

        :param overrides: Anything a test replaces on the engine, such as ``turns``.
        :returns: The queue, the engine, and the record store.
        """
        records = MemoryRecordStore()
        options: dict[str, Any] = {
            "records": records,
            "cycles": {"cy-1": make_cycle()},
            "turns": [make_turn()],
        }
        options.update(overrides)
        return FakeQueue(), FakeEngine(**options), records

    async def test_the_instruction_reaches_the_engine(self) -> None:
        queue, engine, records = self.build()
        ask = ask_turn(records)
        await make_worker(queue, engine).run_turn(ask)
        assert engine.said[0]["instruction"] == "fix the lint error"

    async def test_the_stored_item_reaches_the_engine(self) -> None:
        """The turn adopts the worktree the cycle used, and the item names it."""
        queue, engine, records = self.build()
        item = make_item()
        queue.held["SOD-1"] = item
        await make_worker(queue, engine).run_turn(ask_turn(records))
        assert engine.said[0]["work_item"] is item

    async def test_a_scheduled_cycle_passes_no_item(self) -> None:
        """A cycle with no issue names its worktree after itself, so there is nothing to pass."""
        cycle = make_cycle().model_copy(update={"work_item_key": None})
        queue, engine, records = self.build(cycles={"cy-1": cycle})
        await make_worker(queue, engine).run_turn(ask_turn(records))
        assert engine.said[0]["work_item"] is None

    async def test_a_finished_turn_reads_done(self) -> None:
        queue, engine, records = self.build()
        ask = ask_turn(records)
        await make_worker(queue, engine).run_turn(ask)
        found = ContinuationQueue(records=records).for_cycle("cy-1")[0]
        assert found.status is ContinuationStatus.DONE

    async def test_a_finished_turn_records_its_number(self) -> None:
        """The page links the transcript the turn wrote, and the number names it."""
        queue, engine, records = self.build()
        await make_worker(queue, engine).run_turn(ask_turn(records))
        assert ContinuationQueue(records=records).for_cycle("cy-1")[0].turn == 1

    async def test_a_failed_stage_records_the_reason(self) -> None:
        """The person who asked reads the page, so the reason belongs on the ask."""
        turn = make_turn(status=StageStatus.FAILED, error="make lint still fails")
        queue, engine, records = self.build(turns=[turn])
        await make_worker(queue, engine).run_turn(ask_turn(records))
        found = ContinuationQueue(records=records).for_cycle("cy-1")[0]
        assert found.status is ContinuationStatus.FAILED
        assert found.error == "make lint still fails"

    async def test_a_raising_engine_fails_the_turn_and_returns_nothing(self) -> None:
        """The engine catches a failing stage. It does not catch git refusing a worktree."""
        queue, engine, records = self.build(turns=[RuntimeError("git refused the worktree")])
        result = await make_worker(queue, engine).run_turn(ask_turn(records))
        assert result is None
        found = ContinuationQueue(records=records).for_cycle("cy-1")[0]
        assert found.status is ContinuationStatus.FAILED
        assert "git refused the worktree" in (found.error or "")

    async def test_an_absent_cycle_fails_the_turn(self) -> None:
        """A turn on a cycle nobody can load must not sit queued forever."""
        queue, engine, records = self.build(cycles={})
        await make_worker(queue, engine).run_turn(ask_turn(records))
        found = ContinuationQueue(records=records).for_cycle("cy-1")[0]
        assert found.status is ContinuationStatus.FAILED
        assert engine.said == []

    async def test_a_busy_cycle_leaves_its_turn_queued(self) -> None:
        """Two agents in one worktree would write over each other."""
        queue, engine, records = self.build()
        queue.held["SOD-1"] = make_item()
        ask_turn(records)
        report = await make_worker(queue, engine).run(max_polls=1)
        assert report.turns == []
        assert ContinuationQueue(records=records).waiting_for("cy-1") is not None

    async def test_a_free_cycle_runs_its_turn(self) -> None:
        """The same item, released, is what the next poll finds."""
        queue, engine, records = self.build()
        queue.held["SOD-1"] = make_item().model_copy(update={"status": WorkItemStatus.DONE})
        ask_turn(records)
        report = await make_worker(queue, engine).run(max_polls=1)
        assert len(report.turns) == 1

    async def test_a_turn_runs_before_a_new_issue(self) -> None:
        """A person waiting on a page is worth more than the next issue in the queue."""
        queue, engine, records = self.build()
        queue.items = [make_item()]
        ask_turn(records)
        await make_worker(queue, engine).run(max_polls=1)
        assert engine.said != []
        assert queue.jqls == []

    async def test_the_next_poll_takes_the_issue(self) -> None:
        """One waiting turn must not hold the issue queue shut."""
        queue, engine, records = self.build()
        queue.items = [make_item()]
        ask_turn(records)
        report = await make_worker(queue, engine).run(max_polls=2)
        assert len(report.turns) == 1
        assert len(report.cycles) == 1

    async def test_a_turn_counts_one_poll(self) -> None:
        """``max_polls`` has to bound the whole run, turns included."""
        queue, engine, records = self.build()
        ask_turn(records)
        report = await make_worker(queue, engine).run(max_polls=1)
        assert report.stop is WorkerStop.MAX_POLLS
        assert report.polls == 1

    async def test_a_turn_counts_no_cycle(self) -> None:
        """A turn is one stage on a finished cycle, so ``max_cycles`` must ignore it."""
        queue, engine, records = self.build()
        ask_turn(records)
        report = await make_worker(queue, engine).run(max_polls=2, max_cycles=1)
        assert report.cycles == []

    async def test_a_worker_with_no_store_runs_no_turn(self) -> None:
        """Nothing durable holds the ask, so there is nothing for this worker to claim."""
        queue, engine = FakeQueue(), FakeEngine()
        assert make_worker(queue, engine).turns is None

    async def test_the_turn_reaches_the_log(self, caplog: pytest.LogCaptureFixture) -> None:
        """An operator reads what a worker did on behalf of a person."""
        queue, engine, records = self.build()
        with caplog.at_level("INFO"):
            await make_worker(queue, engine).run_turn(ask_turn(records))
        assert "ran a turn for web" in caplog.text

    async def test_a_deleted_ask_does_not_stop_the_worker(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A record that went away while the turn ran is not worth ending a worker for."""
        queue, engine, records = self.build()
        ask = ask_turn(records)
        records.delete(*continuation_key("cy-1", ask.id))
        with caplog.at_level("WARNING"):
            await make_worker(queue, engine).run_turn(ask)
        assert "could not record its end" in caplog.text


class TestABlockedCycle:
    """A blocked issue keeps its lease on purpose."""

    async def test_the_item_goes_blocked(self) -> None:
        queue = FakeQueue()
        engine = FakeEngine([make_result(status=CycleStatus.BLOCKED)])
        await make_worker(queue, engine).run_item(make_item())
        assert queue.final("SOD-1")[1] is WorkItemStatus.BLOCKED

    async def test_the_lease_stays(self) -> None:
        """A released lease makes the item claimable at once, so the worker would re-block it."""
        queue = FakeQueue()
        engine = FakeEngine([make_result(status=CycleStatus.BLOCKED)])
        await make_worker(queue, engine).run_item(make_item())
        assert queue.final("SOD-1")[2] is False

    async def test_the_kept_lease_makes_the_item_unclaimable(self) -> None:
        """This is the property the decision rests on, so it gets asserted on the model."""
        now = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
        item = WorkItem(
            key="SOD-1",
            status=WorkItemStatus.BLOCKED,
            lease=Lease(owner="w-1", acquired_at=now, expires_at=now + dt.timedelta(hours=1)),
        )
        assert item.is_claimable(now) is False
        assert item.model_copy(update={"lease": None}).is_claimable(now) is True


class TestAFailedCycle:
    """A failed cycle releases the lease, and the item is not claimable anyway."""

    async def test_a_failed_cycle_releases_the_lease(self) -> None:
        queue = FakeQueue()
        engine = FakeEngine([make_result(status=CycleStatus.FAILED)])
        await make_worker(queue, engine).run_item(make_item())
        assert queue.final("SOD-1") == ("SOD-1", WorkItemStatus.FAILED, True, "cy-1")

    async def test_a_failed_item_is_not_claimable(self) -> None:
        """Releasing the lease on a failure is safe only because the status refuses a claim."""
        now = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
        item = WorkItem(key="SOD-1", status=WorkItemStatus.FAILED)
        assert item.is_claimable(now) is False

    async def test_a_raising_engine_fails_the_item_and_returns_nothing(self) -> None:
        """The engine catches a failing stage. It does not catch git refusing a worktree."""
        queue = FakeQueue()
        engine = FakeEngine([RuntimeError("git refused the worktree")])
        result = await make_worker(queue, engine).run_item(make_item())
        assert result is None
        assert queue.final("SOD-1") == ("SOD-1", WorkItemStatus.FAILED, True, None)

    async def test_the_raised_failure_reaches_the_log(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        queue = FakeQueue()
        engine = FakeEngine([RuntimeError("git refused the worktree")])
        with caplog.at_level("ERROR"):
            await make_worker(queue, engine).run_item(make_item())
        assert "git refused the worktree" in caplog.text


class TestTheHeartbeat:
    """A long Act run outlives one lease period."""

    async def test_no_heartbeat_renews_nothing(self) -> None:
        queue, engine = FakeQueue(), FakeEngine()
        await make_worker(queue, engine, heartbeat_seconds=0.0).run_item(make_item())
        assert queue.renewals == []

    async def test_a_long_run_renews_the_lease(self) -> None:
        queue, engine = FakeQueue(), FakeEngine(delay=0.05)
        await make_worker(queue, engine, heartbeat_seconds=0.005).run_item(make_item())
        assert queue.renewals
        assert set(queue.renewals) == {"SOD-1"}

    async def test_the_heartbeat_stops_when_the_cycle_finishes(self) -> None:
        """A task left running would renew a lease the worker no longer holds."""
        queue, engine = FakeQueue(), FakeEngine(delay=0.02)
        await make_worker(queue, engine, heartbeat_seconds=0.005).run_item(make_item())
        before = len(queue.renewals)
        await asyncio.sleep(0.03)
        assert len(queue.renewals) == before

    async def test_a_lost_lease_stops_the_renewal_rather_than_reacquiring(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Reacquiring would open a window for a second worker between the two calls."""
        queue, engine = FakeQueue(), FakeEngine(delay=0.05)
        queue.renew_returns = None
        with caplog.at_level("WARNING"):
            await make_worker(queue, engine, heartbeat_seconds=0.005).run_item(make_item())
        assert len(queue.renewals) == 1
        assert "the lease on SOD-1 is gone" in caplog.text


class SpyStore(MemoryRecordStore):
    """A record store that remembers every write rather than only the last one.

    One worker owns one heartbeat key, so each write replaces the one before it. A state the
    worker held for one second therefore leaves nothing behind. A test that wants to see the
    worker say ``running`` has to watch the writes rather than read the store.
    """

    def __init__(self) -> None:
        """Build an empty store that records its writes."""
        super().__init__()
        self.writes: list[Record] = []

    def put(self, record: Record) -> None:
        """Write one record, and keep a copy.

        :param record: The record to write.
        """
        self.writes.append(record.model_copy(deep=True))
        super().put(record)


def beats(records: MemoryRecordStore) -> list[WorkerHeartbeat]:
    """Read back the heartbeat each worker last wrote.

    :param records: The record store the worker wrote to.
    :returns: The heartbeats, in sort key order.
    """
    found = records.query(WORKER_PARTITION, sk_prefix=worker_prefix())
    return [WorkerHeartbeat.model_validate(record.data) for record in found]


def written(records: SpyStore) -> list[WorkerHeartbeat]:
    """Read every heartbeat the worker wrote, in write order.

    :param records: The spy store the worker wrote to.
    :returns: The heartbeats, oldest first.
    """
    return [
        WorkerHeartbeat.model_validate(record.data)
        for record in records.writes
        if record.kind is RecordKind.WORKER
    ]


class TestThePulseInterval:
    """How often a worker promises to say it is alive."""

    def test_the_interval_follows_the_poll_interval(self, settings: Settings) -> None:
        """A worker that polls every 30 seconds is plainly alive every 30 seconds."""
        settings.worker.poll_seconds = 30.0
        assert pulse_interval(settings) == pytest.approx(30.0)

    def test_a_rare_poll_still_writes_within_the_cap(self, settings: Settings) -> None:
        """Without the cap an hourly poll would leave the page saying down for an hour."""
        settings.worker.poll_seconds = 3600.0
        assert pulse_interval(settings) == pytest.approx(MAX_PULSE_SECONDS)


class TestTheWorkerHeartbeat:
    """The record that tells a page whether anything runs.

    The web process shares nothing with the worker but the two stores. So every claim the
    page makes rests on this one record.
    """

    async def test_no_pulse_writes_nothing(self) -> None:
        """Every direct construction and every other test leaves this off."""
        queue, engine = FakeQueue(), FakeEngine()
        await make_worker(queue, engine).run(stop_when_idle=True)
        assert beats(queue.records) == []

    async def test_the_first_write_lands_before_the_first_poll(self) -> None:
        """A worker that waited a whole interval would let the page say nothing runs."""
        queue, engine = FakeQueue(), FakeEngine()
        worker = make_worker(queue, engine, pulse_seconds=600.0)
        await worker.run(max_polls=1)
        assert [beat.worker_id for beat in beats(queue.records)] == ["box-123"]

    async def test_the_record_carries_no_status(self) -> None:
        """The status index is sparse on purpose, and a queue view reads no worker."""
        queue, engine = FakeQueue(), FakeEngine()
        await make_worker(queue, engine, pulse_seconds=600.0).run(max_polls=1)
        found = queue.records.query(WORKER_PARTITION, sk_prefix=worker_prefix())
        assert [record.status for record in found] == [None]
        assert [record.kind for record in found] == [RecordKind.WORKER]

    async def test_the_record_carries_the_promised_interval(self) -> None:
        """The reader needs no configuration, because the promise travels with the record."""
        queue, engine = FakeQueue(), FakeEngine()
        await make_worker(queue, engine, pulse_seconds=42.0).run(max_polls=1)
        assert beats(queue.records)[0].interval_seconds == pytest.approx(42.0)

    async def test_a_long_run_writes_while_the_cycle_runs(self) -> None:
        """The loop does not poll during a cycle, so a poll driven write would go stale."""
        records = SpyStore()
        queue = FakeQueue([make_item()], records=records)
        engine = FakeEngine(delay=0.05)
        worker = make_worker(queue, engine, pulse_seconds=0.005)
        await worker.run(max_cycles=1)
        running = [beat for beat in written(records) if beat.state is WorkerState.RUNNING]
        assert running
        assert running[0].issue_key == "SOD-1"

    async def test_the_last_write_says_stopped_and_why(self) -> None:
        """A page reads this to tell a clean exit from a death that wrote nothing."""
        queue, engine = FakeQueue(), FakeEngine()
        await make_worker(queue, engine, pulse_seconds=600.0).run(stop_when_idle=True)
        final = beats(queue.records)[0]
        assert final.state is WorkerState.STOPPED
        assert final.note == "idle"

    async def test_an_unexpected_fault_lands_in_the_note(self) -> None:
        """This is what the page shows rather than only the word down."""
        queue, engine = FakeQueue([make_item()]), FakeEngine()
        worker = make_worker(queue, engine, pulse_seconds=600.0)
        queue.items = [make_item()]

        def explode(jql: str | None = None) -> WorkItem | None:
            raise RuntimeError("the name does not resolve")

        queue.next_item = explode  # type: ignore[method-assign]
        with pytest.raises(RuntimeError):
            await worker.run()
        final = beats(queue.records)[0]
        assert final.state is WorkerState.STOPPED
        assert final.note == "RuntimeError: the name does not resolve"

    async def test_the_counters_reach_the_record(self) -> None:
        queue, engine = FakeQueue([make_item()]), FakeEngine()
        await make_worker(queue, engine, pulse_seconds=600.0).run(max_cycles=1)
        final = beats(queue.records)[0]
        assert (final.polls, final.cycles) == (1, 1)

    async def test_a_store_that_refuses_the_write_only_warns(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A worker that died because it could not describe itself is the worse outcome."""
        queue, engine = FakeQueue(), FakeEngine()

        def refuse(record: Record) -> None:
            raise StorageError("the table is gone")

        queue.records.put = refuse  # type: ignore[method-assign]
        with caplog.at_level("WARNING"):
            report = await make_worker(queue, engine, pulse_seconds=600.0).run(stop_when_idle=True)
        assert report.stop is WorkerStop.IDLE
        assert "could not write its heartbeat" in caplog.text

    async def test_a_turn_names_the_cycle_it_runs(self) -> None:
        """A turn carries a cycle id, which a claimed issue does not."""
        records = SpyStore()
        queue = FakeQueue(records=records)
        engine = FakeEngine(
            records=records,
            cycles={"cy-1": make_cycle()},
            turns=[make_turn()],
            delay=0.05,
        )
        ask_turn(records)
        await make_worker(queue, engine, pulse_seconds=0.005).run(max_polls=1)
        running = [beat for beat in written(records) if beat.state is WorkerState.RUNNING]
        assert running
        assert running[0].cycle_id == "cy-1"


class TestThePollingLoop:
    """Where the loop stops, and what it reports when it does."""

    async def test_stop_when_idle_ends_on_the_first_empty_poll(self) -> None:
        queue, engine = FakeQueue([make_item()]), FakeEngine()
        report = await make_worker(queue, engine).run(stop_when_idle=True)
        assert report.stop is WorkerStop.IDLE
        assert (report.polls, report.idle_polls, len(report.cycles)) == (2, 1, 1)

    async def test_max_cycles_stops_after_the_last_cycle(self) -> None:
        items = [make_item("SOD-1"), make_item("SOD-2"), make_item("SOD-3")]
        queue, engine = FakeQueue(items), FakeEngine()
        report = await make_worker(queue, engine).run(max_cycles=2)
        assert report.stop is WorkerStop.MAX_CYCLES
        assert len(report.cycles) == 2

    async def test_max_polls_stops_even_with_work_waiting(self) -> None:
        items = [make_item("SOD-1"), make_item("SOD-2"), make_item("SOD-3")]
        queue, engine = FakeQueue(items), FakeEngine()
        report = await make_worker(queue, engine).run(max_polls=2)
        assert report.stop is WorkerStop.MAX_POLLS
        assert report.polls == 2

    async def test_an_empty_queue_waits_the_poll_interval(self) -> None:
        """Without the wait an empty queue would spin the Jira API as fast as it answers."""
        queue, engine = FakeQueue(), FakeEngine()
        worker = make_worker(queue, engine, poll_seconds=0.01)
        loop = asyncio.get_running_loop()
        started = loop.time()
        await worker.run(max_polls=3)
        assert loop.time() - started >= 0.02

    async def test_one_bad_cycle_does_not_stop_the_loop(self) -> None:
        """An unattended worker that dies on one bad issue stops working on every other one."""
        queue = FakeQueue([make_item("SOD-1"), make_item("SOD-2")])
        engine = FakeEngine([RuntimeError("git refused"), make_result(cycle_id="cy-2")])
        report = await make_worker(queue, engine).run(max_polls=3)
        assert [result.cycle.id for result in report.cycles] == ["cy-2"]
        assert queue.final("SOD-1")[1] is WorkItemStatus.FAILED
        assert queue.final("SOD-2")[1] is WorkItemStatus.DONE

    async def test_the_jql_reaches_the_queue(self) -> None:
        queue, engine = FakeQueue(), FakeEngine()
        await make_worker(queue, engine).run(max_polls=1, jql="project = SOD")
        assert queue.jqls == ["project = SOD"]

    async def test_an_interrupt_returns_the_partial_report(self) -> None:
        """An operator who stops a worker still needs the count and the spend."""
        queue = FakeQueue([make_item("SOD-1"), make_item("SOD-2")])
        engine = FakeEngine([make_result(cycle_id="cy-1"), KeyboardInterrupt()])
        report = await make_worker(queue, engine).run()
        assert report.stop is WorkerStop.INTERRUPT
        assert [result.cycle.id for result in report.cycles] == ["cy-1"]
        assert report.usd() == pytest.approx(0.25)

    async def test_the_finished_run_reaches_the_log(self, caplog: pytest.LogCaptureFixture) -> None:
        queue, engine = FakeQueue(), FakeEngine()
        with caplog.at_level("INFO"):
            await make_worker(queue, engine).run(stop_when_idle=True)
        assert "worker finished" in caplog.text


class FakeGroom:
    """Stand in for the framework issue channel.

    :ivar passes: One entry per call, holding whether the caller asked for a dry run.
    :ivar raises: What the pass raises, or ``None`` to report instead.
    """

    def __init__(
        self, raises: Exception | None = None, *, report: GroomReport | None = None
    ) -> None:
        """Build the fake.

        :param raises: What every pass raises.
        :param report: What every pass returns. The default names one failing target.
        """
        self.passes: list[bool] = []
        self.raises = raises
        self.report = (
            report
            if report is not None
            else GroomReport(failing=1, drafted=["demo-logging"], notes=["the cap holds"])
        )

    def run_once(self, *, dry_run: bool = False) -> GroomReport:
        """Record the call and answer.

        :param dry_run: What the worker asked for.
        :raises Exception: :attr:`raises` holds one.
        :returns: :attr:`report`.
        """
        self.passes.append(dry_run)
        if self.raises is not None:
            raise self.raises
        return self.report


class TestTheIdleGroom:
    """The framework asks for work on a poll that claimed nothing."""

    async def test_an_idle_poll_grooms(self) -> None:
        groom = FakeGroom()
        worker = make_worker(FakeQueue(), FakeEngine(), groom=groom)
        await worker.run(max_polls=2)
        assert groom.passes == [False, False]

    async def test_a_claimed_poll_does_not(self) -> None:
        """A groom on a busy queue would delay the work a person actually filed."""
        groom = FakeGroom()
        worker = make_worker(FakeQueue([make_item()]), FakeEngine(), groom=groom)
        await worker.run(max_polls=1)
        assert groom.passes == []

    async def test_a_dry_run_grooms_dry(self) -> None:
        groom = FakeGroom()
        worker = make_worker(FakeQueue(), FakeEngine(), groom=groom, dry_run=True)
        await worker.run(max_polls=1)
        assert groom.passes == [True]

    async def test_the_pass_reaches_the_log(self, caplog: pytest.LogCaptureFixture) -> None:
        worker = make_worker(FakeQueue(), FakeEngine(), groom=FakeGroom())
        with caplog.at_level("INFO"):
            await worker.run(max_polls=1)
        assert "1 failing, 1 drafted" in caplog.text
        assert "the cap holds" in caplog.text

    async def test_a_passing_scorecard_logs_no_summary(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An idle worker over a passing project would otherwise log one line per poll."""
        groom = FakeGroom(report=GroomReport())
        worker = make_worker(FakeQueue(), FakeEngine(), groom=groom)
        with caplog.at_level("INFO"):
            await worker.run(max_polls=2)
        assert groom.passes == [False, False]
        assert "groom:" not in caplog.text

    async def test_a_failed_groom_never_stops_the_worker(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A board sodbreak cannot write to must not stop it from reading one."""
        groom = FakeGroom(raises=RuntimeError("jira refused the create"))
        worker = make_worker(FakeQueue([make_item()]), FakeEngine(), groom=groom)
        with caplog.at_level("ERROR"):
            report = await worker.run(max_polls=3)
        assert report.stop is WorkerStop.MAX_POLLS
        assert len(report.cycles) == 1
        assert "the groom pass failed" in caplog.text


class TestBuildingFromSettings:
    """``from_settings`` is the one place the worker reads configuration."""

    def test_the_poll_interval_and_the_heartbeat_come_from_the_settings(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        settings.worker.poll_seconds = 12.0
        settings.jira.lease_seconds = 600
        settings.worker.heartbeat_fraction = 0.25
        worker = Worker.from_settings(
            settings,
            queue=FakeQueue(),  # type: ignore[arg-type]
            registry=ModelRegistry(test_models={}),
            targets=TargetRegistry([]),
            root=tmp_path,
        )
        assert worker.poll_seconds == pytest.approx(12.0)
        assert worker.heartbeat_seconds == pytest.approx(150.0)
        assert worker.pulse_seconds == pytest.approx(12.0)
        assert worker.engine.remove_workspace is settings.worker.remove_workspace

    def test_the_engine_carries_the_tree_and_the_library(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        targets = TargetRegistry([])
        worker = Worker.from_settings(
            settings,
            queue=FakeQueue(),  # type: ignore[arg-type]
            registry=ModelRegistry(test_models={}),
            targets=targets,
            root=tmp_path,
            dry_run=True,
        )
        assert worker.engine.root == tmp_path
        assert worker.engine.targets is targets
        assert worker.dry_run is True

    def test_the_summary_channel_reads_the_queue(self, settings: Settings, tmp_path: Path) -> None:
        """The queue already holds the store and the client, so no caller passes either one."""
        queue = FakeQueue()
        settings.jira.summary_timezone = "Europe/Berlin"
        worker = Worker.from_settings(
            settings,
            queue=queue,  # type: ignore[arg-type]
            registry=ModelRegistry(test_models={}),
            targets=TargetRegistry([]),
            root=tmp_path,
        )
        assert worker.summary is not None
        assert worker.summary.records is queue.records
        assert worker.summary.timezone == "Europe/Berlin"

    def test_the_summary_switch_reaches_the_channel(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        """``jira.comment_summary = false`` is the off switch, and it rides on the channel."""
        settings.jira.comment_summary = False
        worker = Worker.from_settings(
            settings,
            queue=FakeQueue(),  # type: ignore[arg-type]
            registry=ModelRegistry(test_models={}),
            targets=TargetRegistry([]),
            root=tmp_path,
        )
        assert worker.summary is not None
        assert worker.summary.enabled is False

    def test_the_groom_channel_reads_the_queue_too(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        """The groom files an issue and then waives its start delay, so it holds the queue."""
        queue = FakeQueue()
        targets = TargetRegistry([])
        worker = Worker.from_settings(
            settings,
            queue=queue,  # type: ignore[arg-type]
            registry=ModelRegistry(test_models={}),
            targets=targets,
            root=tmp_path,
        )
        assert worker.groom is not None
        assert worker.groom.queue is queue
        assert worker.groom.records is queue.records
        assert worker.groom.targets is targets
