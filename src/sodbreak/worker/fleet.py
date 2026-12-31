"""One worker process for every enabled project.

A deployment runs one worker container, and a platform holds several projects. Running one
container per project would make a project owner wait on an operator, so the fleet in here
serves every enabled project from one loop. It holds one
:class:`~sodbreak.worker.runner.ProjectWorker` per project and asks each for one poll in
turn. The project workers do the work. The fleet decides whose turn it is.

Five decisions in here are worth stating.

The catalog is re-read on a timer, not on every poll
    An owner enables, disables, or reconfigures a project from a page, and the fleet has to
    notice without a restart. It re-reads the catalog every ``worker.catalog_refresh_polls``
    polls. A project whose fingerprint changed is rebuilt, a project that left the catalog
    is dropped, and a project that stayed the same keeps its worker and its backoff state.
    See :meth:`Worker.refresh`.

A project that cannot be built is skipped, and logged once
    A project owner can save a configuration the worker cannot run, such as a forge with no
    token behind it. The fleet logs that once per fingerprint and serves every other project.
    The alternative, a container that restarts until one owner fixes one field, stops every
    project at once. The heartbeat note names the skipped projects, so the platform page
    shows what the log says.

Polls go round robin, and the first claim ends the poll
    One poll of the fleet visits the projects in id order, starting after the project that
    claimed last. The first project that claims a turn or an issue ends the poll, and the
    cursor moves past it, so a busy project cannot starve a quiet one. A poll in which no
    project claimed anything has given each project its idle pass, which is where a requested
    score and the framework groom run.

A Jira that does not answer holds one project back, not the fleet
    A project whose Jira timed out is held for the delay its backoff schedule says, and the
    other projects keep polling in the meantime. A project that uses up its whole schedule is
    set aside until the next catalog refresh rebuilds it. A fleet that has set aside its last
    project raises, as the single project loop does, because a worker with nothing left to
    poll should not sit in a sleep loop and look healthy.

One heartbeat per process
    The page header reads one record per worker id, and a fleet is one worker. The record
    names the project of the issue running now and the list of projects the fleet serves,
    so a platform page can say which projects have a worker at all. The project workers
    write no heartbeat of their own while the fleet runs them.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sodbreak.jira.client import JiraUnavailableError
from sodbreak.models.worker import WorkerHeartbeat, WorkerState
from sodbreak.storage.base import Record, RecordKind, StorageError
from sodbreak.storage.keys import worker_key
from sodbreak.worker.runner import (
    PollKind,
    PollOutcome,
    ProjectWorker,
    WorkerReport,
    WorkerStop,
    pulse_interval,
    stop_task,
)

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Callable

    from sodbreak.config import Settings
    from sodbreak.models.project import ProjectConfig
    from sodbreak.projects.catalog import ProjectCatalog
    from sodbreak.storage.base import RecordStore

__all__ = ["ProjectBuilder", "Worker"]

LOGGER = logging.getLogger(__name__)

#: Build one project worker from a project and the settings the catalog derived for it. The
#: command line supplies one of these, because only it knows the flags, the executor, and
#: the stores. The fleet calls it on the first poll and again whenever a project changes.
type ProjectBuilder = Callable[[ProjectConfig, Settings], ProjectWorker]


@dataclass(slots=True)
class Worker:
    """Poll every enabled project from one loop, and report the outcome.

    :ivar catalog: Where the projects come from.
    :ivar build: Builds one project worker. See :data:`ProjectBuilder`.
    :ivar records: The record store the heartbeat goes to.
    :ivar owner: This worker's id, which every lease and every heartbeat carries.
    :ivar poll_seconds: How long to wait after a poll in which no project claimed anything.
    :ivar pulse_seconds: How often to write this worker's heartbeat. ``0.0`` writes nothing.
    :ivar refresh_polls: Re-read the catalog every this many polls. The first poll always
        reads it.
    :ivar only: Serve this one project and no other. ``None`` serves every enabled project.
    :ivar members: The project workers, keyed by project id.
    :ivar fingerprints: The fingerprint each member was built from, keyed by project id. A
        project that failed to build is in here too, so the failure logs once.
    :ivar failures: Why a project could not be built, keyed by project id.
    :ivar holds: When a project's Jira backoff lifts, as a monotonic clock reading.
    :ivar cursor: The position in :attr:`members` the next poll starts from.
    :ivar active: The project worker polling now, which the heartbeat reads.
    :ivar note: Why the fleet stopped, for the last heartbeat to carry.
    """

    catalog: ProjectCatalog
    build: ProjectBuilder
    records: RecordStore
    owner: str
    poll_seconds: float = 30.0
    pulse_seconds: float = 0.0
    refresh_polls: int = 10
    only: str | None = None
    jql: str | None = None

    members: dict[str, ProjectWorker] = field(default_factory=dict, init=False)
    fingerprints: dict[str, str] = field(default_factory=dict, init=False)
    failures: dict[str, str] = field(default_factory=dict, init=False)
    holds: dict[str, float] = field(default_factory=dict, init=False)
    cursor: int = field(default=0, init=False)
    active: ProjectWorker | None = field(default=None, init=False)
    note: str | None = field(default=None, init=False)

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        catalog: ProjectCatalog,
        build: ProjectBuilder,
        records: RecordStore,
        owner: str,
        only: str | None = None,
    ) -> Worker:
        """Build the fleet from the process settings.

        :param settings: The process settings. The project tables in them seed the catalog
            and nothing more, because every project reads its own.
        :param catalog: Where the projects come from.
        :param build: Builds one project worker.
        :param records: The record store the heartbeat goes to.
        :param owner: This worker's id.
        :param only: Serve this one project and no other.
        :returns: The fleet.
        """
        return cls(
            catalog=catalog,
            build=build,
            records=records,
            owner=owner,
            poll_seconds=settings.worker.poll_seconds,
            pulse_seconds=pulse_interval(settings),
            refresh_polls=settings.worker.catalog_refresh_polls,
            only=only,
        )

    # --- the catalog -------------------------------------------------------------------

    def eligible(self) -> list[ProjectConfig]:
        """Read the projects this fleet would serve, in id order.

        An enabled project that names a Jira site and an epic qualifies. One that cannot
        run is left out without a log line, because a page may be setting it up. The
        ``only`` pin narrows the list to one project.

        :raises StorageError: The catalog cannot be read.
        :returns: The projects.
        """
        configs = [config for config in self.catalog.list() if config.can_run()]
        if self.only is not None:
            configs = [config for config in configs if config.id == self.only]
        return configs

    def refresh(self) -> None:
        """Re-read the enabled projects, and rebuild, add, or drop workers to match.

        A project keeps its worker while its fingerprint holds, so a refresh in the middle
        of a Jira backoff loses nothing. A catalog that cannot be read changes nothing. The
        members built so far keep polling, and the next refresh tries again.
        """
        try:
            configs = self.eligible()
        except StorageError as exc:
            LOGGER.warning(
                "the project catalog could not be read, so the fleet is unchanged: %s", exc
            )
            return
        seen: set[str] = set()
        for config in configs:
            seen.add(config.id)
            try:
                fingerprint = self.catalog.fingerprint(config)
            except StorageError as exc:
                LOGGER.warning("project %s could not be fingerprinted: %s", config.id, exc)
                seen.discard(config.id)
                continue
            if self.fingerprints.get(config.id) == fingerprint:
                continue
            self._rebuild(config, fingerprint)
        for gone in [project_id for project_id in self.fingerprints if project_id not in seen]:
            self._drop(gone, "it left the catalog or can no longer run")

    def _rebuild(self, config: ProjectConfig, fingerprint: str) -> None:
        """Build one project worker, replacing the one it had.

        :param config: The project.
        :param fingerprint: What the catalog says it is built from now.
        """
        self.fingerprints[config.id] = fingerprint
        self.holds.pop(config.id, None)
        self._release(config.id)
        try:
            member = self.build(config, self.catalog.settings_for(config))
        except Exception as exc:
            # Any failure here is a configuration the worker cannot run, and a project owner
            # rather than an operator is the one who can fix it. Log once per fingerprint and
            # serve the rest.
            reason = f"{type(exc).__name__}: {exc}"
            LOGGER.error(
                "project %s cannot be served, so the fleet skips it: %s", config.id, reason
            )
            self.failures[config.id] = reason
            self.members.pop(config.id, None)
            return
        # The fleet writes the one heartbeat. A member that wrote its own would put a second
        # record under the same worker id, and the two would overwrite each other.
        member.pulse_seconds = 0.0
        action = "rebuilt" if config.id in self.members else "added"
        self.members[config.id] = member
        self.failures.pop(config.id, None)
        LOGGER.info("the fleet %s project %s", action, config.id)

    def _drop(self, project_id: str, reason: str) -> None:
        """Forget one project.

        :param project_id: The project.
        :param reason: Why, for the log line.
        """
        self._release(project_id)
        self.members.pop(project_id, None)
        self.fingerprints.pop(project_id, None)
        self.failures.pop(project_id, None)
        self.holds.pop(project_id, None)
        LOGGER.info("the fleet dropped project %s because %s", project_id, reason)

    def _release(self, project_id: str) -> None:
        """Let the member a project had give back what it holds on disk.

        A deploy key is written for ssh to read, and a project that is rebuilt or dropped
        must not leave the old one behind. The workspace manager owns that file, so the
        fleet asks it rather than knowing the path.

        :param project_id: The project.
        """
        member = self.members.get(project_id)
        git = getattr(getattr(member, "engine", None), "git", None)
        if git is not None:
            git.close()

    @property
    def project_ids(self) -> list[str]:
        """Return the projects the fleet serves now, in id order.

        :returns: The ids.
        """
        return sorted(self.members)

    # --- one poll ----------------------------------------------------------------------

    async def poll_once(self, report: WorkerReport) -> PollOutcome:
        """Give each project one poll, round robin, until one of them claims something.

        :param report: The running report.
        :raises JiraUnavailableError: The last project the fleet still served used up its
            whole backoff schedule.
        :returns: The claim, or an idle outcome when no project claimed. A fleet that holds
            no project is idle.
        """
        order = self.project_ids
        if not order:
            return PollOutcome(PollKind.IDLE)
        count = len(order)
        start = self.cursor % count
        for offset in range(count):
            index = (start + offset) % count
            project_id = order[index]
            member = self.members.get(project_id)
            if member is None or self.holds.get(project_id, 0.0) > time.monotonic():
                continue
            self.active = member
            try:
                outcome = await member.poll_once(report, jql=self.jql)
            except JiraUnavailableError as exc:
                self._set_aside(project_id, exc)
                continue
            finally:
                self.active = None
            if outcome.kind is PollKind.WAITING:
                self.holds[project_id] = time.monotonic() + outcome.delay
                continue
            if outcome.claimed:
                self.cursor = (index + 1) % count
                return outcome
        return PollOutcome(PollKind.IDLE)

    def _set_aside(self, project_id: str, exc: JiraUnavailableError) -> None:
        """Stop polling one project whose Jira has used up the backoff schedule.

        The fingerprint goes too, so the next catalog refresh builds the project again and
        gives its Jira a fresh schedule.

        :param project_id: The project.
        :param exc: What the last poll raised.
        :raises JiraUnavailableError: The fleet has no project left to poll.
        """
        LOGGER.error(
            "project %s is set aside until the next catalog refresh, because Jira did not "
            "answer its queue poll: %s",
            project_id,
            exc,
        )
        self.members.pop(project_id, None)
        self.fingerprints.pop(project_id, None)
        self.holds.pop(project_id, None)
        self.failures[project_id] = f"Jira did not answer the queue poll: {exc}"
        if not self.members:
            raise exc

    # --- the heartbeat -----------------------------------------------------------------

    def _state(self) -> WorkerState:
        """Work out the one word the heartbeat carries.

        :returns: The state of the member polling now, or what the fleet as a whole does.
        """
        if self.active is not None:
            return self.active.state
        members = list(self.members.values())
        if members and all(member.state is WorkerState.PAUSED for member in members):
            return WorkerState.PAUSED
        now = time.monotonic()
        if any(until > now for until in self.holds.values()):
            return WorkerState.WAITING
        return WorkerState.IDLE

    def _note(self) -> str | None:
        """Work out the note the heartbeat carries.

        :returns: The fleet's own note, else the active member's, else the first skipped
            project's reason, else ``None``.
        """
        if self.note is not None:
            return self.note
        if self.active is not None and self.active.note is not None:
            return self.active.note
        for member in self.members.values():
            if member.note is not None:
                return member.note
        for project_id, reason in sorted(self.failures.items()):
            return f"project {project_id} is skipped: {reason}"
        return None

    def _write_pulse(self, report: WorkerReport, *, state: WorkerState | None = None) -> None:
        """Write one heartbeat record.

        A store that refuses the write logs a warning and nothing else, for the reason the
        project worker gives: a worker that died because it could not describe itself would
        be a worse outcome than a page that cannot say whether it runs.

        :param report: The running report, which supplies the counters.
        :param state: The state to write. ``None`` works it out.
        """
        if self.pulse_seconds <= 0.0:
            return
        active = self.active
        beat = WorkerHeartbeat(
            worker_id=self.owner,
            state=self._state() if state is None else state,
            interval_seconds=self.pulse_seconds,
            polls=report.polls,
            cycles=len(report.cycles),
            cycle_id=None if active is None else active.cycle_id,
            issue_key=None if active is None else active.issue_key,
            project_id=None if active is None else active.project_id,
            projects=self.project_ids,
            note=self._note(),
            updated_at=dt.datetime.now(tz=dt.UTC),
        )
        pk, sk = worker_key(beat.worker_id)
        record = Record(pk=pk, sk=sk, kind=RecordKind.WORKER, data=beat.model_dump(mode="json"))
        try:
            self.records.put(record)
        except StorageError as exc:
            LOGGER.warning("this worker could not write its heartbeat: %s", exc)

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

        :param report: The running report, which supplies the counters.
        """
        while True:
            await asyncio.sleep(self.pulse_seconds)
            self._write_pulse(report)

    # --- the loop ----------------------------------------------------------------------

    async def run(
        self,
        *,
        max_cycles: int = 0,
        max_polls: int = 0,
        stop_when_idle: bool = False,
        jql: str | None = None,
    ) -> WorkerReport:
        """Poll every project until a stop condition holds.

        The bounds mean what they mean for one project. A poll is one visit of the fleet,
        however many projects it reached. An idle poll is one in which no project claimed.
        A fleet with no project to serve polls, counts, and sleeps like one with an empty
        queue, and it re-reads the catalog on schedule, so a project enabled later is picked
        up without a restart.

        :param max_cycles: Stop after this many cycles. ``0`` means no limit.
        :param max_polls: Stop after this many polls. ``0`` means no limit.
        :param stop_when_idle: Stop on the first poll in which no project claimed.
        :param jql: The query every project polls. ``None`` composes one per project from
            its ``jira.epic``, which is what a fleet wants. A fixed query suits ``--project``.
        :raises JiraUnavailableError: The last project the fleet served used up its whole
            backoff schedule.
        :returns: What the run produced. A keyboard interrupt returns the partial report.
        """
        self.jql = jql
        report = WorkerReport()
        if not self.fingerprints:
            # A caller that already refreshed, to report a bad project at the terminal
            # before the loop started, has nothing to gain from a second build.
            self.refresh()
        self._write_pulse(report)
        pulse = self._start_pulse(report)
        try:
            while True:
                report.polls += 1
                if report.polls > 1 and (report.polls - 1) % self.refresh_polls == 0:
                    self.refresh()
                outcome = await self.poll_once(report)
                if outcome.idle:
                    report.idle_polls += 1
                    if stop_when_idle:
                        report.stop = WorkerStop.IDLE
                        break
                elif outcome.kind is PollKind.ITEM and 0 < max_cycles <= report.claims:
                    report.stop = WorkerStop.MAX_CYCLES
                    break
                if 0 < max_polls <= report.polls:
                    report.stop = WorkerStop.MAX_POLLS
                    break
                if outcome.idle:
                    # Write before the sleep rather than after. A project that was just set
                    # aside or just held has its note ready now, and a person reading the
                    # page during the outage is the one the note is for.
                    self._write_pulse(report)
                    await asyncio.sleep(self.poll_seconds)
        except KeyboardInterrupt:
            report.stop = WorkerStop.INTERRUPT
        except Exception as exc:
            self.note = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            await stop_task(pulse)
            if self.note is None:
                self.note = str(report.stop)
            self._write_pulse(report, state=WorkerState.STOPPED)
        LOGGER.info("worker finished: %s", report.summary())
        return report
