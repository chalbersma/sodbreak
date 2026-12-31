"""The platform pages and endpoints: the project list, the queue, and the admin writes.

Every test here runs as the dev user, who is a platform admin, over the seeded store. The
role walk in ``tests/test_web_security.py`` covers who else may reach these routes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
import time_machine

from sodbreak.models.auth import Role, UserKind
from sodbreak.models.cycle import CycleStatus
from sodbreak.models.project import ProjectConfig
from sodbreak.storage.memory import MemoryBlobStore, MemoryRecordStore
from sodbreak.web.context import EXTENSION_KEY
from test_web_api import DEV_USER, PREFIX, make_app
from test_web_reader import (
    CYCLE_ID,
    ISSUE_KEY,
    OPEN_QUESTION_ID,
    PROJECT_ID,
    SEEDED_NOW,
    make_cycle,
    make_registry,
    put_cycle,
    seed,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from flask import Flask
    from flask.testing import FlaskClient


@pytest.fixture(autouse=True)
def seeded_clock() -> Iterator[time_machine.Coordinates]:
    with time_machine.travel(SEEDED_NOW, tick=False) as traveller:
        yield traveller


@pytest.fixture
def records() -> MemoryRecordStore:
    return MemoryRecordStore()


@pytest.fixture
def app(records: MemoryRecordStore, no_config_file: Any) -> Flask:
    blobs = MemoryBlobStore()
    seed(records, blobs)
    return make_app(records, blobs, make_registry())


@pytest.fixture
def client(app: Flask) -> FlaskClient:
    return app.test_client()


def catalog_of(app: Flask) -> Any:
    return app.extensions[EXTENSION_KEY].catalog


def users_of(app: Flask) -> Any:
    return app.extensions[EXTENSION_KEY].users


class TestThePlatformDashboard:
    def test_the_root_lists_the_seeded_project(self, client: FlaskClient) -> None:
        body = client.get("/").text
        assert PROJECT_ID in body
        assert f"/p/{PROJECT_ID}/" in body
        assert "Create a project" in body

    def test_a_card_carries_the_numbers_a_person_wants(self, client: FlaskClient) -> None:
        body = client.get("/").text
        assert CYCLE_ID in body
        assert "open questions" in body

    def test_a_second_project_gets_its_own_card(self, app: Flask, client: FlaskClient) -> None:
        catalog_of(app).create(ProjectConfig(id="beta", name="Beta"), by="test")
        body = client.get("/").text
        assert "Beta" in body
        assert "/p/beta/" in body

    def test_a_disabled_project_shows_for_an_admin_with_a_tag(
        self, app: Flask, client: FlaskClient
    ) -> None:
        catalog_of(app).create(ProjectConfig(id="beta", enabled=False), by="test")
        body = client.get("/").text
        assert "beta" in body
        assert "disabled" in body

    def test_the_header_offers_the_switcher_with_two_projects(
        self, app: Flask, client: FlaskClient
    ) -> None:
        catalog_of(app).create(ProjectConfig(id="beta", name="Beta"), by="test")
        body = client.get(f"/p/{PROJECT_ID}/").text
        assert "switch" in body
        assert "/p/beta/" in body

    def test_the_header_offers_no_switcher_with_one_project(self, client: FlaskClient) -> None:
        assert "switch" not in client.get(f"/p/{PROJECT_ID}/").text

    def test_a_project_page_carries_both_bars(self, client: FlaskClient) -> None:
        """The lower bar is what says which links change when the project does."""
        body = client.get(f"/p/{PROJECT_ID}/").text
        assert 'class="bar platform"' in body
        assert 'class="bar scope"' in body
        platform, scope = body.split('class="bar scope"', 1)
        assert "/queue/" in platform
        assert f"/p/{PROJECT_ID}/cycles/" not in platform
        assert f"/p/{PROJECT_ID}/cycles/" in scope

    def test_a_platform_page_carries_the_platform_bar_alone(self, client: FlaskClient) -> None:
        """Outside a project there is no project to scope a second bar to."""
        body = client.get("/queue/").text
        assert 'class="bar platform"' in body
        assert 'class="bar scope"' not in body


class TestThePlatformQueue:
    def test_the_page_lists_the_live_rows_with_their_project(
        self, app: Flask, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        """The seeded cycles are finished, so a running one is written for the sweep."""
        put_cycle(records, make_cycle("cy-live", status=CycleStatus.RUNNING))
        body = client.get("/queue/").text
        assert "cy-live" in body
        assert CYCLE_ID not in body
        assert ISSUE_KEY in body
        assert "Should the agent push" in body
        assert f"/p/{PROJECT_ID}/cycles/cy-live" in body

    def test_a_second_project_adds_its_rows(self, app: Flask, client: FlaskClient) -> None:
        catalog_of(app).create(ProjectConfig(id="beta", name="Beta"), by="test")
        body = client.get("/queue/").text
        assert ISSUE_KEY in body

    def test_the_endpoint_returns_the_same_gathering(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        put_cycle(records, make_cycle("cy-live", status=CycleStatus.RUNNING))
        body = client.get(f"{PREFIX}/queue").get_json()
        assert body["projects"] == [PROJECT_ID]
        assert [cycle["id"] for cycle in body["cycles"]] == ["cy-live"]
        assert [item["key"] for item in body["work"]] == [ISSUE_KEY]
        assert [question["id"] for question in body["questions"]] == [OPEN_QUESTION_ID]
        assert all(row["project_id"] == PROJECT_ID for row in body["work"])


class TestTheProjectEndpoints:
    def test_the_list_names_every_visible_project(self, app: Flask, client: FlaskClient) -> None:
        catalog_of(app).create(ProjectConfig(id="beta", name="Beta"), by="test")
        body = client.get(f"{PREFIX}/projects").get_json()
        assert [project["id"] for project in body] == ["beta", PROJECT_ID]
        assert body[0]["name"] == "Beta"

    def test_one_project_reads_without_its_members_or_secrets(self, client: FlaskClient) -> None:
        body = client.get(f"{PREFIX}/projects/{PROJECT_ID}").get_json()
        assert body["id"] == PROJECT_ID
        assert body["maturity"] == 2
        assert "acl" not in body
        assert "secrets" not in body

    def test_an_unknown_project_is_a_404(self, client: FlaskClient) -> None:
        assert client.get(f"{PREFIX}/projects/ghost").status_code == 404

    def test_the_members_endpoint_lists_the_acl(self, app: Flask, client: FlaskClient) -> None:
        catalog_of(app).grant(PROJECT_ID, "you@example.com", Role.ACTOR, by="test")
        body = client.get(f"{PREFIX}/projects/{PROJECT_ID}/members").get_json()
        assert body == [{"user_id": "you@example.com", "role": "actor"}]


class TestCreatingAProject:
    def test_the_form_renders(self, client: FlaskClient) -> None:
        body = client.get("/admin/projects/new").text
        assert "Create the project" in body

    def test_a_post_creates_the_project_and_its_owner(
        self, app: Flask, client: FlaskClient
    ) -> None:
        response = client.post(
            "/admin/projects/new",
            data={"project_id": "beta", "name": "Beta", "owner": "Owner@Example.com"},
        )
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/p/beta/settings/")
        created = catalog_of(app).require("beta")
        assert created.name == "Beta"
        assert created.acl == {"owner@example.com": Role.OWNER}
        assert created.created_by == DEV_USER
        assert users_of(app).get("owner@example.com") is not None

    def test_no_owner_makes_the_admin_the_owner(self, app: Flask, client: FlaskClient) -> None:
        client.post("/admin/projects/new", data={"project_id": "beta", "name": "", "owner": ""})
        assert catalog_of(app).require("beta").acl == {DEV_USER: Role.OWNER}

    def test_a_bad_id_is_refused_with_a_sentence(self, client: FlaskClient) -> None:
        response = client.post("/admin/projects/new", data={"project_id": "Not Valid", "owner": ""})
        assert response.status_code == 400
        assert "id" in response.text

    def test_a_duplicate_id_is_refused(self, client: FlaskClient) -> None:
        response = client.post("/admin/projects/new", data={"project_id": PROJECT_ID, "owner": ""})
        assert response.status_code == 400
        assert "already exists" in response.text


class TestTheUsersSection:
    def test_the_platform_settings_page_lists_the_users(
        self, app: Flask, client: FlaskClient
    ) -> None:
        users_of(app).ensure("you@example.com", by="test")
        body = client.get("/settings/").text
        assert "you@example.com" in body
        assert "Make admin" in body

    def test_an_admin_adds_a_user_ahead_of_their_login(
        self, app: Flask, client: FlaskClient
    ) -> None:
        response = client.post("/admin/users", data={"user_id": "New@Example.com"})
        assert response.status_code == 302
        assert users_of(app).get("new@example.com") is not None

    def test_a_service_principal_is_recognized_by_its_prefix(
        self, app: Flask, client: FlaskClient
    ) -> None:
        client.post("/admin/users", data={"user_id": "svc:ci"})
        assert users_of(app).require("svc:ci").kind is UserKind.SERVICE

    def test_the_admin_flag_toggles(self, app: Flask, client: FlaskClient) -> None:
        users_of(app).ensure("you@example.com", by="test")
        client.post("/admin/users/admin", data={"user_id": "you@example.com"})
        assert users_of(app).require("you@example.com").is_admin
        client.post("/admin/users/admin", data={"user_id": "you@example.com"})
        assert not users_of(app).require("you@example.com").is_admin

    def test_an_admin_cannot_change_their_own_flag_here(
        self, app: Flask, client: FlaskClient
    ) -> None:
        users_of(app).ensure(DEV_USER, by="test")
        client.post("/admin/users/admin", data={"user_id": DEV_USER})
        body = client.get("/settings/").text
        assert "cannot change your own admin flag" in body

    def test_disabling_closes_the_sessions(self, app: Flask, client: FlaskClient) -> None:
        ctx = app.extensions[EXTENSION_KEY]
        ctx.users.ensure("you@example.com", by="test")
        ctx.sessions.open("you@example.com")
        client.post("/admin/users/disabled", data={"user_id": "you@example.com"})
        assert ctx.users.require("you@example.com").disabled
        assert ctx.sessions.live("you@example.com") == []
        client.post("/admin/users/disabled", data={"user_id": "you@example.com"})
        assert not ctx.users.require("you@example.com").disabled

    def test_a_reset_forgets_the_pinned_subject(self, app: Flask, client: FlaskClient) -> None:
        from sodbreak.auth.identity import Claims

        users_of(app).upsert_on_login(Claims(subject="sub-1", email="you@example.com"))
        client.post("/admin/users/subject", data={"user_id": "you@example.com"})
        assert users_of(app).require("you@example.com").subject is None

    def test_an_unknown_user_flashes_the_reason(self, client: FlaskClient) -> None:
        client.post("/admin/users/admin", data={"user_id": "ghost@example.com"})
        assert "no user" in client.get("/settings/").text

    def test_the_page_lists_the_projects_too(self, client: FlaskClient) -> None:
        body = client.get("/settings/").text
        assert f"/p/{PROJECT_ID}/settings/" in body
        assert "project secrets" in body


class TestTheSpendPages:
    """A platform admin reads what a project spent, and a billing job reads the CSV."""

    @staticmethod
    def land(records: MemoryRecordStore, usd: float = 2.5) -> None:
        from sodbreak.loop.spend import SpendLedger
        from sodbreak.models.usage import Usage

        SpendLedger(records, PROJECT_ID).add(
            Usage(usd=usd, requests=3, input_tokens=1000, output_tokens=100), kind="cycle"
        )

    def test_the_dashboard_card_shows_the_month_to_an_admin(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        self.land(records)
        body = client.get("/").text
        assert "spend, 30 days" in body
        assert "$2.50" in body
        assert f"/admin/projects/{PROJECT_ID}/spend/" in body

    def test_the_platform_settings_list_the_month(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        self.land(records)
        body = client.get("/settings/").text
        assert "Spend, 30 days" in body
        assert "$2.50" in body

    def test_the_spend_page_lists_the_days_and_draws_the_chart(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        self.land(records)
        body = client.get(f"/admin/projects/{PROJECT_ID}/spend/").text
        assert "spend-chart" in body
        assert "$2.5000" in body
        assert "<th>cycles</th>" in body
        assert "CSV for billing" in body

    def test_an_empty_window_says_so(self, client: FlaskClient) -> None:
        body = client.get(f"/admin/projects/{PROJECT_ID}/spend/?days=7").text
        assert "No run has landed in this window" in body
        assert "spend-chart" not in body

    def test_the_csv_carries_one_header_and_one_row_per_day(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        self.land(records)
        response = client.get(f"/admin/projects/{PROJECT_ID}/spend/?format=csv")
        assert response.mimetype == "text/csv"
        assert "attachment" in response.headers["Content-Disposition"]
        lines = response.text.strip().splitlines()
        assert lines[0].startswith("project_id,day,usd,input_tokens")
        assert lines[0].endswith("cycle,turn,errand,score,rebase")
        assert len(lines) == 2
        assert lines[1].startswith(f"{PROJECT_ID},")
        assert ",2.500000," in lines[1]

    def test_an_unknown_project_is_a_404(self, client: FlaskClient) -> None:
        assert client.get("/admin/projects/nope/spend/").status_code == 404

    def test_a_bad_window_falls_back_to_the_default(self, client: FlaskClient) -> None:
        assert client.get(f"/admin/projects/{PROJECT_ID}/spend/?days=lots").status_code == 200


class TestTheWorkersList:
    """The platform settings page lists every heartbeat, which in cronjob mode is the Jobs."""

    def test_the_page_lists_the_dispatcher_and_a_job(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        from sodbreak.models.worker import DISPATCHER_WORKER_ID, WorkerHeartbeat, WorkerState
        from sodbreak.storage.base import Record, RecordKind
        from sodbreak.storage.keys import worker_key

        for beat in (
            WorkerHeartbeat(
                worker_id=DISPATCHER_WORKER_ID,
                state=WorkerState.IDLE,
                interval_seconds=300.0,
                note="launched 1, 1 in flight",
                projects=[PROJECT_ID],
                updated_at=SEEDED_NOW,
            ),
            WorkerHeartbeat(
                worker_id="sodbreak-sodbreak-issue-sod-1-abc123",
                state=WorkerState.RUNNING,
                interval_seconds=30.0,
                issue_key="SOD-1",
                project_id=PROJECT_ID,
                updated_at=SEEDED_NOW,
            ),
        ):
            pk, sk = worker_key(beat.worker_id)
            records.put(
                Record(pk=pk, sk=sk, kind=RecordKind.WORKER, data=beat.model_dump(mode="json"))
            )
        body = client.get("/settings/").text
        assert "<h2>Workers</h2>" in body
        assert "dispatcher" in body
        assert "launched 1, 1 in flight" in body
        assert "sodbreak-sodbreak-issue-sod-1-abc123" in body
        assert "SOD-1" in body
        assert "Jobs cap" in body

    def test_the_seeded_worker_is_listed(self, client: FlaskClient) -> None:
        """The seed writes one ordinary worker heartbeat, and the table carries it."""
        body = client.get("/settings/").text
        assert "<h2>Workers</h2>" in body
        assert "<th>Last wrote</th>" in body
        assert "No worker has ever written a heartbeat" not in body
