"""Tests for the polling loop.

Every collaborator arrives already built, so this module hands the worker a fake queue and
a fake engine. The loop then runs with no Jira, no git, no model, and no clock to wait on.

Four behaviours carry a decision rather than an implementation detail, and each one has its
own class below. A blocked issue keeps its lease. A failed cycle releases it. A long run
renews it. One bad cycle does not stop the loop.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from typing import TYPE_CHECKING, Any

import pytest

from sodbreak.config import Settings, load_settings
from sodbreak.llm.registry import ModelRegistry
from sodbreak.loop.engine import CycleResult
from sodbreak.loop.stages import CycleState
from sodbreak.models.cycle import Cycle, CycleStatus, Stage, StageRecord, StageStatus
from sodbreak.models.score import ProjectState
from sodbreak.models.usage import Usage
from sodbreak.models.work import Lease, WorkItem, WorkItemStatus
from sodbreak.targets.registry import TargetRegistry
from sodbreak.worker import Worker, WorkerReport, WorkerStop
from sodbreak.worker.runner import MIN_HEARTBEAT_SECONDS, heartbeat_interval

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


class FakeQueue:
    """Stand in for the work queue, and record every status change."""

    def __init__(self, items: list[WorkItem | None] | None = None) -> None:
        """Hold the items the loop will claim.

        :param items: One entry per poll. ``None`` means the poll claimed nothing. The
            list runs out and then every poll claims nothing.
        """
        self.items = list(items or [])
        self.statuses: list[tuple[str, WorkItemStatus, bool, str | None]] = []
        self.renewals: list[str] = []
        self.renew_returns: WorkItem | None = make_item()
        self.jqls: list[str | None] = []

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
    ) -> None:
        """Hold the canned answers.

        A ``BaseException`` entry rather than an ``Exception`` one lets a test script a
        ``KeyboardInterrupt``, which the worker must not swallow.

        :param results: One entry per call. An exception entry raises instead.
        :param delay: How long each run takes, so a test can watch the heartbeat.
        """
        self.results = list(results or [make_result()])
        self.delay = delay
        self.calls: list[dict[str, Any]] = []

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

    def test_the_summary_names_every_count(self) -> None:
        report = WorkerReport(cycles=[make_result()], polls=3, stop=WorkerStop.MAX_CYCLES)
        line = report.summary()
        assert "1 cycles" in line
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
