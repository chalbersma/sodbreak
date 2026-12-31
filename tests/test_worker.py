"""Tests for the polling loop.

Every collaborator arrives already built, so this module hands the worker a fake queue and
a fake engine. The loop then runs with no Jira, no git, no model, and no clock to wait on.

Nine behaviours carry a decision rather than an implementation detail, and each one has its
own class below. A requested turn runs before a new issue. A claimed issue is not always a
cycle, and a label decides which runner it reaches. A blocked issue keeps its lease. A failed
cycle releases it. A long run renews it. One bad cycle does not stop the loop. A delivered
cycle reports itself to its issue, and a failure to report never fails the cycle. An idle
poll runs the score a person asked for and then grooms the framework, in that order. And the
worker writes down whether it runs, because nothing else can see it.

The fake assessor matters as much as the fake engine. A real council run calls a model once
per member per round, so a test that built one would spend money to assert on a list of
target ids.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from pathlib import Path
from typing import Any

import pytest

from sodbreak.config import Settings, load_settings
from sodbreak.councils.assessment import AssessmentResult
from sodbreak.councils.evidence import EvidencePack
from sodbreak.jira.client import JiraAuthError, JiraError, JiraUnavailableError
from sodbreak.jira.groom import GroomReport
from sodbreak.jira.summary import SummaryChannel
from sodbreak.llm.registry import ModelRegistry
from sodbreak.loop.continuations import ContinuationQueue
from sodbreak.loop.engine import CycleResult
from sodbreak.loop.errands import ErrandResult
from sodbreak.loop.scoring_requests import ScoreRequestError, ScoreRequestQueue
from sodbreak.loop.stages import CycleState, StageOutcome
from sodbreak.models.council import Verdict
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
from sodbreak.models.score import Exemption, ProjectState, ScoreRequest, ScoreRequestStatus
from sodbreak.models.target import Target
from sodbreak.models.usage import Usage
from sodbreak.models.work import (
    OPS_LABEL,
    REPORT_LABEL,
    TICKET_LABEL,
    Lease,
    WorkItem,
    WorkItemStatus,
    WorkKind,
)
from sodbreak.models.worker import WorkerHeartbeat, WorkerState
from sodbreak.storage.base import Record, RecordKind, StorageError
from sodbreak.storage.keys import (
    EVERY_TARGET,
    WORKER_PARTITION,
    continuation_key,
    cycle_key,
    worker_key,
    worker_prefix,
)
from sodbreak.storage.memory import MemoryRecordStore
from sodbreak.targets.registry import TargetRegistry
from sodbreak.worker import ProjectWorker, UnitKind, WorkerReport, WorkerStop, WorkUnit
from sodbreak.worker import runner as runner_module
from sodbreak.worker.runner import (
    MAX_PULSE_SECONDS,
    MIN_HEARTBEAT_SECONDS,
    PollKind,
    heartbeat_interval,
    pulse_interval,
)

#: A path that holds no file, so :func:`make_settings` reads the defaults alone.
NO_SUCH_CONFIG = Path("tests") / "no-such-sodbreak.toml"


def make_settings(**overrides: Any) -> Settings:
    """Build settings that read nothing from the checkout.

    ``load_settings(None)`` reads ``config/sodbreak.toml``, which this repository holds. A
    test that read it would answer differently in a checkout than in a container, and the
    answer would change whenever somebody edited that file. Naming a path with no file
    behind it gives the defaults alone, because a missing configuration file is not an
    error.

    :param overrides: Values that beat both the file and the environment.
    :returns: The resolved settings.
    """
    return load_settings(NO_SUCH_CONFIG, **overrides)


def make_item(key: str = "SOD-1", *, labels: list[str] | None = None) -> WorkItem:
    """Build one leased work item.

    :param key: The Jira issue key.
    :param labels: The Jira labels. ``None`` carries none, so the item is cycle work.
    :returns: The item.
    """
    return WorkItem(
        key=key,
        summary="Add the missing logger",
        status=WorkItemStatus.LEASED,
        labels=list(labels or []),
    )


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


def make_errand(
    *,
    kind: WorkKind = WorkKind.OPS,
    key: str = "SOD-1",
    usd: float = 0.0,
    **overrides: Any,
) -> ErrandResult:
    """Build what a fake errand runner returns.

    :param kind: Which errand ran.
    :param key: The issue it ran for.
    :param usd: What it spent.
    :param overrides: Anything a test sets, such as ``questions`` or ``report_key``.
    :returns: The result.
    """
    return ErrandResult(
        kind=kind,
        issue_key=key,
        run_id="errand-20261228T120000-abc123",
        summary="read the queue page and reported what it holds",
        usage=Usage(requests=2, input_tokens=100, output_tokens=20, usd=usd),
        **overrides,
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


def make_target(target_id: str, *, maturity: int = 1) -> Target:
    """Build one target a requested score can run against.

    :param target_id: The target id.
    :param maturity: The project maturity at which it activates.
    :returns: The target.
    """
    return Target(
        id=target_id,
        title=f"The {target_id} target",
        description="Scores a fake tree.",
        maturity=maturity,
        rubric={1: "nothing", 2: "a little", 3: "some", 4: "most", 5: "all"},
    )


def make_assessment(target_id: str, *, level: int = 4) -> AssessmentResult:
    """Build what one council run hands back.

    :param target_id: The target it judged.
    :param level: The rubric level it settled on.
    :returns: The result.
    """
    return AssessmentResult(
        verdict=Verdict(target_id=target_id, council_id=f"standalone-{target_id}", level=level),
        pack=EvidencePack(target_id=target_id),
    )


def ask_score(
    records: MemoryRecordStore,
    target_id: str = EVERY_TARGET,
    *,
    by: str = "ada",
) -> ScoreRequest:
    """Queue one requested score the way the web process does.

    :param records: The record store the worker reads.
    :param target_id: The target to score, or the sweep sentinel.
    :param by: Who asked.
    :returns: The queued request.
    """
    return ScoreRequestQueue(records=records, project_id="sodbreak").ask(target_id, by=by)


def stored_score(records: MemoryRecordStore, target_id: str = EVERY_TARGET) -> ScoreRequest:
    """Read one score request back out of the store.

    :param records: The record store.
    :param target_id: The target the request names.
    :returns: The stored request.
    """
    found = ScoreRequestQueue(records=records, project_id="sodbreak").get(target_id)
    assert found is not None
    return found


class FakeAssessor:
    """Stand in for the assessor, and record which targets it was handed.

    A real assessor calls a model once per member per round. This one answers at level 4 and
    records the call, so a test can check what the worker asked for without spending
    anything.
    """

    def __init__(
        self,
        *,
        verdicts: dict[str, Verdict] | None = None,
        error: BaseException | None = None,
        watch: list[str] | None = None,
    ) -> None:
        """Hold the canned answers.

        :param verdicts: The stored verdict per target, which
            :meth:`~sodbreak.loop.stages.ScoringStage.exemptions` reads.
        :param error: Raise this instead of scoring.
        :param watch: A shared list that records the order of the idle poll's two jobs.
        """
        self.verdicts = dict(verdicts or {})
        self.error = error
        self.watch = watch
        self.calls: list[dict[str, Any]] = []

    def last_verdict(self, target_id: str) -> Verdict | None:
        """Return the stored verdict for one target.

        :param target_id: The target id.
        :returns: The verdict, or None when the test seeded none.
        """
        return self.verdicts.get(target_id)

    async def assess_many(
        self,
        targets: list[Target],
        root: Path,
        *,
        exemptions: dict[str, Exemption] | None = None,
    ) -> list[AssessmentResult]:
        """Score every target the worker handed over.

        :param targets: The targets under judgment.
        :param root: The tree the evidence comes from.
        :param exemptions: The approved exemptions, keyed by target id.
        :raises BaseException: The test scripted a refusal.
        :returns: One result per target.
        """
        self.calls.append(
            {
                "targets": [target.id for target in targets],
                "root": root,
                "exemptions": dict(exemptions or {}),
            }
        )
        if self.watch is not None:
            self.watch.append("score")
        if self.error is not None:
            raise self.error
        return [make_assessment(target.id) for target in targets]


def refuse_finish(*_args: Any, **_kwargs: Any) -> None:
    """Refuse to record how a score ended.

    :param _args: What the worker passed.
    :param _kwargs: What the worker passed.
    :raises ScoreRequestError: Always.
    """
    msg = "another writer changed the score of ALL"
    raise ScoreRequestError(msg)


def refuse_query(*_args: Any, **_kwargs: Any) -> None:
    """Refuse to read the status index.

    :param _args: What the queue passed.
    :param _kwargs: What the queue passed.
    :raises StorageError: Always.
    """
    msg = "dynamodb refused the query"
    raise StorageError(msg)


def use_assessor(monkeypatch: pytest.MonkeyPatch, assessor: FakeAssessor) -> None:
    """Make every worker build the fake assessor rather than a real one.

    The patch lands on the class rather than the instance, because :class:`ProjectWorker` is a
    slots dataclass and holds no room for a new attribute.

    :param monkeypatch: The pytest patcher.
    :param assessor: The fake to hand back.
    """
    monkeypatch.setattr(ProjectWorker, "_assessor", lambda _self: assessor)


class FakeQueue:
    """Stand in for the work queue, and record every status change."""

    def __init__(
        self,
        items: list[WorkItem | BaseException | None] | None = None,
        *,
        records: MemoryRecordStore | None = None,
    ) -> None:
        """Hold the items the loop will claim.

        :param items: One entry per poll. ``None`` means the poll claimed nothing, and an
            exception means the poll raised it, which is how a Jira that does not answer
            arrives. The list runs out and then every poll claims nothing.
        :param records: Where the worker writes its own heartbeat.
        """
        self.owner = "box-123"
        self.records = records if records is not None else MemoryRecordStore()
        # The real queue holds a Jira client, and `ProjectWorker.from_settings` reads it to build
        # the summary channel. None builds a channel that stores a week and posts nothing.
        self.client = None
        self.items: list[WorkItem | BaseException | None] = list(items or [])
        self.statuses: list[tuple[str, WorkItemStatus, bool, str | None]] = []
        self.renewals: list[str] = []
        self.renew_returns: WorkItem | None = make_item()
        self.jqls: list[str | None] = []
        self.held: dict[str, WorkItem] = {}
        self.errands: list[tuple[str, str, list[str]]] = []
        self.refreshes: list[str | None] = []
        self.claims: list[str] = []

    def refresh(self, jql: str | None = None) -> list[WorkItem]:
        """Record a refresh, and change nothing.

        :param jql: The query the worker passed.
        :returns: The held items.
        """
        self.refreshes.append(jql)
        return list(self.held.values())

    def claim(self, issue_key: str) -> WorkItem | None:
        """Take one held item by key, the way a pinned run does.

        :param issue_key: The Jira issue key.
        :returns: The item, or None when nothing is held under that key.
        """
        self.claims.append(issue_key)
        return self.held.get(issue_key)

    def stored(self, issue_key: str) -> tuple[WorkItem, int] | None:
        """Read one item the store already holds, with no Jira call.

        :param issue_key: The Jira issue key.
        :returns: The item and its version, or None when the store holds none.
        """
        found = self.held.get(issue_key)
        return None if found is None else (found, 1)

    def by_status(self, status: WorkItemStatus, *, limit: int | None = None) -> list[WorkItem]:
        """Read the held items carrying one status.

        :param status: The status.
        :param limit: Ignored.
        :returns: The items.
        """
        return [item for item in self.held.values() if item.status is status]

    def next_item(self, jql: str | None = None) -> WorkItem | None:
        """Claim the next item the test scripted.

        :param jql: The query the worker passed.
        :raises BaseException: The scripted entry is an exception.
        :returns: The item, or None.
        """
        self.jqls.append(jql)
        found = self.items.pop(0) if self.items else None
        if isinstance(found, BaseException):
            raise found
        return found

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

    def record_errand(
        self, issue_key: str, *, report_key: str = "", filed: list[str] | None = None
    ) -> WorkItem | None:
        """Record what one errand left behind.

        :param issue_key: The Jira issue key.
        :param report_key: The blob key of the report the run wrote.
        :param filed: The Jira issues the run filed.
        :returns: None. The worker ignores the return value.
        """
        self.errands.append((issue_key, report_key, list(filed or [])))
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
        targets: TargetRegistry | None = None,
        maturity: int = 1,
        root: Path | None = None,
        paused: bool = False,
        pauses: list[bool] | None = None,
        state_raises: StorageError | None = None,
    ) -> None:
        """Hold the canned answers.

        A ``BaseException`` entry rather than an ``Exception`` one lets a test script a
        ``KeyboardInterrupt``, which the worker must not swallow.

        :param results: One entry per call. An exception entry raises instead.
        :param delay: How long each run takes, so a test can watch the heartbeat.
        :param records: The record store the turn queue and the score queue read. ``None``
            means the worker runs nothing a person asked for, which is the shape every
            cycle test wants.
        :param turns: One entry per :meth:`continue_act` call.
        :param cycles: What :meth:`load_cycle` returns, keyed by cycle id.
        :param targets: The target library a requested score reads.
        :param maturity: What :meth:`project_state` reports, which is what a sweep scores.
        :param root: The tree a requested score judges.
        :param paused: Whether every :meth:`project_state` call reports a held queue.
        :param pauses: One answer per call, for a test that pauses and then resumes. The
            last entry repeats, so a short list does not run out mid loop.
        :param state_raises: What :meth:`project_state` raises, for the failed read path.
        """
        self.results = list(results or [make_result()])
        self.delay = delay
        self.records = records
        self.turns = list(turns or [make_result()])
        self.cycles = dict(cycles or {})
        self.calls: list[dict[str, Any]] = []
        self.said: list[dict[str, Any]] = []
        # The fields a requested score reads off the engine. The real engine carries all of
        # them, and the worker builds its assessor from them rather than from a context.
        self.settings = make_settings()
        self.registry = ModelRegistry(test_models={})
        self.targets = targets if targets is not None else TargetRegistry([])
        self.maturity = maturity
        self.root = Path("fake-root") if root is None else root
        self.blobs = None
        self.use_cache = True
        self.test_models = True
        self.concurrency = 2
        self.pauses = list(pauses) if pauses else [paused]
        self.state_raises = state_raises
        self.state_calls = 0

    def project_state(self) -> ProjectState:
        """Return the project record a sweep reads its maturity from.

        The loop reads this on every poll to test the queue switch, so the counter and the
        scripted answers both live here.

        :raises StorageError: :attr:`state_raises` holds one.
        :returns: The state.
        """
        self.state_calls += 1
        if self.state_raises is not None:
            raise self.state_raises
        paused = self.pauses[0] if len(self.pauses) == 1 else self.pauses.pop(0)
        return ProjectState(
            project_id=self.settings.project.id,
            maturity=self.maturity,
            queue_paused=paused,
        )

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


class FakeErrand:
    """Stand in for an ops or planning runner, and record what it was asked to run."""

    def __init__(self, answer: ErrandResult | BaseException | None = None) -> None:
        """Hold the canned answer.

        :param answer: What every call returns. An exception entry raises instead, which is
            the one case the real runners do not produce and the worker still has to survive.
        """
        self.answer = answer if answer is not None else make_errand()
        self.items: list[WorkItem] = []

    async def run(self, item: WorkItem) -> ErrandResult:
        """Return the canned answer.

        :param item: The claimed issue.
        :raises BaseException: The test scripted a failure.
        :returns: The result.
        """
        self.items.append(item)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


#: A worker that holds no errand context refuses a labelled issue, so a test of the branch
#: needs one. Nothing reaches it, because the factory the worker calls is patched, so the
#: cheapest object that is not ``None`` is the honest stand in for a real context here.
ERRAND_CONTEXT: Any = object()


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
) -> ProjectWorker:
    """Build a worker over the two fakes.

    :param queue: The fake queue.
    :param engine: The fake engine.
    :param overrides: Anything a test replaces.
    :returns: The worker.
    """
    # The real backoff schedule waits six minutes, so every test gets a schedule the same
    # length and no wait at all. A test that cares about the wait sets its own.
    options: dict[str, Any] = {
        "poll_seconds": 0.0,
        "heartbeat_seconds": 0.0,
        "backoff_seconds": (0.0, 0.0, 0.0, 0.0),
    }
    options.update(overrides)
    return ProjectWorker(queue=queue, engine=engine, **options)  # type: ignore[arg-type]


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


class TestAnErrandItem:
    """A claimed issue carrying a kind label runs an errand rather than a cycle.

    :meth:`~sodbreak.worker.runner.ProjectWorker.run_item` is the one branch, so these ask what the
    branch decides and nothing about what an errand does inside. Five properties carry the
    weight. An ops or planning item reaches the runner and never the engine. A cycle item
    still reaches the engine. A worker that runs no errand fails a labelled item rather than
    running a cycle for it, because a cycle would change files and open the pull request the
    label asked for none of. The three outcomes map onto the same three statuses a cycle
    uses, with no cycle id. And what the run left behind is recorded before the status.
    """

    def worker(
        self,
        queue: FakeQueue,
        engine: FakeEngine,
        errand: FakeErrand,
        monkeypatch: pytest.MonkeyPatch,
        **overrides: Any,
    ) -> ProjectWorker:
        """Build a worker whose errand factory answers with one fake runner.

        The factory is patched rather than the method, so the ``errands is None`` refusal in
        :meth:`~sodbreak.worker.runner.ProjectWorker._errand_for` stays under test.

        :param queue: The fake queue.
        :param engine: The fake engine.
        :param errand: The runner every kind resolves to.
        :param monkeypatch: The patcher.
        :param overrides: Anything the test replaces.
        :returns: The worker.
        """
        monkeypatch.setattr(runner_module, "errand_for", lambda _kind, _context: errand)
        return make_worker(queue, engine, errands=ERRAND_CONTEXT, **overrides)

    @pytest.mark.parametrize("label", [OPS_LABEL, TICKET_LABEL, REPORT_LABEL])
    async def test_a_labelled_item_reaches_the_runner_and_not_the_engine(
        self, label: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queue, engine, errand = FakeQueue(), FakeEngine(), FakeErrand()
        item = make_item(labels=[label])
        await self.worker(queue, engine, errand, monkeypatch).run_item(item)
        assert errand.items == [item]
        assert engine.calls == []

    async def test_an_unlabelled_item_still_reaches_the_engine(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A cycle is not an errand, so the factory answers with nothing for one."""
        queue, engine, errand = FakeQueue(), FakeEngine(), FakeErrand()
        monkeypatch.setattr(runner_module, "errand_for", lambda _kind, _context: None)
        worker = make_worker(queue, engine, errands=ERRAND_CONTEXT)
        await worker.run_item(make_item())
        assert errand.items == []
        assert engine.calls[0]["work_item"].key == "SOD-1"

    async def test_the_item_goes_running_before_the_errand_starts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queue, engine, errand = FakeQueue(), FakeEngine(), FakeErrand()
        worker = self.worker(queue, engine, errand, monkeypatch)
        await worker.run_item(make_item(labels=[OPS_LABEL]))
        assert queue.statuses[0] == ("SOD-1", WorkItemStatus.RUNNING, False, None)

    async def test_a_worker_that_runs_no_errand_fails_the_item(self) -> None:
        """A cycle for an ``sb:ops`` issue would open the pull request the label refused."""
        queue, engine = FakeQueue(), FakeEngine()
        result = await make_worker(queue, engine, errands=None).run_item(
            make_item(labels=[OPS_LABEL])
        )
        assert result is None
        assert queue.statuses == [("SOD-1", WorkItemStatus.FAILED, True, None)]
        assert engine.calls == []

    async def test_a_finished_errand_marks_the_item_done_and_releases_the_lease(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No cycle id reaches the item, because an errand ran no cycle."""
        queue, engine, errand = FakeQueue(), FakeEngine(), FakeErrand()
        worker = self.worker(queue, engine, errand, monkeypatch)
        await worker.run_item(make_item(labels=[OPS_LABEL]))
        assert queue.final("SOD-1") == ("SOD-1", WorkItemStatus.DONE, True, None)

    async def test_a_blocked_errand_keeps_the_lease(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A person has to answer before anything else happens on this issue."""
        queue, engine = FakeQueue(), FakeEngine()
        errand = FakeErrand(make_errand(questions=["q-1"]))
        worker = self.worker(queue, engine, errand, monkeypatch)
        await worker.run_item(make_item(labels=[OPS_LABEL]))
        assert queue.final("SOD-1") == ("SOD-1", WorkItemStatus.BLOCKED, False, None)

    async def test_an_errand_that_delivered_nothing_fails_the_item(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queue, engine = FakeQueue(), FakeEngine()
        errand = FakeErrand(make_errand(error="the model exceeded its token budget"))
        worker = self.worker(queue, engine, errand, monkeypatch)
        await worker.run_item(make_item(labels=[OPS_LABEL]))
        assert queue.final("SOD-1") == ("SOD-1", WorkItemStatus.FAILED, True, None)

    async def test_a_runner_that_raises_fails_the_item(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An errand reports its own failure, so a raise here is the worker's last guard."""
        queue, engine = FakeQueue(), FakeEngine()
        errand = FakeErrand(RuntimeError("the worktree is gone"))
        result = await self.worker(queue, engine, errand, monkeypatch).run_item(
            make_item(labels=[OPS_LABEL])
        )
        assert result is None
        assert queue.final("SOD-1") == ("SOD-1", WorkItemStatus.FAILED, True, None)

    async def test_the_report_key_is_recorded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        queue, engine = FakeQueue(), FakeEngine()
        errand = FakeErrand(make_errand(kind=WorkKind.REPORT, report_key="reports/SOD-1/e.md"))
        worker = self.worker(queue, engine, errand, monkeypatch)
        await worker.run_item(make_item(labels=[REPORT_LABEL]))
        assert queue.errands == [("SOD-1", "reports/SOD-1/e.md", [])]

    async def test_the_filed_issues_are_recorded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        queue, engine = FakeQueue(), FakeEngine()
        errand = FakeErrand(make_errand(kind=WorkKind.TICKET, filed=["SOD-2", "SOD-3"]))
        worker = self.worker(queue, engine, errand, monkeypatch)
        await worker.run_item(make_item(labels=[TICKET_LABEL]))
        assert queue.errands == [("SOD-1", "", ["SOD-2", "SOD-3"])]

    async def test_an_errand_that_left_nothing_writes_no_pointer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An ops errand leaves a comment and no record, so there is nothing to point at."""
        queue, engine, errand = FakeQueue(), FakeEngine(), FakeErrand()
        worker = self.worker(queue, engine, errand, monkeypatch)
        await worker.run_item(make_item(labels=[OPS_LABEL]))
        assert queue.errands == []

    async def test_the_pointer_lands_before_the_status(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A DONE item with no report key would send a reader after a report that is absent."""
        queue, engine = FakeQueue(), FakeEngine()
        errand = FakeErrand(make_errand(kind=WorkKind.REPORT, report_key="reports/SOD-1/e.md"))
        order: list[str] = []
        monkeypatch.setattr(queue, "record_errand", lambda *_a, **_k: order.append("record"))
        monkeypatch.setattr(queue, "set_status", lambda *_a, **_k: order.append("status"))
        worker = self.worker(queue, engine, errand, monkeypatch)
        await worker.run_item(make_item(labels=[REPORT_LABEL]))
        assert order == ["status", "record", "status"]

    async def test_every_note_is_logged_as_a_warning(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A run that delivered despite a fault is the one an operator has to read about."""
        queue, engine = FakeQueue(), FakeEngine()
        errand = FakeErrand(make_errand(notes=["SOD-2 got no causes link"]))
        worker = self.worker(queue, engine, errand, monkeypatch)
        with caplog.at_level(logging.WARNING):
            await worker.run_item(make_item(labels=[OPS_LABEL]))
        assert "SOD-2 got no causes link" in caplog.text


class TestTheErrandsInTheReport:
    """The loop counts an errand as a claim, and reports it apart from a cycle."""

    async def test_one_errand_lands_in_the_errand_list(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queue = FakeQueue([make_item(labels=[OPS_LABEL])])
        engine, errand = FakeEngine(), FakeErrand()
        monkeypatch.setattr(runner_module, "errand_for", lambda _kind, _context: errand)
        worker = make_worker(queue, engine, errands=ERRAND_CONTEXT)
        report = await worker.run(max_cycles=1)
        assert len(report.errands) == 1
        assert report.cycles == []

    async def test_an_errand_counts_against_the_cycle_cap(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--max-cycles 1`` means one claim, whatever the claimed issue turned out to be."""
        queue = FakeQueue([make_item(labels=[OPS_LABEL]), make_item("SOD-2", labels=[OPS_LABEL])])
        engine, errand = FakeEngine(), FakeErrand()
        monkeypatch.setattr(runner_module, "errand_for", lambda _kind, _context: errand)
        report = await make_worker(queue, engine, errands=ERRAND_CONTEXT).run(max_cycles=1)
        assert report.stop is WorkerStop.MAX_CYCLES
        assert len(errand.items) == 1

    def test_the_spend_adds_the_errands(self) -> None:
        """One number covers the run, so an errand that spent money has to reach it."""
        report = WorkerReport(
            cycles=[make_result(usd=0.25)],
            errands=[make_errand(usd=0.5)],
        )
        assert report.usd() == pytest.approx(0.75)

    def test_the_summary_names_the_errand_count(self) -> None:
        report = WorkerReport(errands=[make_errand()])
        assert "1 errands" in report.summary()

    def test_the_claims_count_both(self) -> None:
        report = WorkerReport(cycles=[make_result()], errands=[make_errand()])
        assert report.claims == 2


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

    async def test_a_failed_cycle_writes_a_failed_row_rather_than_a_cycle(self) -> None:
        """The week says the cycle failed, and the header counts no delivered cycle for it."""
        from sodbreak.models.work import NoteKind

        queue, engine, channel = self.build(status=CycleStatus.FAILED)
        await make_worker(queue, engine, summary=channel).run_item(make_item())
        weeks = channel.weeks("SOD-1")
        assert len(weeks) == 1
        assert [note.kind for note in weeks[0].notes] == [NoteKind.FAILED]
        assert weeks[0].cycle_notes() == []
        assert weeks[0].notes[0].headline == "Add the missing logger"

    async def test_a_failed_dry_run_writes_nothing(self) -> None:
        queue, engine, channel = self.build(status=CycleStatus.FAILED)
        await make_worker(queue, engine, summary=channel, dry_run=True).run_item(make_item())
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
        assert "ran a turn ask for web" in caplog.text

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


class TestThePausedQueue:
    """A person held the queue from the dashboard, and the worker claims nothing new.

    The switch lives on the project record, so the worker reads it rather than being told.
    Four properties carry the weight. No kind of pickup happens, a held worker still reads
    as live, a resumed queue runs again with no restart, and a store that cannot answer the
    question keeps working rather than halting on a fault.
    """

    async def test_a_paused_queue_claims_no_issue(self) -> None:
        queue, engine = FakeQueue([make_item()]), FakeEngine(paused=True)
        report = await make_worker(queue, engine).run(max_polls=2)
        assert report.cycles == []
        assert queue.jqls == []

    async def test_a_paused_queue_claims_no_turn(self) -> None:
        """A turn is a new agent run, so a held queue starts none of those either."""
        records = MemoryRecordStore()
        ask_turn(records)
        engine = FakeEngine(records=records, cycles={"cy-1": make_cycle()}, paused=True)
        report = await make_worker(FakeQueue(), engine).run(max_polls=2)
        assert report.turns == []
        assert ContinuationQueue(records=records).claim() is not None

    async def test_a_paused_queue_grooms_nothing(self) -> None:
        """The groom files Jira issues, which is new work leaving this project."""
        groom = FakeGroom()
        worker = make_worker(FakeQueue(), FakeEngine(paused=True), groom=groom)
        await worker.run(max_polls=2)
        assert groom.passes == []

    async def test_a_paused_poll_still_counts(self) -> None:
        """A held worker that reported no polls would read as a worker doing nothing."""
        report = await make_worker(FakeQueue(), FakeEngine(paused=True)).run(max_polls=3)
        assert (report.polls, report.idle_polls) == (3, 3)

    async def test_a_paused_worker_says_paused_rather_than_idle(self) -> None:
        """An empty queue and a held queue are different answers for a person reading a page."""
        records = SpyStore()
        queue = FakeQueue([make_item()], records=records)
        engine = FakeEngine(paused=True)
        worker = make_worker(queue, engine, poll_seconds=0.01, pulse_seconds=0.002)
        await worker.run(max_polls=4)
        assert any(beat.state is WorkerState.PAUSED for beat in written(records))

    async def test_stop_when_idle_names_the_pause(self) -> None:
        """A drain run that found a held queue drained nothing, and the report should say so."""
        queue, engine = FakeQueue([make_item()]), FakeEngine(paused=True)
        report = await make_worker(queue, engine).run(stop_when_idle=True)
        assert report.stop is WorkerStop.PAUSED
        assert report.cycles == []

    async def test_max_polls_still_bounds_a_paused_run(self) -> None:
        report = await make_worker(FakeQueue(), FakeEngine(paused=True)).run(max_polls=2)
        assert report.stop is WorkerStop.MAX_POLLS
        assert report.polls == 2

    async def test_a_paused_queue_waits_the_poll_interval(self) -> None:
        """Without the wait a held worker would read the project record as fast as it answers."""
        worker = make_worker(FakeQueue(), FakeEngine(paused=True), poll_seconds=0.01)
        loop = asyncio.get_running_loop()
        started = loop.time()
        await worker.run(max_polls=3)
        assert loop.time() - started >= 0.02

    async def test_a_resumed_queue_claims_again(self) -> None:
        """Resuming takes no restart. The next poll reads the switch and the work runs."""
        queue = FakeQueue([make_item()])
        engine = FakeEngine(pauses=[True, False])
        report = await make_worker(queue, engine).run(max_polls=2)
        assert [result.cycle.id for result in report.cycles] == ["cy-1"]

    async def test_a_resumed_worker_stops_saying_paused(self) -> None:
        """An empty queue after a resume would otherwise leave the page reading `paused`."""
        records = SpyStore()
        queue = FakeQueue(records=records)
        engine = FakeEngine(pauses=[True, False])
        worker = make_worker(queue, engine, poll_seconds=0.01, pulse_seconds=0.002)
        await worker.run(max_polls=4)
        states = [beat.state for beat in written(records)]
        held = states.index(WorkerState.PAUSED)
        assert WorkerState.IDLE in states[held:]

    async def test_a_store_that_cannot_answer_keeps_working(self) -> None:
        """Every queue lives in that store, so halting on the read would help nobody."""
        queue = FakeQueue([make_item()])
        engine = FakeEngine(state_raises=StorageError("dynamodb refused"))
        report = await make_worker(queue, engine).run(max_polls=1)
        assert [result.cycle.id for result in report.cycles] == ["cy-1"]

    async def test_a_failed_read_reaches_the_log(self, caplog: pytest.LogCaptureFixture) -> None:
        engine = FakeEngine(state_raises=StorageError("dynamodb refused"))
        with caplog.at_level("WARNING"):
            await make_worker(FakeQueue(), engine).run(max_polls=1)
        assert "could not read the queue switch" in caplog.text

    async def test_the_switch_is_read_once_per_poll(self) -> None:
        """A read per claim rather than per poll would multiply the store traffic."""
        engine = FakeEngine(paused=True)
        await make_worker(FakeQueue(), engine).run(max_polls=3)
        assert engine.state_calls == 3


def timed_out(what: str = "A Jira search for 'parent = \"IS-1\"'") -> JiraUnavailableError:
    """Build the error a Jira read timeout raises.

    The wording matches what the client composes, because the message reaches a heartbeat
    note and a person reads it off the page.

    :param what: What the call was doing.
    :returns: The error.
    """
    return JiraUnavailableError(
        f"{what} failed to reach https://example.atlassian.net: "
        "HTTPSConnectionPool(host='example.atlassian.net', port=443): "
        "Read timed out. (read timeout=75)"
    )


class TestAJiraThatDoesNotAnswer:
    """The queue poll is one Jira search, and a site that times out gets more tries.

    One read timeout used to end an unattended worker, which is the same bad trade the
    loop already rejects for one bad cycle. So the loop counts consecutive failures, waits
    the configured schedule between them, and gives up only after the schedule runs out.

    Five properties carry the weight. A blip costs a wait rather than the process. A poll
    that answers clears the count, so one outage is measured rather than a year of them.
    A waiting worker says so rather than reading as idle, because an empty queue and a
    queue nobody could read are different answers. A failure Jira answered on purpose, such
    as a refused credential, is not retried at all. And waiting returns to the top of the
    loop, so a person can still pause the queue while Jira is away.
    """

    async def test_one_timeout_does_not_end_the_run(self) -> None:
        queue = FakeQueue([timed_out(), make_item()])
        report = await make_worker(queue, FakeEngine()).run(max_polls=2)
        assert [result.cycle.id for result in report.cycles] == ["cy-1"]

    async def test_a_failed_poll_still_counts_as_a_poll(self) -> None:
        """The worker did ask the queue, and a page that reported no poll would mislead."""
        queue = FakeQueue([timed_out(), timed_out()])
        report = await make_worker(queue, FakeEngine()).run(max_polls=2)
        assert report.polls == 2

    async def test_a_failed_poll_is_not_an_idle_poll(self) -> None:
        """An idle poll means the queue was empty, which is a claim this worker cannot make."""
        queue = FakeQueue([timed_out(), timed_out()])
        report = await make_worker(queue, FakeEngine()).run(max_polls=2)
        assert report.idle_polls == 0

    async def test_the_whole_schedule_runs_before_the_worker_gives_up(self) -> None:
        """Four waits means five tries, so the fifth failure in a row is the fatal one."""
        queue = FakeQueue([timed_out()] * 5)
        with pytest.raises(JiraUnavailableError):
            await make_worker(queue, FakeEngine()).run()
        assert len(queue.jqls) == 5

    async def test_giving_up_carries_what_jira_said(self) -> None:
        """The exception reaches the process exit, and it is the only account an operator gets."""
        queue = FakeQueue([timed_out()] * 5)
        with pytest.raises(JiraUnavailableError, match="Read timed out"):
            await make_worker(queue, FakeEngine()).run()

    async def test_each_wait_comes_from_its_place_in_the_schedule(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The schedule is a list rather than a factor, so the third try waits the third entry."""
        waits: list[float] = []
        real_sleep = asyncio.sleep

        async def record(delay: float) -> None:
            waits.append(delay)
            await real_sleep(0)

        monkeypatch.setattr(runner_module.asyncio, "sleep", record)
        queue = FakeQueue([*[timed_out()] * 4, make_item()])
        worker = make_worker(queue, FakeEngine(), backoff_seconds=(30.0, 30.0, 90.0, 200.0))
        await worker.run(max_polls=5)
        assert [wait for wait in waits if wait] == [30.0, 30.0, 90.0, 200.0]

    async def test_the_worker_really_waits(self) -> None:
        """Without the wait a dead Jira would be polled as fast as it refuses."""
        queue = FakeQueue([timed_out(), timed_out(), make_item()])
        worker = make_worker(queue, FakeEngine(), backoff_seconds=(0.01, 0.04, 0.0, 0.0))
        loop = asyncio.get_running_loop()
        started = loop.time()
        await worker.run(max_polls=3)
        assert loop.time() - started >= 0.05

    async def test_a_poll_that_answers_clears_the_count(self) -> None:
        """A blip on a Monday must not count against one on a Friday."""
        scripted = [*[timed_out()] * 4, None, timed_out()]
        queue = FakeQueue(scripted)
        worker = make_worker(queue, FakeEngine())
        await worker.run(max_polls=6)
        assert worker.poll_failures == 1

    async def test_a_recovered_worker_gets_the_whole_schedule_again(self) -> None:
        """Otherwise a worker that saw four blips in a week would die on the fifth."""
        scripted = [*[timed_out()] * 4, None, *[timed_out()] * 4, make_item()]
        queue = FakeQueue(scripted)
        report = await make_worker(queue, FakeEngine()).run(max_polls=10)
        assert [result.cycle.id for result in report.cycles] == ["cy-1"]

    async def test_a_waiting_worker_says_waiting_rather_than_idle(self) -> None:
        """A green `idle` badge beside a Jira that answers nothing is the wrong answer."""
        records = SpyStore()
        queue = FakeQueue([timed_out(), make_item()], records=records)
        worker = make_worker(queue, FakeEngine(), pulse_seconds=0.002)
        await worker.run(max_polls=2)
        assert any(beat.state is WorkerState.WAITING for beat in written(records))

    async def test_the_note_names_the_try_and_what_jira_said(self) -> None:
        """The note is what a person reads off the page during the outage."""
        records = SpyStore()
        queue = FakeQueue([timed_out(), timed_out()], records=records)
        worker = make_worker(queue, FakeEngine(), pulse_seconds=0.002)
        await worker.run(max_polls=2)
        notes = [beat.note for beat in written(records) if beat.note]
        assert any("try 2 of 4" in note and "Read timed out" in note for note in notes)

    async def test_the_note_survives_the_next_beat_on_the_timer(self) -> None:
        """The pulse writes on its own clock and must not erase what the loop recorded."""
        records = SpyStore()
        queue = FakeQueue([timed_out(), make_item()], records=records)
        worker = make_worker(
            queue,
            FakeEngine(),
            backoff_seconds=(0.05, 0.0, 0.0, 0.0),
            pulse_seconds=0.002,
        )
        await worker.run(max_polls=2)
        waiting = [beat for beat in written(records) if beat.state is WorkerState.WAITING]
        assert len(waiting) > 1
        assert all(beat.note for beat in waiting)

    async def test_a_recovered_worker_stops_saying_waiting(self) -> None:
        """An empty queue after a recovery would otherwise leave the page reading `waiting`."""
        records = SpyStore()
        queue = FakeQueue([timed_out(), None, None], records=records)
        worker = make_worker(queue, FakeEngine(), poll_seconds=0.002, pulse_seconds=0.002)
        await worker.run(max_polls=3)
        states = [beat.state for beat in written(records)]
        held = states.index(WorkerState.WAITING)
        assert WorkerState.IDLE in states[held:]

    async def test_a_recovered_worker_drops_the_note(self) -> None:
        """A note that outlived the thing it described would report a fault that is gone."""
        records = SpyStore()
        queue = FakeQueue([timed_out(), None, None], records=records)
        worker = make_worker(queue, FakeEngine(), poll_seconds=0.002, pulse_seconds=0.002)
        await worker.run(max_polls=3)
        idle = [beat for beat in written(records) if beat.state is WorkerState.IDLE]
        assert idle
        assert all(beat.note is None for beat in idle)

    async def test_a_refused_credential_is_not_retried(self) -> None:
        """Jira answered that one, and the answer will not change without a setting change."""
        queue = FakeQueue([JiraAuthError("sodbreak sent the wrong scheme")])
        with pytest.raises(JiraAuthError):
            await make_worker(queue, FakeEngine()).run()
        assert len(queue.jqls) == 1

    async def test_a_rejected_query_is_not_retried(self) -> None:
        """A 400 on the JQL is a configuration fault, and six minutes of waiting hides it."""
        queue = FakeQueue([JiraError("A Jira search failed with HTTP 400: bad JQL")])
        with pytest.raises(JiraError):
            await make_worker(queue, FakeEngine()).run()
        assert len(queue.jqls) == 1

    async def test_an_empty_schedule_ends_the_run_at_once(self) -> None:
        """The setting is also the off switch, and off is what the loop did before."""
        queue = FakeQueue([timed_out(), make_item()])
        with pytest.raises(JiraUnavailableError):
            await make_worker(queue, FakeEngine(), backoff_seconds=()).run()
        assert len(queue.jqls) == 1

    async def test_max_polls_still_bounds_a_waiting_run(self) -> None:
        """A bounded run has to end on its bound rather than on the backoff schedule."""
        queue = FakeQueue([timed_out(), timed_out(), timed_out()])
        report = await make_worker(queue, FakeEngine()).run(max_polls=2)
        assert report.stop is WorkerStop.MAX_POLLS
        assert report.polls == 2

    async def test_stop_when_idle_does_not_read_a_failed_poll_as_idle(self) -> None:
        """A drain run cannot call the queue empty on a search that never answered."""
        queue = FakeQueue([timed_out(), make_item()])
        report = await make_worker(queue, FakeEngine()).run(stop_when_idle=True)
        assert [result.cycle.id for result in report.cycles] == ["cy-1"]

    async def test_a_person_can_pause_the_queue_while_jira_is_away(self) -> None:
        """Waiting returns to the top of the loop, so the switch gets another look."""
        queue = FakeQueue([timed_out(), make_item()])
        engine = FakeEngine(pauses=[False, True])
        report = await make_worker(queue, engine).run(max_polls=2)
        assert report.cycles == []
        assert engine.state_calls == 2

    async def test_a_requested_turn_still_runs_while_jira_is_away(self) -> None:
        """A turn serves a person who is waiting on a page, and it reads the store not Jira."""
        records = MemoryRecordStore()
        ask_turn(records)
        queue = FakeQueue([timed_out(), timed_out()], records=records)
        engine = FakeEngine(
            records=records,
            cycles={"cy-1": make_cycle()},
            turns=[make_turn()],
        )
        report = await make_worker(queue, engine).run(max_polls=2)
        assert len(report.turns) == 1

    async def test_the_wait_reaches_the_log(self, caplog: pytest.LogCaptureFixture) -> None:
        queue = FakeQueue([timed_out(), make_item()])
        with caplog.at_level("WARNING"):
            await make_worker(queue, FakeEngine()).run(max_polls=2)
        assert "did not answer the queue poll, try 1 of 4" in caplog.text

    async def test_giving_up_reaches_the_log(self, caplog: pytest.LogCaptureFixture) -> None:
        queue = FakeQueue([timed_out()] * 5)
        with caplog.at_level("ERROR"), pytest.raises(JiraUnavailableError):
            await make_worker(queue, FakeEngine()).run()
        assert "5 times in a row" in caplog.text

    async def test_the_recovery_reaches_the_log(self, caplog: pytest.LogCaptureFixture) -> None:
        """An operator reading the log afterwards needs the outage to have an end as well."""
        queue = FakeQueue([timed_out(), make_item()])
        with caplog.at_level("INFO"):
            await make_worker(queue, FakeEngine()).run(max_polls=2)
        assert "answered the queue poll again" in caplog.text

    async def test_the_last_heartbeat_names_the_jira_failure(self) -> None:
        """A worker that died writes one last record, and that record is the whole diagnosis."""
        records = SpyStore()
        queue = FakeQueue([timed_out()] * 5, records=records)
        worker = make_worker(queue, FakeEngine(), pulse_seconds=0.002)
        with pytest.raises(JiraUnavailableError):
            await worker.run()
        last = written(records)[-1]
        assert last.state is WorkerState.STOPPED
        assert last.note is not None
        assert "JiraUnavailableError" in last.note


class FakeGroom:
    """Stand in for the framework issue channel.

    :ivar passes: One entry per call, holding whether the caller asked for a dry run.
    :ivar raises: What the pass raises, or ``None`` to report instead.
    """

    def __init__(
        self,
        raises: Exception | None = None,
        *,
        report: GroomReport | None = None,
        watch: list[str] | None = None,
    ) -> None:
        """Build the fake.

        :param raises: What every pass raises.
        :param report: What every pass returns. The default names one failing target.
        :param watch: A shared list that records the order of the idle poll's two jobs.
        """
        self.passes: list[bool] = []
        self.raises = raises
        self.watch = watch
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
        if self.watch is not None:
            self.watch.append("groom")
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


class TestARequestedScore:
    """A person pressed a button on the targets page, and the worker runs the councils.

    A council run spends real money, so three properties carry the weight. The worker scores
    what the request names and nothing else, a request that scores nothing records why, and a
    refusal fails that one request rather than the worker.
    """

    @staticmethod
    def build(**overrides: Any) -> tuple[FakeQueue, FakeEngine, MemoryRecordStore]:
        """Build a queue, an engine, and the store they share.

        The library holds three targets at three maturity values, so an active set has
        something to leave out.

        :param overrides: Anything a test replaces on the engine, such as ``maturity``.
        :returns: The queue, the engine, and the record store.
        """
        records = MemoryRecordStore()
        options: dict[str, Any] = {
            "records": records,
            "targets": TargetRegistry(
                [
                    make_target("demo-one"),
                    make_target("demo-two", maturity=2),
                    make_target("demo-five", maturity=5),
                ]
            ),
            "maturity": 2,
        }
        options.update(overrides)
        return FakeQueue(), FakeEngine(**options), records

    async def test_a_sweep_scores_every_active_target(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queue, engine, records = self.build()
        assessor = FakeAssessor()
        use_assessor(monkeypatch, assessor)
        scored = await make_worker(queue, engine).run_score(ask_score(records))
        assert assessor.calls[0]["targets"] == ["demo-one", "demo-two"]
        assert scored == 2

    async def test_a_sweep_reads_the_maturity_when_it_runs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A goal raised between the ask and the claim widens the sweep rather than stranding it."""
        queue, engine, records = self.build(maturity=5)
        assessor = FakeAssessor()
        use_assessor(monkeypatch, assessor)
        await make_worker(queue, engine).run_score(ask_score(records))
        assert assessor.calls[0]["targets"] == ["demo-five", "demo-one", "demo-two"]

    async def test_one_target_scores_that_target_alone(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A person who doubts one target pays for one council, not for the whole registry."""
        queue, engine, records = self.build()
        assessor = FakeAssessor()
        use_assessor(monkeypatch, assessor)
        await make_worker(queue, engine).run_score(ask_score(records, "demo-two"))
        assert assessor.calls[0]["targets"] == ["demo-two"]

    async def test_an_inactive_target_still_scores(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The detail page offers the button on every target, so the worker honours every one."""
        queue, engine, records = self.build()
        assessor = FakeAssessor()
        use_assessor(monkeypatch, assessor)
        await make_worker(queue, engine).run_score(ask_score(records, "demo-five"))
        assert assessor.calls[0]["targets"] == ["demo-five"]

    async def test_the_councils_read_the_tree_the_worker_holds(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A requested score judges what is there. It makes no worktree and no branch."""
        queue, engine, records = self.build(root=tmp_path)
        assessor = FakeAssessor()
        use_assessor(monkeypatch, assessor)
        await make_worker(queue, engine).run_score(ask_score(records))
        assert assessor.calls[0]["root"] == tmp_path

    async def test_an_approved_exemption_reaches_the_council(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An exemption lives on the stored verdict, so a requested score has to read it."""
        queue, engine, records = self.build()
        exemption = Exemption(reason="the vendor ships no fix", approved_by="ada")
        verdict = Verdict(target_id="demo-two", council_id="c-1", level=2, exemption=exemption)
        assessor = FakeAssessor(verdicts={"demo-two": verdict})
        use_assessor(monkeypatch, assessor)
        await make_worker(queue, engine).run_score(ask_score(records))
        assert assessor.calls[0]["exemptions"] == {"demo-two": exemption}

    async def test_a_finished_score_reads_done_and_counts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queue, engine, records = self.build()
        use_assessor(monkeypatch, FakeAssessor())
        await make_worker(queue, engine).run_score(ask_score(records))
        found = stored_score(records)
        assert found.status is ScoreRequestStatus.DONE
        assert found.scored == 2
        assert found.error is None

    async def test_an_unknown_target_records_a_reason(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A target can leave the library between the ask and the claim."""
        queue, engine, records = self.build()
        assessor = FakeAssessor()
        use_assessor(monkeypatch, assessor)
        scored = await make_worker(queue, engine).run_score(ask_score(records, "demo-gone"))
        found = stored_score(records, "demo-gone")
        assert scored == 0
        assert found.status is ScoreRequestStatus.FAILED
        assert "no target 'demo-gone' is loaded" in (found.error or "")
        assert assessor.calls == []

    async def test_a_sweep_with_no_active_target_records_a_reason(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Maturity 1 over a library that starts at 5 activates nothing, which is not a fault."""
        queue, engine, records = self.build(
            targets=TargetRegistry([make_target("demo-five", maturity=5)]),
            maturity=1,
        )
        assessor = FakeAssessor()
        use_assessor(monkeypatch, assessor)
        await make_worker(queue, engine).run_score(ask_score(records))
        assert "maturity 1 activates no target" in (stored_score(records).error or "")
        assert assessor.calls == []

    async def test_a_refused_council_records_the_reason(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queue, engine, records = self.build()
        use_assessor(monkeypatch, FakeAssessor(error=RuntimeError("the model refused")))
        scored = await make_worker(queue, engine).run_score(ask_score(records))
        found = stored_score(records)
        assert scored == 0
        assert found.status is ScoreRequestStatus.FAILED
        assert "the model refused" in (found.error or "")

    async def test_a_lost_record_never_raises(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The councils have already run by then, and the verdicts are already written."""
        queue, engine, records = self.build()
        use_assessor(monkeypatch, FakeAssessor())
        monkeypatch.setattr(ScoreRequestQueue, "finish", refuse_finish)
        with caplog.at_level("WARNING"):
            assert await make_worker(queue, engine).run_score(ask_score(records)) == 2
        assert "could not record its end" in caplog.text

    async def test_the_run_reaches_the_log(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An operator reading the worker log wants to know whose request spent the money."""
        queue, engine, records = self.build()
        use_assessor(monkeypatch, FakeAssessor())
        with caplog.at_level("INFO"):
            await make_worker(queue, engine).run_score(ask_score(records, by="ada"))
        assert "the score ada asked for ran 2 councils" in caplog.text
        assert "demo-one=4" in caplog.text

    async def test_an_idle_poll_claims_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
        queue, engine, records = self.build()
        assessor = FakeAssessor()
        use_assessor(monkeypatch, assessor)
        ask_score(records, "demo-two")
        await make_worker(queue, engine).run(max_polls=1)
        assert assessor.calls[0]["targets"] == ["demo-two"]
        assert stored_score(records, "demo-two").status is ScoreRequestStatus.DONE

    async def test_the_score_runs_before_the_groom(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The groom reads the verdicts the score wrote, so a new failure is filed this poll."""
        watch: list[str] = []
        queue, engine, records = self.build()
        use_assessor(monkeypatch, FakeAssessor(watch=watch))
        ask_score(records)
        worker = make_worker(queue, engine, groom=FakeGroom(watch=watch))
        await worker.run(max_polls=1)
        assert watch == ["score", "groom"]

    async def test_a_claimed_poll_runs_no_score(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A council on a busy queue would delay the work a person actually filed."""
        queue, engine, records = self.build()
        queue.items = [make_item()]
        assessor = FakeAssessor()
        use_assessor(monkeypatch, assessor)
        ask_score(records)
        await make_worker(queue, engine).run(max_polls=1)
        assert assessor.calls == []
        assert stored_score(records).status is ScoreRequestStatus.QUEUED

    async def test_a_score_is_not_a_cycle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """It runs no stage and leases no issue, so neither the report nor Jira hears of it."""
        queue, engine, records = self.build()
        use_assessor(monkeypatch, FakeAssessor())
        ask_score(records)
        report = await make_worker(queue, engine).run(max_polls=1)
        assert report.cycles == []
        assert queue.statuses == []

    async def test_a_refused_council_never_stops_the_worker(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A council sodbreak cannot run must not stop it from claiming the next issue."""
        queue, engine, records = self.build()
        queue.items = [None, make_item()]
        use_assessor(monkeypatch, FakeAssessor(error=RuntimeError("the model refused")))
        ask_score(records)
        with caplog.at_level("ERROR"):
            report = await make_worker(queue, engine).run(max_polls=2)
        assert report.stop is WorkerStop.MAX_POLLS
        assert len(report.cycles) == 1
        assert "the requested score of ALL raised" in caplog.text

    def test_a_worker_with_no_store_runs_no_score(self) -> None:
        """Both sides of a requested score need a durable record, so neither half exists."""
        worker = make_worker(FakeQueue(), FakeEngine())
        assert worker.scores is None

    async def test_an_unreadable_queue_claims_nothing(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A store fault on the read must not stop the worker from grooming or polling."""
        queue, engine, records = self.build()
        ask_score(records)
        monkeypatch.setattr(ScoreRequestQueue, "waiting", refuse_query)
        groom = FakeGroom()
        with caplog.at_level("ERROR"):
            report = await make_worker(queue, engine, groom=groom).run(max_polls=1)
        assert report.idle_polls == 1
        assert groom.passes == [False]
        assert "the score queue could not be read" in caplog.text


class TestTheAssessorOneScoreRuns:
    """A requested score belongs to no cycle, so it builds its own assessor."""

    @staticmethod
    def build(settings: Settings, root: Path) -> ProjectWorker:
        """Build a worker over a real engine.

        :param settings: The resolved settings.
        :param root: The tree the assessor would read.
        :returns: The worker.
        """
        return ProjectWorker.from_settings(
            settings,
            queue=FakeQueue(),  # type: ignore[arg-type]
            registry=ModelRegistry(test_models={}),
            targets=TargetRegistry([]),
            root=root,
        )

    def test_it_runs_under_no_cycle(self, settings: Settings, tmp_path: Path) -> None:
        """An invented cycle id would put a row on the cycles page for work that ran no stage."""
        assert self.build(settings, tmp_path)._assessor().cycle_id == ""

    def test_it_reads_the_project_and_the_pass_level(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        settings.project.id = "demo"
        settings.project.pass_level = 3
        assessor = self.build(settings, tmp_path)._assessor()
        assert (assessor.project_id, assessor.pass_level) == ("demo", 3)

    def test_it_keeps_the_verdict_cache(self, settings: Settings, tmp_path: Path) -> None:
        """A hit means the evidence, the personas, the models and the shape are all unchanged."""
        assert self.build(settings, tmp_path)._assessor().use_cache is True


class TestBuildingFromSettings:
    """``from_settings`` is the one place the worker reads configuration."""

    def test_the_poll_interval_and_the_heartbeat_come_from_the_settings(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        settings.worker.poll_seconds = 12.0
        settings.jira.lease_seconds = 600
        settings.worker.heartbeat_fraction = 0.25
        worker = ProjectWorker.from_settings(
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

    def test_the_backoff_schedule_comes_from_the_settings(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        """A tuple rather than the list, because nothing in the loop may edit the schedule."""
        settings.worker.jira_backoff_seconds = [1.0, 2.0]
        worker = ProjectWorker.from_settings(
            settings,
            queue=FakeQueue(),  # type: ignore[arg-type]
            registry=ModelRegistry(test_models={}),
            targets=TargetRegistry([]),
            root=tmp_path,
        )
        assert worker.backoff_seconds == (1.0, 2.0)

    def test_the_engine_carries_the_tree_and_the_library(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        targets = TargetRegistry([])
        worker = ProjectWorker.from_settings(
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
        worker = ProjectWorker.from_settings(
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
        worker = ProjectWorker.from_settings(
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
        worker = ProjectWorker.from_settings(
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


class TestTheAskKinds:
    """The worker dispatches on what a person asked for."""

    @staticmethod
    def build(**overrides: Any) -> tuple[FakeQueue, FakeEngine, MemoryRecordStore]:
        records = MemoryRecordStore()
        options: dict[str, Any] = {
            "records": records,
            "cycles": {"cy-1": make_cycle()},
            "turns": [make_turn()],
        }
        options.update(overrides)
        return FakeQueue(), FakeEngine(**options), records

    @staticmethod
    def ask(records: MemoryRecordStore, kind: Any, message: str = "do the thing") -> Continuation:
        from sodbreak.models.cycle import AskKind

        pk, sk = cycle_key("cy-1")
        records.put(Record(pk=pk, sk=sk, kind=RecordKind.CYCLE, data={}))
        return ContinuationQueue(records=records).ask("cy-1", message, kind=AskKind(kind))

    @staticmethod
    def stored(records: MemoryRecordStore) -> Continuation:
        return ContinuationQueue(records=records).for_cycle("cy-1")[0]

    async def test_a_pr_ask_wraps_the_message(self) -> None:
        queue, engine, records = self.build()
        await make_worker(queue, engine).run_turn(self.ask(records, "pr", "finish it"))
        instruction = engine.said[0]["instruction"]
        assert "finish it" in instruction
        assert "pull request" in instruction

    async def test_a_pr_ask_fails_without_a_pull_request(self) -> None:
        queue, engine, records = self.build()
        await make_worker(queue, engine).run_turn(self.ask(records, "pr"))
        found = self.stored(records)
        assert found.status is ContinuationStatus.FAILED
        assert found.error is not None
        assert "no pull request" in found.error

    async def test_a_pr_ask_succeeds_with_one(self) -> None:
        turn = make_turn()
        turn.cycle.pull_request_url = "https://example.invalid/pr/1"
        queue, engine, records = self.build(turns=[turn])
        await make_worker(queue, engine).run_turn(self.ask(records, "pr"))
        assert self.stored(records).status is ContinuationStatus.DONE

    @staticmethod
    def rebase_fake(monkeypatch: pytest.MonkeyPatch, result: Any) -> list[tuple[Any, Any]]:
        """Replace the rebase run with one that answers a canned result.

        :param monkeypatch: The pytest patcher.
        :param result: What the run returns.
        :returns: The ``(cycle, item)`` pairs the run was asked for.
        """
        calls: list[tuple[Any, Any]] = []

        class FakeRun:
            async def run(self, cycle: Any, item: Any) -> Any:
                calls.append((cycle, item))
                return result

        monkeypatch.setattr(ProjectWorker, "rebase_run", lambda _self: FakeRun())
        return calls

    async def test_a_rebase_ask_runs_the_rebase_and_records_the_summary(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from sodbreak.loop.rebase import RebaseResult

        calls = self.rebase_fake(monkeypatch, RebaseResult(run_id="r-1", rebased=True, pushed=True))
        queue, engine, records = self.build()
        queue.held["SOD-1"] = make_item()
        await make_worker(queue, engine).run_turn(self.ask(records, "rebase"))
        found = self.stored(records)
        assert found.status is ContinuationStatus.DONE
        assert found.result_text == "rebased with no conflict, and pushed"
        assert calls[0][1] is queue.held["SOD-1"]
        assert engine.said == []

    async def test_an_abandoned_rebase_records_the_reason(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from sodbreak.loop.rebase import RebaseResult

        self.rebase_fake(monkeypatch, RebaseResult(run_id="r-1", error="markers remain"))
        queue, engine, records = self.build()
        await make_worker(queue, engine).run_turn(self.ask(records, "rebase"))
        found = self.stored(records)
        assert found.status is ContinuationStatus.FAILED
        assert found.error == "markers remain"

    async def test_a_rebase_that_raises_does_not_stop_the_worker(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Exploding:
            async def run(self, cycle: Any, item: Any) -> Any:
                raise RuntimeError("the mirror is gone")

        monkeypatch.setattr(ProjectWorker, "rebase_run", lambda _self: Exploding())
        queue, engine, records = self.build()
        worker = make_worker(queue, engine)
        await worker.run_turn(self.ask(records, "rebase"))
        assert "RuntimeError" in (self.stored(records).error or "")
        assert worker.state is WorkerState.IDLE

    def test_the_real_run_asks_the_rebaser_model(self) -> None:
        from sodbreak.act.rebase import ConflictResolver

        queue, engine, _ = self.build()
        run = make_worker(queue, engine, dry_run=True).rebase_run()
        assert isinstance(run.resolver, ConflictResolver)
        assert run.dry_run is True
        assert run.engine is engine

    @pytest.fixture
    def runners(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
        """Replace both errand runners with fakes that record what they were asked.

        :param monkeypatch: The pytest patcher.
        :returns: The calls, keyed by runner name, and the answer under ``answer``.
        """
        calls: dict[str, Any] = {
            "ops": [],
            "planning": [],
            "answer": make_errand(report_key="reports/SOD-1/run.md", filed=["SOD-9"]),
        }

        class FakeOps:
            def __init__(self, context: Any) -> None:
                self.context = context

            async def run(self, item: WorkItem, *, instruction: str = "") -> ErrandResult:
                calls["ops"].append((item.key, instruction))
                return calls["answer"]

        class FakePlanning:
            def __init__(self, context: Any, kind: WorkKind = WorkKind.REPORT) -> None:
                self.context = context
                self.kind = kind

            async def run(self, item: WorkItem, *, instruction: str = "") -> ErrandResult:
                calls["planning"].append((item.key, instruction, self.kind))
                return calls["answer"]

        monkeypatch.setattr(runner_module, "OpsRun", FakeOps)
        monkeypatch.setattr(runner_module, "PlanningRun", FakePlanning)
        return calls

    async def test_an_ops_ask_runs_the_ops_errand_with_the_message(
        self, runners: dict[str, Any]
    ) -> None:
        queue, engine, records = self.build()
        queue.held["SOD-1"] = make_item()
        worker = make_worker(queue, engine, errands=ERRAND_CONTEXT)
        await worker.run_turn(self.ask(records, "ops", "check the queue"))
        assert runners["ops"] == [("SOD-1", "check the queue")]
        assert engine.said == []

    async def test_a_report_and_a_tickets_ask_pick_the_planning_kind(
        self, runners: dict[str, Any]
    ) -> None:
        queue, engine, records = self.build()
        queue.held["SOD-1"] = make_item()
        worker = make_worker(queue, engine, errands=ERRAND_CONTEXT)
        await worker.run_turn(self.ask(records, "report", "write it up"))
        await worker.run_turn(self.ask(records, "tickets", "file them"))
        kinds = [call[2] for call in runners["planning"]]
        assert kinds == [WorkKind.REPORT, WorkKind.TICKET]

    async def test_what_the_errand_delivered_lands_on_the_ask(
        self, runners: dict[str, Any]
    ) -> None:
        queue, engine, records = self.build()
        queue.held["SOD-1"] = make_item()
        worker = make_worker(queue, engine, errands=ERRAND_CONTEXT)
        await worker.run_turn(self.ask(records, "report"))
        found = self.stored(records)
        assert found.status is ContinuationStatus.DONE
        assert found.result_key == "reports/SOD-1/run.md"
        assert found.filed_issue_keys == ["SOD-9"]
        assert found.result_text == "read the queue page and reported what it holds"

    async def test_a_failed_errand_records_its_error(self, runners: dict[str, Any]) -> None:
        runners["answer"] = make_errand(error="the model refused")
        queue, engine, records = self.build()
        queue.held["SOD-1"] = make_item()
        worker = make_worker(queue, engine, errands=ERRAND_CONTEXT)
        await worker.run_turn(self.ask(records, "ops"))
        found = self.stored(records)
        assert found.status is ContinuationStatus.FAILED
        assert found.error == "the model refused"

    async def test_a_worker_with_no_errand_context_refuses(self) -> None:
        queue, engine, records = self.build()
        queue.held["SOD-1"] = make_item()
        await make_worker(queue, engine, errands=None).run_turn(self.ask(records, "ops"))
        assert "runs no errand" in (self.stored(records).error or "")

    async def test_a_cycle_with_no_stored_issue_refuses(self, runners: dict[str, Any]) -> None:
        queue, engine, records = self.build()
        await make_worker(queue, engine, errands=ERRAND_CONTEXT).run_turn(
            self.ask(records, "report")
        )
        assert "no stored issue" in (self.stored(records).error or "")
        assert runners["planning"] == []

    async def test_an_errand_that_raises_does_not_stop_the_worker(
        self, runners: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Exploding:
            def __init__(self, context: Any) -> None:
                pass

            async def run(self, item: WorkItem, *, instruction: str = "") -> ErrandResult:
                raise RuntimeError("the sandbox is gone")

        monkeypatch.setattr(runner_module, "OpsRun", Exploding)
        queue, engine, records = self.build()
        queue.held["SOD-1"] = make_item()
        worker = make_worker(queue, engine, errands=ERRAND_CONTEXT)
        await worker.run_turn(self.ask(records, "ops"))
        assert "RuntimeError" in (self.stored(records).error or "")
        assert worker.state is WorkerState.IDLE


class TestTheSummaryRows:
    """The worker adds the other rows of the weekly comment beside the delivered cycles."""

    @staticmethod
    def build(**overrides: Any) -> tuple[FakeQueue, FakeEngine, SummaryChannel, MemoryRecordStore]:
        records = MemoryRecordStore()
        queue = FakeQueue(records=records)
        options: dict[str, Any] = {
            "records": records,
            "cycles": {"cy-1": make_cycle()},
            "turns": [make_turn()],
        }
        options.update(overrides)
        return queue, FakeEngine(**options), SummaryChannel(records=records), records

    async def test_a_rejection_lands_when_the_rerun_starts(self) -> None:
        """The web process holds no Jira client, so the worker writes the row."""
        from sodbreak.loop.rejections import rejection_record
        from sodbreak.models.project import Rejection
        from sodbreak.models.work import NoteKind

        queue, engine, channel, records = self.build()
        records.put(
            rejection_record(
                Rejection(
                    issue_key="SOD-1",
                    cycle_id="cy-0",
                    note="wrong file\nmore",
                    by="you@example.com",
                    at=dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.UTC),
                )
            )
        )
        item = make_item().model_copy(update={"discard_commits": True})
        await make_worker(queue, engine, summary=channel).run_item(item)
        kinds = [note.kind for week in channel.weeks("SOD-1") for note in week.notes]
        assert NoteKind.REJECTED in kinds
        rejected = next(
            note
            for week in channel.weeks("SOD-1")
            for note in week.notes
            if note.kind is NoteKind.REJECTED
        )
        assert rejected.author == "you@example.com"
        assert rejected.reason == "wrong file"
        assert rejected.cycle_id == "cy-0"

    async def test_an_item_with_no_discard_reads_no_rejection(self) -> None:
        from sodbreak.loop.rejections import rejection_record
        from sodbreak.models.project import Rejection
        from sodbreak.models.work import NoteKind

        queue, engine, channel, records = self.build()
        records.put(
            rejection_record(
                Rejection(
                    issue_key="SOD-1",
                    cycle_id="cy-0",
                    note="x",
                    by="a@b.c",
                    at=dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.UTC),
                )
            )
        )
        await make_worker(queue, engine, summary=channel).run_item(make_item())
        kinds = [note.kind for week in channel.weeks("SOD-1") for note in week.notes]
        assert NoteKind.REJECTED not in kinds

    async def test_a_turn_adds_an_ask_row_with_one_bar(self) -> None:
        from sodbreak.models.work import NoteKind

        queue, engine, channel, records = self.build()
        ask = ask_turn(records, message="fix the lint error\nand the test")
        await make_worker(queue, engine, summary=channel).run_turn(ask)
        notes = [note for week in channel.weeks("SOD-1") for note in week.notes]
        assert [note.kind for note in notes] == [NoteKind.ASK]
        assert notes[0].ask_kind == "turn"
        assert notes[0].headline == "fix the lint error"
        assert notes[0].author == "web"
        assert len(notes[0].stage_bars) == 1
        assert notes[0].stage_bars[0].stage == "ask-turn"

    async def test_a_failed_turn_records_its_reason_on_the_row(self) -> None:
        queue, engine, channel, records = self.build(
            turns=[make_turn(status=StageStatus.FAILED, error="the agent gave up")]
        )
        await make_worker(queue, engine, summary=channel).run_turn(ask_turn(records))
        notes = [note for week in channel.weeks("SOD-1") for note in week.notes]
        assert notes[0].reason == "the agent gave up"

    async def test_a_turn_on_a_cycle_with_no_issue_adds_no_row(self) -> None:
        cycle = make_cycle().model_copy(update={"work_item_key": None})
        queue, engine, channel, records = self.build(cycles={"cy-1": cycle})
        await make_worker(queue, engine, summary=channel).run_turn(ask_turn(records))
        assert channel.weeks("SOD-1") == []

    async def test_a_rebase_adds_one_row_and_no_commit_row(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The commits a rebase carried along are gathered off origin, not written here."""
        from sodbreak.forges.workspace import Commit
        from sodbreak.loop.rebase import RebaseResult
        from sodbreak.models.cycle import AskKind
        from sodbreak.models.work import NoteKind

        result = RebaseResult(
            run_id="r-1",
            rebased=True,
            pushed=True,
            foreign=[Commit(sha="a" * 40, author="A Person", subject="fix: by hand")],
        )

        class FakeRun:
            async def run(self, cycle: Any, item: Any) -> Any:
                return result

        monkeypatch.setattr(ProjectWorker, "rebase_run", lambda _self: FakeRun())
        queue, engine, channel, records = self.build()
        pk, sk = cycle_key("cy-1")
        records.put(Record(pk=pk, sk=sk, kind=RecordKind.CYCLE, data={}))
        ask = ContinuationQueue(records=records).ask("cy-1", "rebase it", kind=AskKind.REBASE)
        await make_worker(queue, engine, summary=channel).run_turn(ask)
        notes = [note for week in channel.weeks("SOD-1") for note in week.notes]
        assert [note.kind for note in notes] == [NoteKind.REBASE]
        assert notes[0].headline == result.summarize()

    async def test_a_channel_that_raises_does_not_fail_the_turn(self) -> None:
        class Refusing(SummaryChannel):
            def note(self, issue_key: str, note: Any) -> Any:
                raise RuntimeError("jira refused")

        records = MemoryRecordStore()
        queue = FakeQueue(records=records)
        engine = FakeEngine(records=records, cycles={"cy-1": make_cycle()}, turns=[make_turn()])
        channel = Refusing(records=records)
        worker = make_worker(queue, engine, summary=channel)
        result = await worker.run_turn(ask_turn(records))
        assert result is not None

    def test_the_headline_is_the_first_line_cut_short(self) -> None:
        assert runner_module._headline("first\nsecond") == "first"
        assert runner_module._headline("   ") == "an ask"
        long = "x" * 200
        assert len(runner_module._headline(long)) == runner_module.HEADLINE_CHARS
        assert runner_module._headline(long).endswith("…")


class TestTheSummaryAsk:
    """A person asks for one week's Jira comment again, and the worker posts it from the store."""

    @staticmethod
    def build() -> tuple[FakeQueue, FakeEngine, SummaryChannel, MemoryRecordStore]:
        records = MemoryRecordStore()
        engine = FakeEngine(records=records, cycles={"cy-1": make_cycle()})
        return FakeQueue(), engine, SummaryChannel(records=records), records

    @staticmethod
    def ask(records: MemoryRecordStore, message: str) -> Continuation:
        from sodbreak.models.cycle import AskKind

        pk, sk = cycle_key("cy-1")
        records.put(Record(pk=pk, sk=sk, kind=RecordKind.CYCLE, data={}))
        return ContinuationQueue(records=records).ask("cy-1", message, kind=AskKind.SUMMARY)

    @staticmethod
    def stored(records: MemoryRecordStore) -> Continuation:
        return ContinuationQueue(records=records).for_cycle("cy-1")[0]

    @staticmethod
    def put_week(channel: SummaryChannel, week: str) -> None:
        from sodbreak.models.work import CycleNote, IssueSummary

        note = CycleNote(cycle_id="cy-0", finished_at=dt.datetime.now(tz=dt.UTC), headline="x")
        channel.records.put(
            channel._record(IssueSummary(issue_key="SOD-1", week=week, notes=[note]))
        )

    async def test_a_stored_week_is_posted_and_the_ask_says_so(self) -> None:
        queue, engine, channel, records = self.build()
        self.put_week(channel, "2026-W52")
        await make_worker(queue, engine, summary=channel).run_turn(self.ask(records, "2026-W52"))
        found = self.stored(records)
        assert found.status is ContinuationStatus.DONE
        assert found.result_text.startswith("posted week 2026-W52 with 1 row")
        assert found.result_text.endswith("no comment, no Jira")

    async def test_an_unshaped_message_means_the_current_week(self) -> None:
        from sodbreak.jira.summary import week_of

        queue, engine, channel, records = self.build()
        week = week_of(dt.datetime.now(tz=dt.UTC), channel.timezone)
        self.put_week(channel, week)
        await make_worker(queue, engine, summary=channel).run_turn(self.ask(records, "now please"))
        assert self.stored(records).result_text.startswith(f"posted week {week}")

    async def test_a_week_with_no_rows_fails_with_the_reason(self) -> None:
        queue, engine, channel, records = self.build()
        await make_worker(queue, engine, summary=channel).run_turn(self.ask(records, "2030-W01"))
        found = self.stored(records)
        assert found.status is ContinuationStatus.FAILED
        assert found.error is not None
        assert "no rows for SOD-1 in 2030-W01" in found.error

    async def test_no_summary_row_is_written_about_the_ask_itself(self) -> None:
        queue, engine, channel, records = self.build()
        self.put_week(channel, "2026-W52")
        await make_worker(queue, engine, summary=channel).run_turn(self.ask(records, "2026-W52"))
        notes = [note for week in channel.weeks("SOD-1") for note in week.notes]
        assert [note.cycle_id for note in notes] == ["cy-0"]

    async def test_a_worker_with_no_channel_refuses(self) -> None:
        queue, engine, _channel, records = self.build()
        await make_worker(queue, engine, summary=None).run_turn(self.ask(records, "2026-W52"))
        found = self.stored(records)
        assert found.status is ContinuationStatus.FAILED
        assert "writes no weekly summary" in (found.error or "")

    async def test_a_channel_that_raises_fails_the_ask_alone(self) -> None:
        class Refusing(SummaryChannel):
            def republish(self, issue_key: str, week: str) -> Any:
                raise RuntimeError("jira refused")

        queue, engine, _channel, records = self.build()
        channel = Refusing(records=records)
        await make_worker(queue, engine, summary=channel).run_turn(self.ask(records, "2026-W52"))
        assert "RuntimeError: jira refused" in (self.stored(records).error or "")


class TestTheSpendLedgerHooks:
    """Every finished run lands on the project's day, and a dry run lands nowhere."""

    @staticmethod
    def ledger(records: MemoryRecordStore) -> Any:
        from sodbreak.loop.spend import SpendLedger

        return SpendLedger(records, "SOD")

    async def test_a_cycle_lands_as_one_cycle_run(self) -> None:
        records = MemoryRecordStore()
        queue = FakeQueue(records=records)
        engine = FakeEngine([make_result()])
        ledger = self.ledger(records)
        await make_worker(queue, engine, spend=ledger).run_item(make_item())
        days = ledger.days()
        assert len(days) == 1
        assert days[0].runs == {"cycle": 1}

    async def test_a_turn_lands_as_one_turn_run(self) -> None:
        records = MemoryRecordStore()
        queue = FakeQueue(records=records)
        engine = FakeEngine(records=records, cycles={"cy-1": make_cycle()}, turns=[make_turn()])
        ledger = self.ledger(records)
        await make_worker(queue, engine, spend=ledger).run_turn(ask_turn(records))
        assert [day.runs for day in ledger.days()] == [{"turn": 1}]

    async def test_a_dry_run_lands_nowhere(self) -> None:
        records = MemoryRecordStore()
        queue = FakeQueue(records=records)
        engine = FakeEngine([make_result()])
        ledger = self.ledger(records)
        await make_worker(queue, engine, spend=ledger, dry_run=True).run_item(make_item())
        assert ledger.days() == []

    async def test_a_ledger_that_raises_does_not_fail_the_run(self) -> None:
        class Refusing:
            def add(self, usage: Any, *, kind: str, at: Any = None) -> Any:
                raise RuntimeError("ledger down")

        records = MemoryRecordStore()
        queue = FakeQueue(records=records)
        engine = FakeEngine([make_result()])
        result = await make_worker(queue, engine, spend=Refusing()).run_item(make_item())
        assert result is not None


class TestRunUnit:
    """An ephemeral worker claims and runs exactly the unit it was started for."""

    @staticmethod
    def unit(kind: str, value: str) -> Any:
        from sodbreak.worker.runner import UnitKind, WorkUnit

        return WorkUnit(kind=UnitKind(kind), id=value)

    async def test_a_held_issue_is_claimed_and_run(self) -> None:
        records = MemoryRecordStore()
        queue = FakeQueue(records=records)
        queue.held["SOD-1"] = make_item()
        engine = FakeEngine([make_result()])
        report = WorkerReport()
        outcome = await make_worker(queue, engine).run_unit(report, self.unit("issue", "SOD-1"))
        assert outcome.kind is PollKind.ITEM
        assert queue.claims == ["SOD-1"]
        assert queue.refreshes == []
        assert len(report.cycles) == 1

    async def test_an_unseen_issue_is_fetched_first(self) -> None:
        """The dispatcher may start a Job a second before the record lands."""
        records = MemoryRecordStore()
        queue = FakeQueue(records=records)
        engine = FakeEngine([make_result()])
        report = WorkerReport()
        outcome = await make_worker(queue, engine).run_unit(
            report, self.unit("issue", "SOD-9"), jql="key = SOD-9"
        )
        assert queue.refreshes == ["key = SOD-9"]
        assert outcome.kind is PollKind.IDLE

    async def test_a_lost_claim_is_nothing_to_do(self) -> None:
        records = MemoryRecordStore()
        queue = FakeQueue(records=records)
        engine = FakeEngine([make_result()])
        worker = make_worker(queue, engine, pulse_seconds=30.0)
        report = await worker.run(unit=self.unit("issue", "SOD-1"))
        assert report.stop is WorkerStop.NOTHING_TO_DO
        assert report.cycles == []
        found = records.get(*worker_key("box-123"))
        assert found is not None
        assert found.data["note"] == "nothing_to_do"

    async def test_a_run_unit_reports_unit(self) -> None:
        records = MemoryRecordStore()
        queue = FakeQueue(records=records)
        queue.held["SOD-1"] = make_item()
        engine = FakeEngine([make_result()])
        report = await make_worker(queue, engine).run(unit=self.unit("issue", "SOD-1"))
        assert report.stop is WorkerStop.UNIT
        assert report.polls == 1

    async def test_a_paused_queue_runs_nothing(self) -> None:
        records = MemoryRecordStore()
        queue = FakeQueue(records=records)
        queue.held["SOD-1"] = make_item()
        engine = FakeEngine([make_result()], paused=True)
        report = await make_worker(queue, engine).run(unit=self.unit("issue", "SOD-1"))
        assert report.stop is WorkerStop.PAUSED
        assert queue.claims == []

    async def test_an_ask_unit_claims_that_ask_alone(self) -> None:
        records = MemoryRecordStore()
        queue = FakeQueue(records=records)
        engine = FakeEngine(records=records, cycles={"cy-1": make_cycle()}, turns=[make_turn()])
        pk, sk = cycle_key("cy-1")
        records.put(Record(pk=pk, sk=sk, kind=RecordKind.CYCLE, data={}))
        asks = ContinuationQueue(records=records)
        first = asks.ask("cy-1", "first")
        report = WorkerReport()
        outcome = await make_worker(queue, engine).run_unit(report, self.unit("ask", first.id))
        assert outcome.kind is PollKind.TURN
        assert len(report.turns) == 1
        assert asks.for_cycle("cy-1")[0].status is ContinuationStatus.DONE

    async def test_an_unknown_ask_is_idle(self) -> None:
        records = MemoryRecordStore()
        queue = FakeQueue(records=records)
        engine = FakeEngine(records=records, cycles={"cy-1": make_cycle()})
        report = WorkerReport()
        outcome = await make_worker(queue, engine).run_unit(report, self.unit("ask", "c-nope"))
        assert outcome.kind is PollKind.IDLE

    async def test_a_groom_unit_grooms(self) -> None:
        records = MemoryRecordStore()
        queue = FakeQueue(records=records)
        engine = FakeEngine(records=records)
        report = WorkerReport()
        outcome = await make_worker(queue, engine).run_unit(report, self.unit("groom", "groom"))
        assert outcome.kind is PollKind.GROOM


class TestTheEphemeralHeartbeat:
    """A finished Job leaves no heartbeat behind, and a dead one leaves its note."""

    async def test_a_clean_exit_removes_the_record(self) -> None:
        records = MemoryRecordStore()
        queue = FakeQueue(records=records)
        queue.held["SOD-1"] = make_item()
        engine = FakeEngine([make_result()])
        worker = make_worker(queue, engine, pulse_seconds=30.0)
        await worker.run(unit=WorkUnit(kind=UnitKind.ISSUE, id="SOD-1"), ephemeral=True)
        assert records.get(*worker_key("box-123")) is None

    async def test_a_plain_run_keeps_a_stopped_record(self) -> None:
        records = MemoryRecordStore()
        queue = FakeQueue(records=records)
        queue.held["SOD-1"] = make_item()
        engine = FakeEngine([make_result()])
        worker = make_worker(queue, engine, pulse_seconds=30.0)
        await worker.run(unit=WorkUnit(kind=UnitKind.ISSUE, id="SOD-1"))
        found = records.get(*worker_key("box-123"))
        assert found is not None
        assert found.data["state"] == "stopped"
        assert found.data["note"] == "unit"

    async def test_a_death_keeps_the_record_even_when_ephemeral(self) -> None:
        records = MemoryRecordStore()
        queue = FakeQueue(records=records)
        queue.held["SOD-1"] = make_item()

        class Dying(FakeQueue):
            def claim(self, issue_key: str) -> WorkItem | None:
                raise RuntimeError("the disk is gone")

        queue = Dying(records=records)
        engine = FakeEngine([make_result()])
        worker = make_worker(queue, engine, pulse_seconds=30.0)
        with pytest.raises(RuntimeError):
            await worker.run(unit=WorkUnit(kind=UnitKind.ISSUE, id="SOD-1"), ephemeral=True)
        found = records.get(*worker_key("box-123"))
        assert found is not None
        assert "the disk is gone" in found.data["note"]


class TestTheSummarySweep:
    """The groom reads origin for commits people pushed, at most once per interval."""

    @staticmethod
    def recording(monkeypatch: pytest.MonkeyPatch) -> list[list[WorkItem]]:
        """Replace the channel's sweep with one that records what it was given.

        :param monkeypatch: The pytest patcher.
        :returns: One entry per call, holding the items.
        """
        from sodbreak.jira.summary import SweepReport

        calls: list[list[WorkItem]] = []

        async def fake(_self: Any, items: Any) -> SweepReport:
            calls.append(list(items))
            return SweepReport(gathered=["SOD-1"])

        monkeypatch.setattr(SummaryChannel, "sweep", fake)
        monkeypatch.setattr(ProjectWorker, "_items_to_sweep", lambda _self: [make_item()])
        return calls

    async def test_it_runs_once_per_interval(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = self.recording(monkeypatch)
        queue, engine, channel, _records = TestTheSummaryRows.build()
        worker = make_worker(queue, engine, summary=channel, sweep_seconds=3600.0)
        await worker._sweep()
        await worker._sweep()
        assert len(calls) == 1
        assert [item.key for item in calls[0]] == ["SOD-1"]

    async def test_a_zero_interval_sweeps_every_time(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = self.recording(monkeypatch)
        queue, engine, channel, _records = TestTheSummaryRows.build()
        worker = make_worker(queue, engine, summary=channel, sweep_seconds=0.0)
        await worker._sweep()
        await worker._sweep()
        assert len(calls) == 2

    async def test_a_dry_run_and_a_worker_with_no_channel_sweep_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = self.recording(monkeypatch)
        queue, engine, channel, _records = TestTheSummaryRows.build()
        await make_worker(queue, engine, summary=channel, dry_run=True)._sweep()
        await make_worker(queue, engine, summary=None)._sweep()
        assert calls == []

    async def test_a_groom_unit_sweeps(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from sodbreak.worker.runner import UnitKind, WorkerReport, WorkUnit

        calls = self.recording(monkeypatch)
        queue, engine, channel, _records = TestTheSummaryRows.build()
        worker = make_worker(queue, engine, summary=channel, sweep_seconds=0.0)
        await worker.run_unit(WorkerReport(), WorkUnit(kind=UnitKind.GROOM, id="groom"))
        assert len(calls) == 1

    async def test_a_raising_sweep_does_not_stop_the_worker(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        async def boom(_self: Any, items: Any) -> Any:
            raise RuntimeError("origin is down")

        monkeypatch.setattr(SummaryChannel, "sweep", boom)
        monkeypatch.setattr(ProjectWorker, "_items_to_sweep", lambda _self: [])
        queue, engine, channel, _records = TestTheSummaryRows.build()
        worker = make_worker(queue, engine, summary=channel, sweep_seconds=0.0)
        with caplog.at_level(logging.ERROR, logger="sodbreak.worker.runner"):
            await worker._sweep()
        assert "the weekly summary sweep failed" in caplog.text

    def test_the_items_swept_skip_work_finished_long_ago(self) -> None:
        queue, engine, channel, _records = TestTheSummaryRows.build()
        now = dt.datetime.now(tz=dt.UTC)
        queue.held = {
            "SOD-1": make_item(key="SOD-1"),
            "SOD-2": make_item(key="SOD-2").model_copy(
                update={"status": WorkItemStatus.DONE, "updated_at": now - dt.timedelta(days=1)}
            ),
            "SOD-3": make_item(key="SOD-3").model_copy(
                update={"status": WorkItemStatus.DONE, "updated_at": now - dt.timedelta(days=30)}
            ),
            "SOD-4": make_item(key="SOD-4").model_copy(
                update={"status": WorkItemStatus.FAILED, "updated_at": now - dt.timedelta(days=30)}
            ),
        }
        worker = make_worker(queue, engine, summary=channel)
        assert sorted(item.key for item in worker._items_to_sweep()) == ["SOD-1", "SOD-2"]
