"""The dispatcher: one ephemeral worker Job per unit of outstanding work.

Every test runs the dispatcher over a scripted queue per project and a recording launcher,
so no Jira and no cluster is reached. The lease, the caps, the order, and the heartbeat are
what matter, and each has a test.
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

from sodbreak.loop.continuations import ContinuationQueue
from sodbreak.loop.scoring_requests import ScoreRequestQueue
from sodbreak.models.cycle import Cycle, CycleStatus, Stage, StageRecord, StageStatus
from sodbreak.models.project import ProjectConfig
from sodbreak.models.work import Lease, WorkItem, WorkItemStatus
from sodbreak.models.worker import WorkerHeartbeat
from sodbreak.projects.catalog import ProjectCatalog
from sodbreak.projects.secrets import generate_key
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import cycle_key, stage_key, stage_prefix, worker_key
from sodbreak.storage.memory import MemoryRecordStore
from sodbreak.targets.registry import TargetRegistry
from sodbreak.worker.dispatch import (
    DEAD_WORKER_ERROR,
    DISPATCHER_ID,
    Dispatcher,
    JobSpec,
    RecordingLauncher,
    RunningJob,
    build_job,
    job_name,
    load_template,
    scrub_environment,
    unit_slug,
)
from sodbreak.worker.runner import UnitKind, WorkUnit
from test_worker import make_settings

if TYPE_CHECKING:
    from pathlib import Path

    from sodbreak.config import Settings

SECRETS_KEY = generate_key()
NOW = dt.datetime(2026, 12, 31, 12, 0, tzinfo=dt.UTC)


def project(project_id: str, key: str, **extra: Any) -> ProjectConfig:
    """Build one project the dispatcher can serve.

    :param project_id: The project id.
    :param key: The Jira project key.
    :param extra: Anything else on the record, such as ``max_jobs``.
    :returns: The project.
    """
    return ProjectConfig(
        id=project_id,
        jira={"url": "https://x.atlassian.net", "project_key": key, "epic": f"{key}-1"},
        forge={"org": "acme", "repo": project_id},
        **extra,
    )


def item(key: str, *, project_id: str, status: WorkItemStatus = WorkItemStatus.QUEUED) -> WorkItem:
    """Build one stored work item.

    :param key: The Jira issue key.
    :param project_id: The project.
    :param status: Its status.
    :returns: The item.
    """
    return WorkItem(
        key=key, summary=f"do {key}", project_id=project_id, status=status, jira_created_at=NOW
    )


def store_cycle(
    records: MemoryRecordStore, cycle_id: str, key: str | None, status: CycleStatus
) -> None:
    """Write one cycle record the way the engine does.

    :param records: The store.
    :param cycle_id: The cycle id.
    :param key: The issue it ran on, or ``None``.
    :param status: Its status, which also goes on the record for the status index.
    """
    pk, sk = cycle_key(cycle_id)
    cycle = Cycle(id=cycle_id, project_id="alpha", maturity=1, status=status, work_item_key=key)
    records.put(
        Record(
            pk=pk,
            sk=sk,
            kind=RecordKind.CYCLE,
            data=cycle.model_dump(mode="json", exclude={"stages"}),
            status=status.value,
        )
    )


@dataclass
class ScriptedQueue:
    """Stand in for one project's work queue. It reaches no Jira.

    :ivar claimable_items: What :meth:`claimable` answers.
    :ivar expired_items: What :meth:`expired` answers, once.
    :ivar held: What :meth:`stored` answers, by key.
    :ivar refreshed: How many times :meth:`refresh` ran.
    :ivar released: Every key :meth:`release` was asked for.
    """

    claimable_items: list[WorkItem] = field(default_factory=list)
    expired_items: list[WorkItem] = field(default_factory=list)
    held: dict[str, WorkItem] = field(default_factory=dict)
    refreshed: int = 0
    released: list[str] = field(default_factory=list)

    def refresh(self, jql: str | None = None) -> list[WorkItem]:
        self.refreshed += 1
        return list(self.claimable_items)

    def expired(self, *, limit: int | None = None) -> list[WorkItem]:
        found, self.expired_items = self.expired_items, []
        return found

    def release(self, issue_key: str) -> WorkItem | None:
        self.released.append(issue_key)
        return None

    def claimable(self, *, limit: int | None = None) -> list[WorkItem]:
        return list(self.claimable_items)

    def stored(self, issue_key: str) -> tuple[WorkItem, int] | None:
        found = self.held.get(issue_key)
        return None if found is None else (found, 1)


@pytest.fixture
def records() -> MemoryRecordStore:
    return MemoryRecordStore()


@pytest.fixture
def settings(no_config_file: Path) -> Settings:
    return make_settings(
        storage={"backend": "memory"},
        secrets_key=SECRETS_KEY,
        github_token="not-a-real-github-token",
        dispatch={"max_jobs": 4, "max_jobs_per_project": 2, "keep_finished_seconds": 600},
    )


@pytest.fixture
def catalog(records: MemoryRecordStore, settings: Settings) -> ProjectCatalog:
    return ProjectCatalog(records=records, settings=settings, library=TargetRegistry([]))


def dispatcher(
    catalog: ProjectCatalog,
    settings: Settings,
    records: MemoryRecordStore,
    queues: dict[str, ScriptedQueue],
    launcher: RecordingLauncher | None = None,
) -> tuple[Dispatcher, RecordingLauncher]:
    """Build a dispatcher over scripted queues and a recording launcher.

    :param catalog: The catalog.
    :param settings: The platform settings.
    :param records: The record store.
    :param queues: One scripted queue per project id.
    :param launcher: The launcher. ``None`` builds an empty recording one.
    :returns: The dispatcher and its launcher.
    """
    launcher = launcher if launcher is not None else RecordingLauncher()
    built = Dispatcher(
        catalog=catalog,
        settings=settings,
        launcher=launcher,
        records=records,
        now=lambda: NOW,
        queue_for=lambda config, _settings: queues.setdefault(config.id, ScriptedQueue()),
    )
    return built, launcher


class TestTheJobName:
    def test_it_is_deterministic_and_fits_a_dns_label(self) -> None:
        unit = WorkUnit(kind=UnitKind.ISSUE, id="SOD-412")
        first = job_name("alpha", unit)
        assert first == job_name("alpha", unit)
        assert first.startswith("sodbreak-alpha-issue-sod-412-")
        assert len(first) <= 63
        assert first == first.lower()

    def test_a_long_id_is_cut_and_still_unique(self) -> None:
        long_a = WorkUnit(kind=UnitKind.ASK, id="c-" + "a" * 80 + "1")
        long_b = WorkUnit(kind=UnitKind.ASK, id="c-" + "a" * 80 + "2")
        assert len(job_name("alpha", long_a)) <= 63
        assert job_name("alpha", long_a) != job_name("alpha", long_b)

    def test_two_projects_never_share_a_name(self) -> None:
        unit = WorkUnit(kind=UnitKind.GROOM, id="groom")
        assert job_name("alpha", unit) != job_name("beta", unit)


class TestOneRun:
    def test_one_job_per_unit_in_poll_order(
        self, catalog: ProjectCatalog, settings: Settings, records: MemoryRecordStore
    ) -> None:
        """Asks first, then issues, then scores, as a poll would take them."""
        catalog.create(project("alpha", "ALP", max_jobs=3), by="t")
        pk, sk = cycle_key("cy-1")
        records.put(
            Record(
                pk=pk,
                sk=sk,
                kind=RecordKind.CYCLE,
                data=Cycle(
                    id="cy-1", project_id="alpha", maturity=1, status=CycleStatus.DONE
                ).model_dump(mode="json"),
            )
        )
        ask = ContinuationQueue(records=records, project_id="alpha").ask("cy-1", "again")
        ScoreRequestQueue(records=records, project_id="alpha").ask("zen-flat")
        queue = ScriptedQueue(claimable_items=[item("ALP-7", project_id="alpha")])
        built, launcher = dispatcher(catalog, settings, records, {"alpha": queue})
        report = built.run_once()
        assert [spec.unit.label() for spec in launcher.launched] == [
            f"ask:{ask.id}",
            "issue:ALP-7",
            "score:zen-flat",
        ]
        assert launcher.launched[1].args == (
            "worker",
            "--project",
            "alpha",
            "--ephemeral",
            "--issue",
            "ALP-7",
        )
        assert queue.refreshed == 1
        assert report.waiting == {}
        assert report.projects == ["alpha"]

    def test_the_cluster_cap_fills_round_robin(
        self, catalog: ProjectCatalog, settings: Settings, records: MemoryRecordStore
    ) -> None:
        """Four slots, two projects with three issues each: two from each, two left waiting."""
        catalog.create(project("alpha", "ALP"), by="t")
        catalog.create(project("beta", "BET"), by="t")
        queues = {
            "alpha": ScriptedQueue(
                claimable_items=[item(f"ALP-{n}", project_id="alpha") for n in (1, 2, 3)]
            ),
            "beta": ScriptedQueue(
                claimable_items=[item(f"BET-{n}", project_id="beta") for n in (1, 2, 3)]
            ),
        }
        built, launcher = dispatcher(catalog, settings, records, queues)
        report = built.run_once()
        launched = [spec.unit.id for spec in launcher.launched]
        assert launched == ["ALP-1", "BET-1", "ALP-2", "BET-2"]
        assert report.waiting == {"alpha": 1, "beta": 1}

    def test_the_project_cap_holds_a_busy_project_back(
        self, catalog: ProjectCatalog, settings: Settings, records: MemoryRecordStore
    ) -> None:
        catalog.create(project("alpha", "ALP"), by="t")
        queue = ScriptedQueue(
            claimable_items=[item(f"ALP-{n}", project_id="alpha") for n in (1, 2, 3)]
        )
        built, launcher = dispatcher(catalog, settings, records, {"alpha": queue})
        report = built.run_once()
        assert [spec.unit.id for spec in launcher.launched] == ["ALP-1", "ALP-2"]
        assert report.waiting == {"alpha": 1}

    def test_a_project_record_raises_its_own_cap(
        self, catalog: ProjectCatalog, settings: Settings, records: MemoryRecordStore
    ) -> None:
        catalog.create(project("alpha", "ALP", max_jobs=3), by="t")
        queue = ScriptedQueue(
            claimable_items=[item(f"ALP-{n}", project_id="alpha") for n in (1, 2, 3)]
        )
        built, launcher = dispatcher(catalog, settings, records, {"alpha": queue})
        built.run_once()
        assert len(launcher.launched) == 3

    def test_jobs_in_flight_count_against_the_caps_and_are_not_repeated(
        self, catalog: ProjectCatalog, settings: Settings, records: MemoryRecordStore
    ) -> None:
        catalog.create(project("alpha", "ALP"), by="t")
        running = RunningJob(name="x", project_id="alpha", kind="issue", unit="alp-1")
        queue = ScriptedQueue(
            claimable_items=[
                item("ALP-1", project_id="alpha"),
                item("ALP-2", project_id="alpha"),
                item("ALP-3", project_id="alpha"),
            ]
        )
        launcher = RecordingLauncher(jobs=[running])
        built, launcher = dispatcher(catalog, settings, records, {"alpha": queue}, launcher)
        report = built.run_once()
        assert [spec.unit.id for spec in launcher.launched] == ["ALP-2"]
        assert report.in_flight == 1

    def test_an_expired_lease_is_released_first(
        self, catalog: ProjectCatalog, settings: Settings, records: MemoryRecordStore
    ) -> None:
        catalog.create(project("alpha", "ALP"), by="t")
        lapsed = item("ALP-9", project_id="alpha", status=WorkItemStatus.LEASED).model_copy(
            update={
                "lease": Lease(
                    owner="dead",
                    acquired_at=NOW - dt.timedelta(hours=3),
                    expires_at=NOW - dt.timedelta(hours=1),
                )
            }
        )
        queue = ScriptedQueue(expired_items=[lapsed])
        built, _launcher = dispatcher(catalog, settings, records, {"alpha": queue})
        report = built.run_once()
        assert queue.released == ["ALP-9"]
        assert report.recovered == ["ALP-9"]
        assert "recovered ALP-9" in report.summary()

    def test_the_cycle_a_dead_worker_left_running_is_closed_as_failed(
        self, catalog: ProjectCatalog, settings: Settings, records: MemoryRecordStore
    ) -> None:
        """The dashboard would read ``running`` forever, and an ask on it would wait forever.

        The cycle on the released issue closes as failed at the dispatcher's clock, its
        running stage carries the sentence naming the dead worker, and a cycle on another
        issue, or one already finished, is left alone.
        """
        catalog.create(project("alpha", "ALP"), by="t")
        dead = Lease(
            owner="sodbreak-worker-1",
            acquired_at=NOW - dt.timedelta(hours=3),
            expires_at=NOW - dt.timedelta(hours=1),
        )
        lapsed = item("ALP-9", project_id="alpha", status=WorkItemStatus.RUNNING).model_copy(
            update={"lease": dead}
        )

        store_cycle(records, "cy-orphan", "ALP-9", CycleStatus.RUNNING)
        store_cycle(records, "cy-other", "ALP-2", CycleStatus.RUNNING)
        store_cycle(records, "cy-older", "ALP-9", CycleStatus.FAILED)
        for index, (stage, status) in enumerate(
            ((Stage.PLAN, StageStatus.DONE), (Stage.ACT, StageStatus.RUNNING))
        ):
            pk, sk = stage_key("cy-orphan", index, stage.value)
            stage_record = StageRecord(
                cycle_id="cy-orphan", index=index, stage=stage, status=status
            )
            records.put(
                Record(
                    pk=pk, sk=sk, kind=RecordKind.STAGE, data=stage_record.model_dump(mode="json")
                )
            )

        queue = ScriptedQueue(expired_items=[lapsed])
        built, _launcher = dispatcher(catalog, settings, records, {"alpha": queue})
        built.run_once()

        def read_cycle(cycle_id: str) -> Cycle:
            found = records.get(*cycle_key(cycle_id))
            assert found is not None
            return Cycle.model_validate(found.data)

        orphan = read_cycle("cy-orphan")
        assert orphan.status is CycleStatus.FAILED
        assert orphan.finished_at == NOW
        assert records.get(*cycle_key("cy-orphan")).status == "failed"
        assert read_cycle("cy-other").status is CycleStatus.RUNNING
        assert read_cycle("cy-older").finished_at is None
        pk, _sk = cycle_key("cy-orphan")
        stages = [
            StageRecord.model_validate(record.data)
            for record in records.query(pk, sk_prefix=stage_prefix())
        ]
        by_stage = {stage.stage: stage for stage in stages}
        assert by_stage[Stage.PLAN].status is StageStatus.DONE
        assert by_stage[Stage.ACT].status is StageStatus.FAILED
        assert by_stage[Stage.ACT].finished_at == NOW
        assert by_stage[Stage.ACT].error == DEAD_WORKER_ERROR.format(owner="sodbreak-worker-1")
        assert "sodbreak-worker-1" in (by_stage[Stage.ACT].error or "")

    def test_an_idle_project_grooms_once(
        self, catalog: ProjectCatalog, settings: Settings, records: MemoryRecordStore
    ) -> None:
        catalog.create(project("alpha", "ALP"), by="t")
        built, launcher = dispatcher(catalog, settings, records, {"alpha": ScriptedQueue()})
        built.run_once()
        assert [spec.unit.label() for spec in launcher.launched] == ["groom:groom"]
        assert launcher.launched[0].args[-1] == "--groom"

    def test_a_groom_job_still_on_the_cluster_stops_another(
        self, catalog: ProjectCatalog, settings: Settings, records: MemoryRecordStore
    ) -> None:
        catalog.create(project("alpha", "ALP"), by="t")
        done = RunningJob(name="g", project_id="alpha", kind="groom", unit="groom", finished=True)
        launcher = RecordingLauncher(jobs=[done])
        built, launcher = dispatcher(
            catalog, settings, records, {"alpha": ScriptedQueue()}, launcher
        )
        built.run_once()
        assert launcher.launched == []

    def test_an_ask_on_a_busy_issue_waits(
        self, catalog: ProjectCatalog, settings: Settings, records: MemoryRecordStore
    ) -> None:
        catalog.create(project("alpha", "ALP"), by="t")
        pk, sk = cycle_key("cy-1")
        cycle = Cycle(
            id="cy-1",
            project_id="alpha",
            maturity=1,
            status=CycleStatus.DONE,
            work_item_key="ALP-1",
        )
        records.put(Record(pk=pk, sk=sk, kind=RecordKind.CYCLE, data=cycle.model_dump(mode="json")))
        ContinuationQueue(records=records, project_id="alpha").ask("cy-1", "again")
        queue = ScriptedQueue(
            held={"ALP-1": item("ALP-1", project_id="alpha", status=WorkItemStatus.RUNNING)}
        )
        built, launcher = dispatcher(catalog, settings, records, {"alpha": queue})
        built.run_once()
        assert [spec.unit.kind for spec in launcher.launched] == [UnitKind.GROOM]

    def test_an_ask_and_its_issue_never_leave_one_run_together(
        self, catalog: ProjectCatalog, settings: Settings, records: MemoryRecordStore
    ) -> None:
        """A turn takes no issue lease, so the dispatcher is what keeps the two apart.

        The ask goes first, as a poll would take it, and the issue waits for the next run.
        An issue the ask's cycle did not touch is unaffected.
        """
        catalog.create(project("alpha", "ALP", max_jobs=3), by="t")
        store_cycle(records, "cy-1", "ALP-1", CycleStatus.FAILED)
        ask = ContinuationQueue(records=records, project_id="alpha").ask("cy-1", "again")
        queue = ScriptedQueue(
            claimable_items=[item("ALP-1", project_id="alpha"), item("ALP-2", project_id="alpha")],
            held={"ALP-1": item("ALP-1", project_id="alpha")},
        )
        built, launcher = dispatcher(catalog, settings, records, {"alpha": queue})
        built.run_once()
        assert [spec.unit.label() for spec in launcher.launched] == [
            f"ask:{ask.id}",
            "issue:ALP-2",
        ]

    def test_an_issue_waits_while_a_turn_on_it_is_in_flight(
        self, catalog: ProjectCatalog, settings: Settings, records: MemoryRecordStore
    ) -> None:
        """The Job for the ask carries the ask id alone; the store leads back to the issue."""
        catalog.create(project("alpha", "ALP", max_jobs=3), by="t")
        store_cycle(records, "cy-1", "ALP-1", CycleStatus.FAILED)
        asks = ContinuationQueue(records=records, project_id="alpha")
        ask = asks.ask("cy-1", "again")
        assert asks.claim_one(ask.id, by="job") is not None
        running = RunningJob(
            name="a", project_id="alpha", kind="ask", unit=unit_slug(ask.id), issue="alp-1"
        )
        queue = ScriptedQueue(
            claimable_items=[item("ALP-1", project_id="alpha"), item("ALP-2", project_id="alpha")]
        )
        launcher = RecordingLauncher(jobs=[running])
        built, launcher = dispatcher(catalog, settings, records, {"alpha": queue}, launcher)
        built.run_once()
        assert [spec.unit.id for spec in launcher.launched] == ["ALP-2"]

    def test_an_ask_waits_while_its_issue_job_is_in_flight(
        self, catalog: ProjectCatalog, settings: Settings, records: MemoryRecordStore
    ) -> None:
        """Before the Job claims the lease the item still reads queued, so the Job list rules."""
        catalog.create(project("alpha", "ALP"), by="t")
        store_cycle(records, "cy-1", "ALP-1", CycleStatus.FAILED)
        ContinuationQueue(records=records, project_id="alpha").ask("cy-1", "again")
        running = RunningJob(
            name="i", project_id="alpha", kind="issue", unit="alp-1", issue="alp-1"
        )
        queue = ScriptedQueue(held={"ALP-1": item("ALP-1", project_id="alpha")})
        launcher = RecordingLauncher(jobs=[running])
        built, launcher = dispatcher(catalog, settings, records, {"alpha": queue}, launcher)
        built.run_once()
        assert [spec.unit.kind for spec in launcher.launched] == [UnitKind.GROOM]

    def test_the_job_carries_the_issue_it_works_in_as_a_label(
        self, catalog: ProjectCatalog, settings: Settings, records: MemoryRecordStore
    ) -> None:
        """An ask names the issue of its cycle; a score or a groom names none."""
        catalog.create(project("alpha", "ALP", max_jobs=3), by="t")
        store_cycle(records, "cy-1", "ALP-1", CycleStatus.FAILED)
        ContinuationQueue(records=records, project_id="alpha").ask("cy-1", "again")
        ScoreRequestQueue(records=records, project_id="alpha").ask("zen-flat")
        queue = ScriptedQueue(claimable_items=[item("ALP-2", project_id="alpha")])
        built, launcher = dispatcher(catalog, settings, records, {"alpha": queue})
        built.run_once()
        issues = [spec.labels.get("sodbreak.dev/issue") for spec in launcher.launched]
        assert issues == ["alp-1", "alp-2", None]

    def test_a_project_whose_forge_cannot_work_is_skipped_with_the_sentence(
        self, catalog: ProjectCatalog, settings: Settings, records: MemoryRecordStore
    ) -> None:
        """No Bitbucket token exists anywhere, so the Bitbucket project cannot push."""
        catalog.create(project("alpha", "ALP"), by="t")
        bad = project("beta", "BET")
        bad = bad.model_copy(update={"forge": bad.forge.model_copy(update={"kind": "bitbucket"})})
        catalog.create(bad, by="t")
        queues = {"alpha": ScriptedQueue(), "beta": ScriptedQueue()}
        built, launcher = dispatcher(catalog, settings, records, queues)
        report = built.run_once()
        assert "beta" in report.skipped
        assert "BITBUCKET_TOKEN" in report.skipped["beta"]
        assert [spec.project_id for spec in launcher.launched] == ["alpha"]
        assert queues["beta"].refreshed == 0

    def test_a_project_that_cannot_run_is_not_considered(
        self, catalog: ProjectCatalog, settings: Settings, records: MemoryRecordStore
    ) -> None:
        catalog.create(ProjectConfig(id="quiet", forge={"org": "acme", "repo": "quiet"}), by="t")
        built, launcher = dispatcher(catalog, settings, records, {})
        report = built.run_once()
        assert report.projects == []
        assert launcher.launched == []

    def test_the_heartbeat_names_the_run_and_the_reap_uses_the_setting(
        self, catalog: ProjectCatalog, settings: Settings, records: MemoryRecordStore
    ) -> None:
        catalog.create(project("alpha", "ALP"), by="t")
        queue = ScriptedQueue(claimable_items=[item("ALP-1", project_id="alpha")])
        built, launcher = dispatcher(catalog, settings, records, {"alpha": queue})
        report = built.run_once()
        found = records.get(*worker_key(DISPATCHER_ID))
        assert found is not None
        beat = WorkerHeartbeat.model_validate(found.data)
        assert beat.worker_id == DISPATCHER_ID
        assert beat.projects == ["alpha"]
        assert beat.interval_seconds == 300.0
        assert beat.note == report.summary()
        assert "launched 1" in beat.note
        assert launcher.reaped == [600.0]


class TestTheManifest:
    def test_the_fixed_fields_are_fixed(self) -> None:
        spec = JobSpec(
            name="sodbreak-alpha-issue-alp-1-abcdef",
            project_id="alpha",
            unit=WorkUnit(kind=UnitKind.ISSUE, id="ALP-1"),
            args=("worker", "--project", "alpha", "--ephemeral", "--issue", "ALP-1"),
        )
        template = {
            "image": "sodbreak-worker:local",
            "serviceAccountName": "sodbreak",
            "envFrom": [{"configMapRef": {"name": "sodbreak"}}],
            "resources": {"limits": {"memory": "2Gi"}},
            "securityContext": {"runAsNonRoot": True},
            "nodeSelector": {"pool": "jobs"},
        }
        body = build_job(
            spec, template, namespace="sodbreak", deadline_seconds=7200, ttl_seconds=3600
        )
        assert body["kind"] == "Job"
        assert body["metadata"]["name"] == spec.name
        assert body["metadata"]["labels"]["sodbreak.dev/unit"] == "alp-1"
        job = body["spec"]
        assert job["backoffLimit"] == 0
        assert job["activeDeadlineSeconds"] == 7200
        assert job["ttlSecondsAfterFinished"] == 3600
        pod = job["template"]["spec"]
        assert pod["restartPolicy"] == "Never"
        assert pod["automountServiceAccountToken"] is False
        assert pod["serviceAccountName"] == "sodbreak"
        assert pod["nodeSelector"] == {"pool": "jobs"}
        assert {volume["name"] for volume in pod["volumes"]} == {"tmp", "var"}
        assert all("hostPath" not in volume for volume in pod["volumes"])
        container = pod["containers"][0]
        assert container["command"] == ["sodbreak"]
        assert container["args"] == [*spec.args, "--text-logs"]
        assert container["envFrom"] == template["envFrom"]
        assert container["resources"] == template["resources"]
        assert {"name": "SODBREAK_WORKER__OWNER", "value": spec.name} in container["env"]
        assert json.dumps(body)

    def test_an_empty_template_still_builds(self) -> None:
        spec = JobSpec(
            name="n",
            project_id="p",
            unit=WorkUnit(kind=UnitKind.GROOM, id="groom"),
            args=("worker",),
        )
        body = build_job(spec, {}, namespace="d", deadline_seconds=60, ttl_seconds=0)
        assert body["spec"]["template"]["spec"]["containers"][0]["image"] == "sodbreak-worker:local"

    def test_the_template_parses_or_refuses(self) -> None:
        assert load_template("") == {}
        assert load_template('{"image": "x"}') == {"image": "x"}
        with pytest.raises(ValueError, match="JSON object"):
            load_template("[1, 2]")


class TestTheScrub:
    def test_every_credential_goes_and_the_model_keys_stay(self) -> None:
        environ = {
            "SODBREAK_JIRA_TOKEN": "x",
            "SODBREAK_GITHUB_TOKEN": "x",
            "SODBREAK_FORGE_DEPLOY_KEY": "x",
            "SODBREAK_SECRETS_KEY": "x",
            "SODBREAK_WEB_SECRET_KEY": "x",
            "SODBREAK_GIT_TOKEN": "x",
            "AWS_BEARER_TOKEN_BEDROCK": "x",
            "ANTHROPIC_API_KEY": "keep",
            "SODBREAK_JIRA_URL": "keep",
            "PATH": "keep",
        }
        removed = scrub_environment(environ)
        assert set(removed) == {
            "SODBREAK_JIRA_TOKEN",
            "SODBREAK_GITHUB_TOKEN",
            "SODBREAK_FORGE_DEPLOY_KEY",
            "SODBREAK_SECRETS_KEY",
            "SODBREAK_WEB_SECRET_KEY",
            "SODBREAK_GIT_TOKEN",
            "AWS_BEARER_TOKEN_BEDROCK",
        }
        assert set(environ) == {"ANTHROPIC_API_KEY", "SODBREAK_JIRA_URL", "PATH"}
