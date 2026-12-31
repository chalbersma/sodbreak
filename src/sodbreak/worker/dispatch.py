"""The dispatcher: one ephemeral worker Job per unit of outstanding work.

A long lived worker Deployment polls every project, holds the node's docker socket for the
Act sandbox, and dies with the cycle it is running whenever it is restarted. This module is
the other shape. A CronJob runs :func:`Dispatcher.run_once` every few minutes. One run
refreshes every enabled project's queue, lists what is outstanding, and asks a
:class:`JobLauncher` for one Kubernetes Job per unit, bounded by a concurrency cap. Each Job
runs ``sodbreak worker --project <id> --ephemeral`` with one unit flag, claims its unit
through the ordinary lease, runs it in its own pod with no docker socket, and exits.

Four rules carry the design.

The lease is the mutex, not the dispatcher
    Two dispatcher runs overlapping, or a Job started twice, race on nothing worse than a
    conditional write. The loser claims nothing and exits with ``NOTHING_TO_DO``. The
    dispatcher skips a unit whose Job is still on the cluster, but that is thrift rather than
    correctness.

The caps are two, and the cluster cap wins
    ``dispatch.max_jobs`` bounds the whole cluster, and each project is bounded by its own
    ``max_jobs`` or ``dispatch.max_jobs_per_project``. Units are taken round robin across
    projects, so a project with a hundred issues cannot fill every slot while another waits.

A Job pod is the sandbox boundary
    The Job runs ``act.sandbox = local`` and nothing else runs in the pod. It has no socket,
    no service account token, and it drops the platform credentials from its environment
    once its clients hold them. See :func:`scrub_environment`.

The dispatcher is the fleet's heartbeat
    Ephemeral workers come and go, and a finished one removes its own record. The dispatcher
    writes one heartbeat as ``dispatcher`` after every run, and the dashboard reads the fleet
    from that record and from the Jobs still in flight.

:var DISPATCHER_ID: The worker id the dispatcher's heartbeat carries.
:var JOB_LABEL_ROLE: The label value that marks a Job as one of ours.
:var SCRUBBED_SUFFIXES: Environment names ending with these are dropped by the scrub.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from sodbreak.config import SECRET_FIELD_NAMES
from sodbreak.forges.access import ForgeAccess
from sodbreak.jira.client import JiraClient
from sodbreak.jira.queue import WorkQueue
from sodbreak.loop.continuations import ContinuationQueue
from sodbreak.loop.scoring_requests import ScoreRequestQueue
from sodbreak.models.cycle import Cycle, CycleStatus, StageRecord, StageStatus
from sodbreak.models.work import WorkItemStatus
from sodbreak.models.worker import DISPATCHER_WORKER_ID, WorkerHeartbeat, WorkerState
from sodbreak.storage.base import Record, RecordKind, StorageError
from sodbreak.storage.keys import cycle_key, stage_prefix, worker_key
from sodbreak.worker.runner import UnitKind, WorkUnit

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.config import Settings
    from sodbreak.models.project import ProjectConfig
    from sodbreak.projects.catalog import ProjectCatalog
    from sodbreak.storage.base import RecordStore

__all__ = [
    "DEAD_WORKER_ERROR",
    "DISPATCHER_ID",
    "JOB_LABEL_ROLE",
    "SCRUBBED_NAMES",
    "SCRUBBED_SUFFIXES",
    "DispatchReport",
    "Dispatcher",
    "JobLauncher",
    "JobSpec",
    "KubernetesLauncher",
    "RecordingLauncher",
    "RunningJob",
    "build_job",
    "job_name",
    "scrub_environment",
    "unit_slug",
]

LOGGER = logging.getLogger(__name__)

#: The worker id the dispatcher's heartbeat carries. The model owns the value, because the
#: dashboard reads the fleet from it.
DISPATCHER_ID = DISPATCHER_WORKER_ID

#: What a stage that died with its worker says. ``owner`` is the worker id the lease named.
DEAD_WORKER_ERROR = (
    "the worker {owner} that held this issue stopped reporting before the stage finished, "
    "so the dispatcher released the lease and closed the cycle"
)

#: The label value that marks a Job as one the dispatcher started.
JOB_LABEL_ROLE = "unit"

#: Environment names ending with these are dropped by :func:`scrub_environment`, beside
#: every secret field's own variable.
SCRUBBED_SUFFIXES = ("_TOKEN", "_SECRET", "_PASSWORD", "_DEPLOY_KEY")

#: Environment names dropped by :func:`scrub_environment` whatever their shape. The git
#: credential helper's variable, and the Bedrock bearer token, which a model call does not
#: read from the environment once the provider is built.
SCRUBBED_NAMES = frozenset({"SODBREAK_GIT_TOKEN", "AWS_BEARER_TOKEN_BEDROCK"})

#: The label keys every Job carries.
_LABEL_NAME = "app.kubernetes.io/name"
_LABEL_ROLE = "sodbreak.dev/role"
_LABEL_PROJECT = "sodbreak.dev/project"
_LABEL_UNIT = "sodbreak.dev/unit"
_LABEL_KIND = "sodbreak.dev/kind"
_LABEL_ISSUE = "sodbreak.dev/issue"

_UNSAFE = re.compile(r"[^a-z0-9-]+")


def unit_slug(unit_id: str) -> str:
    """Render one unit id as the label value its Job carries.

    A label value is what the dispatcher reads back off a running Job, so the same function
    renders the label and the value it is compared with.

    :param unit_id: The issue key, ask id, or target id.
    :returns: A lowercase label value of at most 63 characters.
    """
    return _UNSAFE.sub("-", unit_id.lower())[:63].strip("-") or "unit"


def job_name(project_id: str, unit: WorkUnit) -> str:
    """Build the deterministic Job name for one unit.

    Kubernetes wants a DNS label of at most 63 characters. An issue key or an ask id does
    not always fit, so the readable part is slugged and cut, and a six character hash of the
    full identity is appended so two units that cut to the same slug still get two names.

    :param project_id: The project.
    :param unit: The unit.
    :returns: The name.
    """
    digest = hashlib.sha256(f"{project_id}:{unit.label()}".encode()).hexdigest()[:6]
    slug = _UNSAFE.sub("-", f"{project_id}-{unit.kind.value}-{unit.id}".lower()).strip("-")
    head = slug[: 63 - len("sodbreak-") - 7].rstrip("-")
    return f"sodbreak-{head}-{digest}"


@dataclass(frozen=True, slots=True)
class JobSpec:
    """One Job the dispatcher wants on the cluster.

    :ivar name: The Job name, from :func:`job_name`.
    :ivar project_id: The project the unit belongs to.
    :ivar unit: The unit.
    :ivar args: The ``sodbreak`` arguments the container runs.
    :ivar issue: The issue the unit works in the branch of, when it works in one. An issue
        unit names itself; an ask names the issue of its cycle. The Job carries it as a label,
        so the next run sees which issues have a Job without reading the store.
    """

    name: str
    project_id: str
    unit: WorkUnit
    args: tuple[str, ...]
    issue: str | None = None

    @property
    def labels(self) -> dict[str, str]:
        """Return the labels the Job and its pod carry.

        :returns: The labels.
        """
        labels = {
            _LABEL_NAME: "sodbreak",
            _LABEL_ROLE: JOB_LABEL_ROLE,
            _LABEL_PROJECT: self.project_id,
            _LABEL_KIND: self.unit.kind.value,
            _LABEL_UNIT: unit_slug(self.unit.id),
        }
        if self.issue:
            labels[_LABEL_ISSUE] = unit_slug(self.issue)
        return labels


@dataclass(frozen=True, slots=True)
class RunningJob:
    """One Job the cluster holds, running or finished and not yet reaped.

    :ivar name: The Job name.
    :ivar project_id: The project, from the label.
    :ivar kind: The unit kind, from the label.
    :ivar unit: The slugged unit id, from the label.
    :ivar finished: Whether the Job has succeeded or failed.
    :ivar age_seconds: How long since it was created.
    :ivar issue: The slugged issue key the Job works in the branch of, from the label.
        Empty for a score or a groom.
    """

    name: str
    project_id: str
    kind: str
    unit: str
    finished: bool = False
    age_seconds: float = 0.0
    issue: str = ""


class JobLauncher(Protocol):
    """What the dispatcher needs from a cluster."""

    def running(self) -> list[RunningJob]:
        """List every Job the dispatcher started that is still on the cluster.

        :returns: The Jobs, finished ones included until they are reaped.
        """
        ...

    def launch(self, spec: JobSpec) -> None:
        """Create one Job.

        :param spec: What to create.
        """
        ...

    def reap(self, *, older_than_seconds: float) -> int:
        """Delete finished Jobs older than the given age.

        :param older_than_seconds: The age.
        :returns: How many were deleted.
        """
        ...


@dataclass(slots=True)
class RecordingLauncher:
    """A launcher for tests and dry runs. It remembers rather than creates.

    :ivar jobs: What :meth:`running` answers.
    :ivar launched: Every spec passed to :meth:`launch`, in order.
    :ivar reaped: Every age passed to :meth:`reap`.
    :ivar printer: Called with one line per launch, for a dry run at a terminal.
    """

    jobs: list[RunningJob] = field(default_factory=list)
    launched: list[JobSpec] = field(default_factory=list)
    reaped: list[float] = field(default_factory=list)
    printer: Callable[[str], None] | None = None

    def running(self) -> list[RunningJob]:
        """Answer the scripted Jobs.

        :returns: The Jobs.
        """
        return list(self.jobs)

    def launch(self, spec: JobSpec) -> None:
        """Remember one spec.

        :param spec: What would have been created.
        """
        self.launched.append(spec)
        if self.printer is not None:
            self.printer(f"would start {spec.name}: sodbreak {' '.join(spec.args)}")

    def reap(self, *, older_than_seconds: float) -> int:
        """Remember the age and delete nothing.

        :param older_than_seconds: The age.
        :returns: Zero.
        """
        self.reaped.append(older_than_seconds)
        return 0


def build_job(
    spec: JobSpec,
    template: dict[str, Any],
    *,
    namespace: str,
    deadline_seconds: int,
    ttl_seconds: int,
) -> dict[str, Any]:
    """Build the Job manifest for one unit from the chart's template.

    The template is the pod shape the chart rendered: ``image``, ``imagePullPolicy``,
    ``serviceAccountName``, ``resources``, ``securityContext``, ``podSecurityContext``,
    ``envFrom``, ``nodeSelector``, ``tolerations``, and ``env``. Everything that is a
    property of the design rather than of a deployment is fixed here: one attempt, never a
    restart, a deadline, a time to live, no service account token, an ``emptyDir`` for
    ``var`` and ``/tmp``, and no docker socket.

    :param spec: The unit.
    :param template: The pod shape from the chart.
    :param namespace: Where the Job lives.
    :param deadline_seconds: ``activeDeadlineSeconds``.
    :param ttl_seconds: ``ttlSecondsAfterFinished``.
    :returns: The manifest, as plain mappings the Kubernetes client accepts.
    """
    container: dict[str, Any] = {
        "name": "worker",
        "image": template.get("image", "sodbreak-worker:local"),
        "imagePullPolicy": template.get("imagePullPolicy", "IfNotPresent"),
        # The image sets a CMD and no ENTRYPOINT, so `args` alone would be exec'd as the
        # program. The command names the binary and the arguments follow it.
        "command": ["sodbreak"],
        "args": [*spec.args, "--text-logs"],
        "envFrom": template.get("envFrom", []),
        "env": [
            *template.get("env", []),
            {"name": "SODBREAK_WORKER__OWNER", "value": spec.name},
        ],
        "volumeMounts": [
            {"name": "tmp", "mountPath": "/tmp"},
            {"name": "var", "mountPath": template.get("varPath", "/app/var")},
        ],
    }
    if template.get("resources"):
        container["resources"] = template["resources"]
    if template.get("securityContext"):
        container["securityContext"] = template["securityContext"]
    pod: dict[str, Any] = {
        "restartPolicy": "Never",
        "automountServiceAccountToken": False,
        "containers": [container],
        "volumes": [{"name": "tmp", "emptyDir": {}}, {"name": "var", "emptyDir": {}}],
    }
    for key in ("serviceAccountName", "nodeSelector", "tolerations", "affinity"):
        if template.get(key):
            pod[key] = template[key]
    if template.get("podSecurityContext"):
        pod["securityContext"] = template["podSecurityContext"]
    if template.get("initContainers"):
        pod["initContainers"] = template["initContainers"]
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": spec.name, "namespace": namespace, "labels": spec.labels},
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": deadline_seconds,
            "ttlSecondsAfterFinished": ttl_seconds,
            "template": {"metadata": {"labels": spec.labels}, "spec": pod},
        },
    }


class KubernetesLauncher:
    """The launcher that talks to a real cluster.

    The ``kubernetes`` client is imported late, because it is part of the ``cluster`` extra
    and a laptop running ``sodbreak dispatch --dry-run`` need not carry it. In a pod the
    service account configuration is loaded; outside one, the kubeconfig.

    :ivar namespace: Where the Jobs live.
    :ivar template: The pod shape from the chart.
    :ivar deadline_seconds: ``activeDeadlineSeconds`` on every Job.
    :ivar ttl_seconds: ``ttlSecondsAfterFinished`` on every Job.
    """

    def __init__(
        self,
        *,
        namespace: str,
        template: dict[str, Any],
        deadline_seconds: int,
        ttl_seconds: int,
    ) -> None:
        """Connect to the cluster.

        :param namespace: Where the Jobs live.
        :param template: The pod shape from the chart.
        :param deadline_seconds: ``activeDeadlineSeconds`` on every Job.
        :param ttl_seconds: ``ttlSecondsAfterFinished`` on every Job.
        :raises RuntimeError: The ``kubernetes`` package is not installed.
        """
        try:
            from kubernetes import client, config
            from kubernetes.config.config_exception import ConfigException
        except ImportError as exc:  # pragma: no cover - the extra is absent in this build
            raise RuntimeError(
                "sodbreak dispatch needs the kubernetes client. Install sodbreak[cluster]."
            ) from exc
        try:
            config.load_incluster_config()
        except ConfigException:  # pragma: no cover - a laptop rather than a pod
            config.load_kube_config()
        self.namespace = namespace
        self.template = template
        self.deadline_seconds = deadline_seconds
        self.ttl_seconds = ttl_seconds
        self._batch = client.BatchV1Api()

    def running(self) -> list[RunningJob]:  # pragma: no cover - needs a cluster
        """List every Job the dispatcher started.

        :returns: The Jobs, finished ones included.
        """
        selector = f"{_LABEL_NAME}=sodbreak,{_LABEL_ROLE}={JOB_LABEL_ROLE}"
        now = dt.datetime.now(tz=dt.UTC)
        found: list[RunningJob] = []
        for job in self._batch.list_namespaced_job(self.namespace, label_selector=selector).items:
            labels = job.metadata.labels or {}
            status = job.status
            finished = bool((status.succeeded or 0) or (status.failed or 0))
            created = job.metadata.creation_timestamp
            age = (now - created).total_seconds() if created is not None else 0.0
            found.append(
                RunningJob(
                    name=job.metadata.name,
                    project_id=labels.get(_LABEL_PROJECT, ""),
                    kind=labels.get(_LABEL_KIND, ""),
                    unit=labels.get(_LABEL_UNIT, ""),
                    finished=finished,
                    age_seconds=age,
                    issue=labels.get(_LABEL_ISSUE, ""),
                )
            )
        return found

    def launch(self, spec: JobSpec) -> None:  # pragma: no cover - needs a cluster
        """Create one Job.

        :param spec: What to create.
        """
        body = build_job(
            spec,
            self.template,
            namespace=self.namespace,
            deadline_seconds=self.deadline_seconds,
            ttl_seconds=self.ttl_seconds,
        )
        self._batch.create_namespaced_job(self.namespace, body)

    def reap(self, *, older_than_seconds: float) -> int:  # pragma: no cover - needs a cluster
        """Delete finished Jobs older than the given age.

        :param older_than_seconds: The age.
        :returns: How many were deleted.
        """
        deleted = 0
        for job in self.running():
            if job.finished and job.age_seconds > older_than_seconds:
                self._batch.delete_namespaced_job(
                    job.name, self.namespace, propagation_policy="Background"
                )
                deleted += 1
        return deleted


@dataclass(slots=True)
class DispatchReport:
    """What one dispatcher run did.

    :ivar launched: The Jobs started, in order.
    :ivar in_flight: How many Jobs were already running when the run began.
    :ivar skipped: Why each project that could not be served was skipped, by project id.
    :ivar reaped: How many finished Jobs were deleted.
    :ivar projects: The projects the run considered.
    :ivar waiting: Units that were outstanding and left for the next run, by project id.
    :ivar recovered: Issues whose lapsed lease was released, so they queue again.
    """

    launched: list[JobSpec] = field(default_factory=list)
    in_flight: int = 0
    skipped: dict[str, str] = field(default_factory=dict)
    reaped: int = 0
    projects: list[str] = field(default_factory=list)
    waiting: dict[str, int] = field(default_factory=dict)
    recovered: list[str] = field(default_factory=list)

    def summary(self) -> str:
        """Render the run as one line.

        :returns: The line.
        """
        parts = [f"launched {len(self.launched)}", f"{self.in_flight} in flight"]
        if self.waiting:
            parts.append(f"{sum(self.waiting.values())} waiting")
        if self.recovered:
            parts.append("recovered " + ", ".join(self.recovered))
        if self.skipped:
            parts.append(
                "skipped " + ", ".join(f"{k}: {v}" for k, v in sorted(self.skipped.items()))
            )
        return ", ".join(parts)


@dataclass(slots=True)
class Dispatcher:
    """One run of the dispatcher, over the project catalog and a cluster.

    :ivar catalog: The project catalog.
    :ivar settings: The platform settings. Each project's own settings are derived from it.
    :ivar launcher: The cluster.
    :ivar records: The record store the heartbeat and the queues live in.
    :ivar now: The clock, replaceable in a test.
    """

    catalog: ProjectCatalog
    settings: Settings
    launcher: JobLauncher
    records: RecordStore
    now: Callable[[], dt.datetime] = lambda: dt.datetime.now(tz=dt.UTC)
    #: Builds the work queue for one project. ``None`` builds the real one over a Jira
    #: client. A test supplies one that reaches no Jira.
    queue_for: Callable[[ProjectConfig, Settings], Any] | None = None

    def run_once(self) -> DispatchReport:
        """Refresh every project, list the outstanding units, and start the Jobs.

        :returns: What happened.
        """
        report = DispatchReport()
        dispatch = self.settings.dispatch
        try:
            self.catalog.seed_from_settings(by=DISPATCHER_ID)
        except Exception as exc:
            LOGGER.warning("the first project could not be seeded: %s", exc)
        projects = [p for p in self.catalog.list(enabled_only=True) if p.can_run()]
        report.projects = [p.id for p in projects]

        jobs = self.launcher.running()
        live = [job for job in jobs if not job.finished]
        report.in_flight = len(live)
        busy = {(job.project_id, job.kind, job.unit) for job in jobs}
        per_project = {project.id: 0 for project in projects}
        for job in live:
            per_project[job.project_id] = per_project.get(job.project_id, 0) + 1
        groomed = {job.project_id for job in jobs if job.kind == UnitKind.GROOM.value}

        queues: dict[str, list[WorkUnit]] = {}
        for project in projects:
            try:
                queues[project.id] = self._units_for(
                    project,
                    groomed=project.id in groomed,
                    report=report,
                    live=[job for job in live if job.project_id == project.id],
                )
            except Exception as exc:
                reason = f"{type(exc).__name__}: {exc}"
                LOGGER.error(
                    "project %s cannot be served, so the dispatcher skips it: %s",
                    project.id,
                    reason,
                )
                report.skipped[project.id] = reason

        total = len(live)
        caps = {
            project.id: project.max_jobs or dispatch.max_jobs_per_project for project in projects
        }
        remaining = {pid: list(units) for pid, units in queues.items()}
        progress = True
        while progress and total < dispatch.max_jobs:
            progress = False
            for pid in sorted(remaining):
                units = remaining[pid]
                while units:
                    unit = units.pop(0)
                    spec = self._spec(pid, unit)
                    key = (pid, spec.labels[_LABEL_KIND], spec.labels[_LABEL_UNIT])
                    if key in busy:
                        continue
                    if per_project.get(pid, 0) >= caps.get(pid, dispatch.max_jobs_per_project):
                        units.insert(0, unit)
                        break
                    self.launcher.launch(spec)
                    report.launched.append(spec)
                    busy.add(key)
                    per_project[pid] = per_project.get(pid, 0) + 1
                    total += 1
                    progress = True
                    break
                if total >= dispatch.max_jobs:
                    break
        report.waiting = {pid: len(units) for pid, units in remaining.items() if units}

        report.reaped = self.launcher.reap(older_than_seconds=float(dispatch.keep_finished_seconds))
        self._write_heartbeat(report)
        LOGGER.info("dispatcher finished: %s", report.summary())
        return report

    def _units_for(
        self,
        project: ProjectConfig,
        *,
        groomed: bool,
        report: DispatchReport,
        live: list[RunningJob],
    ) -> list[WorkUnit]:
        """List what one project has outstanding, in the order a poll would take it.

        One issue gets one Job at a time, whatever the Job runs. A turn works in the same
        branch as a cycle and takes no issue lease, so the lease alone would let a turn Job
        and an issue Job push to one branch from two pods. A polling worker never had the
        problem, because it runs one unit after another. The dispatcher keeps the same
        rule by hand: an ask on an issue's cycle and that issue never leave one run
        together, an issue whose turn Job is in flight waits, and an ask whose issue Job is
        in flight waits.

        :param project: The project.
        :param groomed: Whether a groom Job for it is still on the cluster.
        :param report: The run's report, which records every lease this recovers.
        :param live: The project's Jobs still running on the cluster.
        :raises ForgeAuthError: The project's forge credentials cannot work.
        :returns: Asks, then issues, then scores, then a groom when nothing else waits.
        """
        settings = self.catalog.settings_for(project)
        held = {secret.name for secret in self.catalog.secrets(project).names()}
        ForgeAccess.resolve(settings, held).require()
        if self.queue_for is not None:
            queue = self.queue_for(project, settings)
        else:
            client = JiraClient.from_settings(settings)
            queue = WorkQueue.from_settings(
                settings, client=client, records=self.records, owner=DISPATCHER_ID
            )
        queue.refresh()
        for item in queue.expired():
            owner = item.lease.owner if item.lease is not None else "nobody"
            LOGGER.info(
                "the lease %s held on %s lapsed, so it returns to the queue", owner, item.key
            )
            queue.release(item.key)
            report.recovered.append(item.key)
            self._fail_orphaned_cycles(project.id, item.key, owner)
        units: list[WorkUnit] = []
        # Issues, as label slugs, that a Job in flight or a unit of this run already works on.
        taken = {job.issue for job in live if not job.finished and job.issue}
        asks = ContinuationQueue(records=self.records, project_id=project.id)
        for ask in asks.waiting():
            key = self._cycle_item(ask.cycle_id)
            if key is not None and unit_slug(key) in taken:
                LOGGER.info("the ask %s waits, because %s has a Job already", ask.id, key)
                continue
            if not self._cycle_is_free(queue, ask.cycle_id):
                continue
            units.append(WorkUnit(kind=UnitKind.ASK, id=ask.id, issue=key))
            if key is not None:
                taken.add(unit_slug(key))
        for item in queue.claimable():
            if unit_slug(item.key) in taken:
                LOGGER.info("%s waits, because a turn on its last cycle goes first", item.key)
                continue
            units.append(WorkUnit(kind=UnitKind.ISSUE, id=item.key, issue=item.key))
        scores = ScoreRequestQueue(records=self.records, project_id=project.id)
        units.extend(WorkUnit(kind=UnitKind.SCORE, id=ask.target_id) for ask in scores.waiting())
        if not units and not groomed:
            units.append(WorkUnit(kind=UnitKind.GROOM, id="groom"))
        return units

    def _fail_orphaned_cycles(self, project_id: str, issue_key: str, owner: str) -> list[str]:
        """Close every cycle still marked running on an issue whose lease lapsed.

        The worker that held the lease is gone, so no stage of that cycle will ever write
        again. Left alone the cycle reads ``running`` on the dashboard forever and keeps an
        ask on it waiting, because :meth:`_cycle_is_free` reads the item, not the cycle, and
        the item is queued again. The cycle and its running stage become ``failed`` with a
        sentence that names the dead worker.

        :param project_id: The project.
        :param issue_key: The issue whose lease was released.
        :param owner: The worker id that held the lease.
        :returns: The cycle ids this closed.
        """
        now = self.now()
        closed: list[str] = []
        for record in self.records.query_status(CycleStatus.RUNNING.value):
            if record.kind is not RecordKind.CYCLE:
                continue
            try:
                cycle = Cycle.model_validate(record.data)
            except ValueError:
                continue
            if cycle.project_id != project_id or cycle.work_item_key != issue_key:
                continue
            cycle.status = CycleStatus.FAILED
            cycle.finished_at = now
            self.records.put(
                record.bumped(
                    data=cycle.model_dump(mode="json", exclude={"stages"}),
                    status=cycle.status.value,
                )
            )
            error = DEAD_WORKER_ERROR.format(owner=owner)
            for stage_record in self.records.query(record.pk, sk_prefix=stage_prefix()):
                try:
                    stage = StageRecord.model_validate(stage_record.data)
                except ValueError:
                    continue
                if stage.status is not StageStatus.RUNNING:
                    continue
                stage.status = StageStatus.FAILED
                stage.finished_at = now
                stage.error = error
                self.records.put(stage_record.bumped(data=stage.model_dump(mode="json")))
            LOGGER.info("cycle %s on %s is closed as failed: %s", cycle.id, issue_key, error)
            closed.append(cycle.id)
        return closed

    def _cycle_item(self, cycle_id: str) -> str | None:
        """Read the issue one cycle worked on.

        :param cycle_id: The cycle.
        :returns: The issue key, or ``None`` when the cycle is absent or ran on no issue.
        """
        pk, sk = cycle_key(cycle_id)
        found = self.records.get(pk, sk)
        if found is None:
            return None
        try:
            cycle = Cycle.model_validate(found.data)
        except ValueError:
            return None
        return cycle.work_item_key or None

    def _cycle_is_free(self, queue: WorkQueue, cycle_id: str) -> bool:
        """Report whether no cycle is running in the worktree an ask would use.

        :param queue: The project's work queue.
        :param cycle_id: The cycle the ask names.
        :returns: True when the ask may start.
        """
        key = self._cycle_item(cycle_id)
        if key is None:
            return True
        held = queue.stored(key)
        if held is None:
            return True
        return held[0].status not in (WorkItemStatus.LEASED, WorkItemStatus.RUNNING)

    def _spec(self, project_id: str, unit: WorkUnit) -> JobSpec:
        """Build the Job for one unit.

        :param project_id: The project.
        :param unit: The unit.
        :returns: The spec.
        """
        flag = {
            UnitKind.ISSUE: ("--issue", unit.id),
            UnitKind.ASK: ("--ask", unit.id),
            UnitKind.SCORE: ("--score", unit.id),
            UnitKind.GROOM: ("--groom",),
        }[unit.kind]
        args = ("worker", "--project", project_id, "--ephemeral", *flag)
        return JobSpec(
            name=job_name(project_id, unit),
            project_id=project_id,
            unit=unit,
            args=args,
            issue=unit.issue,
        )

    def _write_heartbeat(self, report: DispatchReport) -> None:
        """Write the dispatcher's heartbeat, and never raise doing it.

        :param report: What the run did.
        """
        beat = WorkerHeartbeat(
            worker_id=DISPATCHER_ID,
            state=WorkerState.IDLE,
            interval_seconds=float(self.settings.dispatch.schedule_seconds),
            polls=1,
            cycles=0,
            projects=report.projects,
            note=report.summary(),
            updated_at=self.now(),
        )
        pk, sk = worker_key(DISPATCHER_ID)
        try:
            self.records.put(
                Record(pk=pk, sk=sk, kind=RecordKind.WORKER, data=beat.model_dump(mode="json"))
            )
        except StorageError as exc:
            LOGGER.warning("the dispatcher could not write its heartbeat: %s", exc)


def scrub_environment(environ: dict[str, str] | None = None) -> list[str]:
    """Drop the platform credentials from the process environment.

    An ephemeral worker runs the Act agent in its own pod with the local sandbox, so the
    agent's shell inherits this process's environment. Every client that needs a credential
    was built before this runs and holds its value in memory, so nothing below the worker
    needs the variables again. The model provider keys stay, because pydantic-ai reads them
    at request time for the worker's own calls.

    :param environ: The mapping to scrub. ``None`` scrubs ``os.environ``.
    :returns: The names that were removed, sorted.
    """
    target = os.environ if environ is None else environ
    removed: list[str] = []
    secret_vars = {f"SODBREAK_{name.upper()}" for name in SECRET_FIELD_NAMES}
    for name in list(target):
        upper = name.upper()
        if upper in secret_vars or upper in SCRUBBED_NAMES or upper.endswith(SCRUBBED_SUFFIXES):
            if upper.endswith("_API_KEY"):
                continue
            del target[name]
            removed.append(name)
    return sorted(removed)


def load_template(text: str) -> dict[str, Any]:
    """Parse the Job template the chart rendered.

    :param text: The JSON text, or empty.
    :raises ValueError: The text is not a JSON object.
    :returns: The template, or an empty mapping for empty text.
    """
    if not text.strip():
        return {}
    loaded = json.loads(text)
    if not isinstance(loaded, dict):
        raise ValueError("dispatch.job_template has to be a JSON object")
    return loaded
