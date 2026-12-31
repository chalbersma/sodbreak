"""Tests for the fleet, the loop that serves every enabled project from one process.

The project workers do the work and :mod:`tests.test_worker` covers them. These tests hand
the fleet a catalog over a memory store and a builder that returns scripted project workers,
so the fleet runs with no Jira, no git, no model, and no clock to wait on.

Five decisions carry the weight, and each has a class below. The catalog is re-read on a
schedule and a changed project is rebuilt. A project that cannot be built is skipped and
logged once. Polls go round robin and the first claim ends the poll. A Jira that does not
answer holds one project back rather than the fleet. And one process writes one heartbeat,
which names the project running now.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import pytest

from sodbreak.jira.client import JiraUnavailableError
from sodbreak.loop.continuations import ContinuationQueue
from sodbreak.models.project import ProjectConfig
from sodbreak.models.worker import WorkerHeartbeat, WorkerState
from sodbreak.projects.catalog import ProjectCatalog
from sodbreak.projects.secrets import generate_key
from sodbreak.storage.base import StorageError
from sodbreak.storage.keys import worker_key
from sodbreak.storage.memory import MemoryRecordStore
from sodbreak.targets.registry import TargetRegistry
from sodbreak.worker import ProjectWorker, Worker, WorkerStop
from sodbreak.worker.runner import PollKind
from test_loop_continuations import seed_cycle
from test_worker import (
    FakeEngine,
    FakeQueue,
    make_cycle,
    make_item,
    make_settings,
    make_turn,
    make_worker,
)

if TYPE_CHECKING:
    from pathlib import Path

    from sodbreak.config import Settings

#: The platform key every catalog here encrypts with.
SECRETS_KEY = generate_key()


def project(project_id: str, key: str, *, jira: bool = True) -> ProjectConfig:
    """Build one project the fleet can serve.

    :param project_id: The project id.
    :param key: The Jira project key, which has to differ between two enabled projects.
    :param jira: Name a Jira site and an epic. ``False`` builds a project that cannot run.
    :returns: The project.
    """
    site = {"url": "https://x.atlassian.net", "project_key": key, "epic": f"{key}-1"}
    return ProjectConfig(
        id=project_id,
        jira=site if jira else {},
        forge={"org": "acme", "repo": project_id},
    )


class Builder:
    """Stand in for the command line builder, and record every build.

    :ivar queues: The fake queue each project polls, keyed by project id. A test scripts the
        items before the fleet builds the member.
    :ivar engines: The fake engine each project runs, keyed by project id.
    :ivar built: The project ids, in build order, one entry per build.
    :ivar failing: The projects whose build raises.
    :ivar overrides: Keyword arguments for :func:`make_worker`, keyed by project id.
    """

    def __init__(self) -> None:
        """Start with nothing scripted."""
        self.queues: dict[str, FakeQueue] = {}
        self.engines: dict[str, FakeEngine] = {}
        self.built: list[str] = []
        self.failing: set[str] = set()
        self.overrides: dict[str, dict[str, Any]] = {}

    def __call__(self, config: ProjectConfig, settings: Settings) -> ProjectWorker:
        """Build one project worker over the scripted fakes.

        :param config: The project.
        :param settings: The settings the catalog derived for it.
        :raises RuntimeError: The test marked this project as unbuildable.
        :returns: The project worker.
        """
        self.built.append(config.id)
        if config.id in self.failing:
            msg = f"forge.token is empty for {config.id}"
            raise RuntimeError(msg)
        queue = self.queues.setdefault(config.id, FakeQueue())
        engine = self.engines.setdefault(config.id, FakeEngine())
        # The real engine carries the project's settings, and the worker reads its project
        # id from there. The fake has to agree, or every member would claim to be `sodbreak`.
        engine.settings = settings
        return make_worker(queue, engine, **self.overrides.get(config.id, {}))


@pytest.fixture
def records() -> MemoryRecordStore:
    return MemoryRecordStore()


@pytest.fixture
def catalog(records: MemoryRecordStore, no_config_file: Path) -> ProjectCatalog:
    settings = make_settings(storage={"backend": "memory"}, secrets_key=SECRETS_KEY)
    return ProjectCatalog(records=records, settings=settings, library=TargetRegistry([]))


@pytest.fixture
def builder() -> Builder:
    return Builder()


@pytest.fixture
def two(catalog: ProjectCatalog) -> list[ProjectConfig]:
    """Write two projects the fleet can serve.

    :param catalog: The catalog.
    :returns: The two projects, alpha then beta.
    """
    return [
        catalog.create(project("alpha", "ALP"), by="test"),
        catalog.create(project("beta", "BET"), by="test"),
    ]


def make_fleet(catalog: ProjectCatalog, builder: Builder, **overrides: Any) -> Worker:
    """Build a fleet that never sleeps.

    :param catalog: The catalog.
    :param builder: The builder.
    :param overrides: Anything a test replaces.
    :returns: The fleet.
    """
    options: dict[str, Any] = {"owner": "fleet-1", "poll_seconds": 0.0}
    options.update(overrides)
    return Worker(catalog=catalog, build=builder, records=catalog.records, **options)


def heartbeat(records: MemoryRecordStore, owner: str = "fleet-1") -> WorkerHeartbeat:
    """Read the heartbeat one fleet wrote.

    :param records: The record store.
    :param owner: The worker id.
    :returns: The heartbeat.
    """
    found = records.get(*worker_key(owner))
    assert found is not None
    return WorkerHeartbeat.model_validate(found.data)


class TestRefresh:
    """The catalog is the truth, and the fleet follows it without a restart."""

    def test_every_project_that_can_run_gets_a_worker(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        fleet = make_fleet(catalog, builder)
        fleet.refresh()
        assert fleet.project_ids == ["alpha", "beta"]
        assert builder.built == ["alpha", "beta"]

    def test_a_member_knows_its_project(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        """A per-project override reaches the member through its settings."""
        fleet = make_fleet(catalog, builder)
        fleet.refresh()
        assert fleet.members["beta"].project_id == "beta"
        assert fleet.members["beta"].engine.settings.jira.project_key == "BET"

    def test_a_project_with_no_jira_is_left_out(
        self, catalog: ProjectCatalog, builder: Builder
    ) -> None:
        catalog.create(project("quiet", "QUI", jira=False), by="test")
        fleet = make_fleet(catalog, builder)
        fleet.refresh()
        assert fleet.project_ids == []
        assert builder.built == []

    def test_the_pin_narrows_the_fleet_to_one_project(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        fleet = make_fleet(catalog, builder, only="beta")
        fleet.refresh()
        assert fleet.project_ids == ["beta"]

    def test_an_unchanged_project_is_not_rebuilt(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        fleet = make_fleet(catalog, builder)
        fleet.refresh()
        fleet.refresh()
        assert builder.built == ["alpha", "beta"]

    def test_a_changed_project_is_rebuilt(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        fleet = make_fleet(catalog, builder)
        fleet.refresh()
        catalog.update(two[0].model_copy(update={"name": "Renamed"}), by="test")
        fleet.refresh()
        assert builder.built == ["alpha", "beta", "alpha"]

    def test_a_new_secret_rebuilds_the_project(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        """A credential set from a page has to reach the next cycle without a restart."""
        fleet = make_fleet(catalog, builder)
        fleet.refresh()
        catalog.secrets("beta").set("JIRA_TOKEN", "not-a-real-token", by="test")
        fleet.refresh()
        assert builder.built == ["alpha", "beta", "beta"]

    def test_a_disabled_project_drops_out(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        fleet = make_fleet(catalog, builder)
        fleet.refresh()
        catalog.set_enabled("alpha", False, by="test")
        fleet.refresh()
        assert fleet.project_ids == ["beta"]

    def test_a_member_writes_no_heartbeat_of_its_own(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        """Two writers under one worker id would overwrite each other."""
        builder.overrides["alpha"] = {"pulse_seconds": 30.0}
        fleet = make_fleet(catalog, builder)
        fleet.refresh()
        assert fleet.members["alpha"].pulse_seconds == 0.0

    def test_an_unreadable_catalog_changes_nothing(
        self,
        catalog: ProjectCatalog,
        builder: Builder,
        two: list[ProjectConfig],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fleet = make_fleet(catalog, builder)
        fleet.refresh()

        def refuse(_self: Any, **_kwargs: Any) -> list[ProjectConfig]:
            raise StorageError("the table is away")

        # The catalog is a slots dataclass, so the patch lands on the class.
        monkeypatch.setattr(ProjectCatalog, "list", refuse)
        fleet.refresh()
        assert fleet.project_ids == ["alpha", "beta"]


class TestABadProject:
    """One owner's mistake must not stop every other project."""

    def test_a_project_that_cannot_be_built_is_skipped(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        builder.failing.add("alpha")
        fleet = make_fleet(catalog, builder)
        fleet.refresh()
        assert fleet.project_ids == ["beta"]
        assert "forge.token is empty" in fleet.failures["alpha"]

    def test_the_failure_logs_once_per_version(
        self,
        catalog: ProjectCatalog,
        builder: Builder,
        two: list[ProjectConfig],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        builder.failing.add("alpha")
        fleet = make_fleet(catalog, builder)
        with caplog.at_level(logging.ERROR, logger="sodbreak.worker.fleet"):
            fleet.refresh()
            fleet.refresh()
            fleet.refresh()
        errors = [record for record in caplog.records if "cannot be served" in record.getMessage()]
        assert len(errors) == 1
        assert builder.built.count("alpha") == 1

    def test_a_fixed_project_is_tried_again(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        builder.failing.add("alpha")
        fleet = make_fleet(catalog, builder)
        fleet.refresh()
        builder.failing.clear()
        catalog.update(two[0].model_copy(update={"name": "Fixed"}), by="test")
        fleet.refresh()
        assert fleet.project_ids == ["alpha", "beta"]
        assert "alpha" not in fleet.failures

    def test_the_heartbeat_names_the_skipped_project(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        builder.failing.add("alpha")
        fleet = make_fleet(catalog, builder, pulse_seconds=5.0)
        fleet.refresh()
        fleet._write_pulse(fleet_report(fleet))
        beat = heartbeat(catalog.records)
        assert beat.projects == ["beta"]
        assert beat.note is not None
        assert "alpha is skipped" in beat.note
        assert "forge.token is empty" in beat.note


class TestRoundRobin:
    """A busy project cannot starve a quiet one."""

    def test_the_first_project_with_work_claims_and_ends_the_poll(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        builder.queues["alpha"] = FakeQueue([make_item("ALP-1")])
        builder.queues["beta"] = FakeQueue([make_item("BET-1")])
        fleet = make_fleet(catalog, builder)
        fleet.refresh()
        outcome = asyncio.run(fleet.poll_once(fleet_report(fleet)))
        assert outcome.kind is PollKind.ITEM
        assert builder.queues["alpha"].jqls == [None]
        assert builder.queues["beta"].jqls == []

    def test_the_next_poll_starts_after_the_last_claimant(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        builder.queues["alpha"] = FakeQueue([make_item("ALP-1"), make_item("ALP-2")])
        builder.queues["beta"] = FakeQueue([make_item("BET-1")])
        fleet = make_fleet(catalog, builder)
        report = asyncio.run(fleet.run(max_polls=2))
        assert [call["work_item"].key for call in builder.engines["alpha"].calls] == ["ALP-1"]
        assert [call["work_item"].key for call in builder.engines["beta"].calls] == ["BET-1"]
        assert len(report.cycles) == 2

    def test_an_idle_project_still_gets_its_idle_pass(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        """The groom and the requested score run on the idle pass, so it has to happen."""
        builder.queues["beta"] = FakeQueue([make_item("BET-1")])
        fleet = make_fleet(catalog, builder)
        fleet.refresh()
        outcome = asyncio.run(fleet.poll_once(fleet_report(fleet)))
        assert outcome.kind is PollKind.ITEM
        assert builder.queues["alpha"].jqls == [None]

    def test_no_project_at_all_is_an_idle_poll(
        self, catalog: ProjectCatalog, builder: Builder
    ) -> None:
        fleet = make_fleet(catalog, builder)
        fleet.refresh()
        outcome = asyncio.run(fleet.poll_once(fleet_report(fleet)))
        assert outcome.kind is PollKind.IDLE

    def test_the_pinned_query_reaches_every_member(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        fleet = make_fleet(catalog, builder)
        asyncio.run(fleet.run(max_polls=1, jql="project = X"))
        assert builder.queues["alpha"].jqls == ["project = X"]
        assert builder.queues["beta"].jqls == ["project = X"]


class TestAJiraThatDoesNotAnswer:
    """One project's outage is one project's problem."""

    def test_a_waiting_project_is_held_and_the_others_poll(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        builder.queues["alpha"] = FakeQueue([JiraUnavailableError("timed out")])
        builder.overrides["alpha"] = {"backoff_seconds": (100.0,)}
        builder.queues["beta"] = FakeQueue([None, make_item("BET-1")])
        fleet = make_fleet(catalog, builder)
        asyncio.run(fleet.run(max_polls=2))
        assert builder.queues["alpha"].jqls == [None]
        assert builder.queues["beta"].jqls == [None, None]
        assert fleet.members["alpha"].state is WorkerState.WAITING

    def test_a_project_that_used_its_schedule_is_set_aside(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        builder.queues["alpha"] = FakeQueue([JiraUnavailableError("timed out")])
        builder.overrides["alpha"] = {"backoff_seconds": ()}
        fleet = make_fleet(catalog, builder)
        fleet.refresh()
        asyncio.run(fleet.poll_once(fleet_report(fleet)))
        assert fleet.project_ids == ["beta"]
        assert "did not answer" in fleet.failures["alpha"]

    def test_the_next_refresh_builds_it_again(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        builder.queues["alpha"] = FakeQueue([JiraUnavailableError("timed out")])
        builder.overrides["alpha"] = {"backoff_seconds": ()}
        fleet = make_fleet(catalog, builder)
        fleet.refresh()
        asyncio.run(fleet.poll_once(fleet_report(fleet)))
        fleet.refresh()
        assert fleet.project_ids == ["alpha", "beta"]
        assert builder.built.count("alpha") == 2

    def test_the_last_project_set_aside_ends_the_run(
        self, catalog: ProjectCatalog, builder: Builder
    ) -> None:
        """A worker with nothing left to poll must not sleep in a loop and look healthy."""
        catalog.create(project("alpha", "ALP"), by="test")
        builder.queues["alpha"] = FakeQueue([JiraUnavailableError("timed out")])
        builder.overrides["alpha"] = {"backoff_seconds": ()}
        fleet = make_fleet(catalog, builder, pulse_seconds=5.0)
        with pytest.raises(JiraUnavailableError):
            asyncio.run(fleet.run())
        beat = heartbeat(catalog.records)
        assert beat.state is WorkerState.STOPPED
        assert beat.note is not None
        assert "JiraUnavailableError" in beat.note


class TestTheLoop:
    """The bounds mean what they mean for one project."""

    def test_the_first_poll_reads_the_catalog(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        fleet = make_fleet(catalog, builder)
        asyncio.run(fleet.run(stop_when_idle=True))
        assert fleet.project_ids == ["alpha", "beta"]

    def test_the_catalog_is_re_read_on_schedule(
        self,
        catalog: ProjectCatalog,
        builder: Builder,
        two: list[ProjectConfig],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fleet = make_fleet(catalog, builder, refresh_polls=2)
        calls: list[int] = []
        real = Worker.refresh

        def counted(self: Worker) -> None:
            calls.append(1)
            real(self)

        # The fleet is a slots dataclass, so the patch lands on the class.
        monkeypatch.setattr(Worker, "refresh", counted)
        asyncio.run(fleet.run(max_polls=5))
        # The first poll, then polls three and five.
        assert len(calls) == 3

    def test_a_project_enabled_mid_run_is_picked_up(
        self, catalog: ProjectCatalog, builder: Builder, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        catalog.create(project("alpha", "ALP"), by="test")
        fleet = make_fleet(catalog, builder, refresh_polls=1)
        seen: list[list[str]] = []
        real = Worker.poll_once

        async def watched(self: Worker, report: Any) -> Any:
            seen.append(self.project_ids)
            if len(seen) == 1:
                catalog.create(project("beta", "BET"), by="test")
            return await real(self, report)

        monkeypatch.setattr(Worker, "poll_once", watched)
        asyncio.run(fleet.run(max_polls=2))
        assert seen == [["alpha"], ["alpha", "beta"]]

    def test_stop_when_idle_ends_on_a_poll_nobody_claimed(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        report = asyncio.run(make_fleet(catalog, builder).run(stop_when_idle=True))
        assert report.stop is WorkerStop.IDLE
        assert report.polls == 1
        assert report.idle_polls == 1

    def test_max_cycles_counts_claims_across_projects(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        builder.queues["alpha"] = FakeQueue([make_item("ALP-1")])
        builder.queues["beta"] = FakeQueue([make_item("BET-1")])
        report = asyncio.run(make_fleet(catalog, builder).run(max_cycles=1))
        assert report.stop is WorkerStop.MAX_CYCLES
        assert len(report.cycles) == 1

    def test_max_polls_bounds_the_run(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        report = asyncio.run(make_fleet(catalog, builder).run(max_polls=3))
        assert report.stop is WorkerStop.MAX_POLLS
        assert report.polls == 3

    def test_an_empty_fleet_keeps_polling_until_bounded(
        self, catalog: ProjectCatalog, builder: Builder
    ) -> None:
        """A project enabled later must find a worker waiting, not a container that quit."""
        report = asyncio.run(make_fleet(catalog, builder).run(max_polls=2))
        assert report.stop is WorkerStop.MAX_POLLS
        assert report.idle_polls == 2

    def test_an_interrupt_returns_the_partial_report(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        builder.queues["alpha"] = FakeQueue([make_item("ALP-1")])
        builder.engines["alpha"] = FakeEngine(results=[KeyboardInterrupt()])
        report = asyncio.run(make_fleet(catalog, builder).run())
        assert report.stop is WorkerStop.INTERRUPT

    def test_an_unexpected_fault_is_recorded_and_raised(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        builder.queues["alpha"] = FakeQueue([make_item("ALP-1")])
        builder.engines["alpha"] = FakeEngine(results=[make_item("ALP-1")])
        # The fake engine returns a work item where a result is expected, so the report's
        # append succeeds and the summary step raises an AttributeError. Any fault will do.
        fleet = make_fleet(catalog, builder, pulse_seconds=5.0)
        with pytest.raises(AttributeError):
            asyncio.run(fleet.run())
        beat = heartbeat(catalog.records)
        assert beat.state is WorkerState.STOPPED
        assert beat.note is not None
        assert "AttributeError" in beat.note


class TestTheHeartbeat:
    """One process is one heartbeat, and it says whose work runs."""

    def test_the_heartbeat_names_the_projects_served(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        fleet = make_fleet(catalog, builder, pulse_seconds=5.0)
        asyncio.run(fleet.run(stop_when_idle=True))
        beat = heartbeat(catalog.records)
        assert beat.worker_id == "fleet-1"
        assert beat.projects == ["alpha", "beta"]
        assert beat.state is WorkerState.STOPPED
        assert beat.note == "idle"

    def test_no_heartbeat_is_written_when_the_pulse_is_off(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        fleet = make_fleet(catalog, builder)
        asyncio.run(fleet.run(stop_when_idle=True))
        assert catalog.records.get(*worker_key("fleet-1")) is None

    def test_the_active_member_names_its_project(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        fleet = make_fleet(catalog, builder, pulse_seconds=5.0)
        fleet.refresh()
        member = fleet.members["beta"]
        member._state_is(WorkerState.RUNNING, issue_key="BET-1", cycle_id="cy-9")
        fleet.active = member
        fleet._write_pulse(fleet_report(fleet))
        beat = heartbeat(catalog.records)
        assert beat.state is WorkerState.RUNNING
        assert beat.project_id == "beta"
        assert beat.issue_key == "BET-1"
        assert beat.cycle_id == "cy-9"

    def test_between_polls_the_heartbeat_names_no_project(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        fleet = make_fleet(catalog, builder, pulse_seconds=5.0)
        fleet.refresh()
        fleet._write_pulse(fleet_report(fleet))
        beat = heartbeat(catalog.records)
        assert beat.state is WorkerState.IDLE
        assert beat.project_id is None

    def test_every_project_paused_reads_as_paused(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        builder.engines["alpha"] = FakeEngine(paused=True)
        builder.engines["beta"] = FakeEngine(paused=True)
        fleet = make_fleet(catalog, builder, pulse_seconds=5.0)
        fleet.refresh()
        asyncio.run(fleet.poll_once(fleet_report(fleet)))
        assert fleet._state() is WorkerState.PAUSED

    def test_one_held_project_reads_as_waiting(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        builder.queues["alpha"] = FakeQueue([JiraUnavailableError("timed out")])
        builder.overrides["alpha"] = {"backoff_seconds": (100.0,)}
        fleet = make_fleet(catalog, builder)
        fleet.refresh()
        asyncio.run(fleet.poll_once(fleet_report(fleet)))
        assert fleet._state() is WorkerState.WAITING

    def test_a_store_that_refuses_the_write_does_not_stop_the_fleet(
        self,
        catalog: ProjectCatalog,
        builder: Builder,
        two: list[ProjectConfig],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def refuse(_record: Any) -> None:
            raise StorageError("the table is away")

        fleet = make_fleet(catalog, builder, pulse_seconds=5.0)
        fleet.refresh()
        monkeypatch.setattr(catalog.records, "put", refuse)
        report = asyncio.run(fleet.run(stop_when_idle=True))
        assert report.stop is WorkerStop.IDLE


class TestAProjectWorkerStampsItsClaims:
    """A page can say which worker took a turn, because the claim writes the owner."""

    def test_a_claimed_turn_carries_the_worker_id(self) -> None:
        records = MemoryRecordStore()
        seed_cycle(records, "cy-1")
        asks = ContinuationQueue(records=records)
        ask = asks.ask("cy-1", "fix the lint error")
        engine = FakeEngine(
            records=records, cycles={"cy-1": make_cycle("cy-1")}, turns=[make_turn()]
        )
        worker = make_worker(FakeQueue(), engine)
        asyncio.run(worker.run(max_polls=1))
        turns = asks.for_cycle("cy-1")
        assert turns[0].id == ask.id
        assert turns[0].claimed_by == "box-123"

    def test_the_turn_queue_is_bound_to_the_project(self) -> None:
        worker = make_worker(FakeQueue(), FakeEngine(records=MemoryRecordStore()))
        assert worker.turns is not None
        assert worker.turns.project_id == "sodbreak"
        assert worker.scores is not None
        assert worker.scores.project_id == "sodbreak"

    def test_the_heartbeat_names_the_project_while_an_issue_runs(self) -> None:
        records = MemoryRecordStore()
        worker = make_worker(FakeQueue(records=records), FakeEngine(), pulse_seconds=5.0)
        worker._state_is(WorkerState.RUNNING, issue_key="SOD-1")
        worker._write_pulse(fleet_report(worker))
        beat = heartbeat(records, "box-123")
        assert beat.project_id == "sodbreak"
        assert beat.projects == ["sodbreak"]

    def test_the_heartbeat_names_no_project_while_idle(self) -> None:
        records = MemoryRecordStore()
        worker = make_worker(FakeQueue(records=records), FakeEngine(), pulse_seconds=5.0)
        worker._write_pulse(fleet_report(worker))
        assert heartbeat(records, "box-123").project_id is None


def fleet_report(_fleet: Any) -> Any:
    """Build an empty report for a direct poll.

    :param _fleet: The fleet or worker, unused. The argument keeps call sites readable.
    :returns: The report.
    """
    from sodbreak.worker import WorkerReport

    return WorkerReport()


class SpyGit:
    """Stand in for a workspace manager, and record whether it was closed."""

    def __init__(self) -> None:
        """Start unclosed."""
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


class TestTheKeyOnDiskIsReleased:
    """A dropped or rebuilt project gives back the deploy key it wrote."""

    def test_a_drop_closes_the_workspace_manager(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        fleet = make_fleet(catalog, builder)
        fleet.refresh()
        spy = SpyGit()
        fleet.members["alpha"].engine.git = spy  # type: ignore[attr-defined]
        catalog.set_enabled("alpha", False, by="test")
        fleet.refresh()
        assert spy.closed == 1

    def test_a_rebuild_closes_the_old_one(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        fleet = make_fleet(catalog, builder)
        fleet.refresh()
        spy = SpyGit()
        fleet.members["alpha"].engine.git = spy  # type: ignore[attr-defined]
        catalog.update(two[0].model_copy(update={"name": "Alpha renamed"}), by="test")
        fleet.refresh()
        assert spy.closed == 1

    def test_a_member_with_no_git_is_fine(
        self, catalog: ProjectCatalog, builder: Builder, two: list[ProjectConfig]
    ) -> None:
        fleet = make_fleet(catalog, builder)
        fleet.refresh()
        catalog.set_enabled("alpha", False, by="test")
        fleet.refresh()
        assert fleet.project_ids == ["beta"]
