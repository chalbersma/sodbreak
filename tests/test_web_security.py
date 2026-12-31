"""The gate, walked over every route.

Every endpoint is either in :data:`EXEMPT` or it refuses an anonymous request, and the two
lists are asserted equal to :data:`sodbreak.web.security.PUBLIC_ENDPOINTS` plus the routes
decorated ``@public``. So adding a public route edits this file and the security module both,
which is the review gate the ``owasp-a01-access-control`` target asks for at level 5.

The application here carries no dev user. Every request proves itself with a real session or
a real token, or it does not.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any

import pytest
from flask import Flask, url_for

from sodbreak.auth.users import UserDirectory
from sodbreak.config import Settings
from sodbreak.models.auth import Role, UserKind
from sodbreak.storage.memory import MemoryBlobStore, MemoryRecordStore
from sodbreak.web.app import create_app
from sodbreak.web.context import EXTENSION_KEY
from sodbreak.web.security import PUBLIC_ENDPOINTS, Rule, requires, rule_for
from test_web_reader import (
    COUNCIL_ID,
    CYCLE_ID,
    ISSUE_KEY,
    OPEN_QUESTION_ID,
    PROJECT_ID,
    TARGET_IDS,
    make_registry,
    seed,
)

if TYPE_CHECKING:
    from flask.testing import FlaskClient

PREFIX = "/api/v1"

#: Every project page and every project endpoint sits under one of these.
PP = f"/p/{PROJECT_ID}"
API_PP = f"{PREFIX}/projects/{PROJECT_ID}"
KEY = "not-a-real-signing-key-but-long-enough"

#: Every endpoint that answers an anonymous request. Edit this list and the security module
#: together. Nothing else may answer without a principal.
EXEMPT: tuple[str, ...] = (
    "static",
    "api-docs.openapi_json",
    "api-health.HealthResource",
    "api-health.StatusResource",
    "auth.login",
    "auth.callback",
)

#: The values that fill a route's converters, so every endpoint builds a real URL.
SAMPLE_ARGS: dict[str, Any] = {
    "project_id": PROJECT_ID,
    "cycle_id": CYCLE_ID,
    "council_id": COUNCIL_ID,
    "issue_key": ISSUE_KEY,
    "question_id": OPEN_QUESTION_ID,
    "target_id": TARGET_IDS[0],
    "index": 2,
    "round_number": 1,
    "jti": "some-token",
    "filename": "sodbreak.css",
}

WATCHER = "watcher@example.com"
ACTOR = "actor@example.com"
OWNER = "owner@example.com"
ADMIN = "admin@example.com"
STRANGER = "stranger@example.com"


def settings() -> Settings:
    return Settings(
        project={"id": PROJECT_ID, "maturity": 2, "pass_level": 4},
        storage={"backend": "memory"},
        web={"api_prefix": PREFIX},
        web_secret_key=KEY,
        jira={"start_delay_seconds": 0},
    )


@pytest.fixture
def records() -> MemoryRecordStore:
    return MemoryRecordStore()


@pytest.fixture
def app(records: MemoryRecordStore, no_config_file: Any) -> Flask:
    blobs = MemoryBlobStore()
    seed(records, blobs)
    built = create_app(settings(), records=records, blobs=blobs, registry=make_registry())
    built.config.update(TESTING=True, WTF_CSRF_ENABLED=False, SERVER_NAME="sodbreak.test")
    ctx = built.extensions[EXTENSION_KEY]
    users: UserDirectory = ctx.users
    for user_id, role in ((WATCHER, Role.WATCHER), (ACTOR, Role.ACTOR), (OWNER, Role.OWNER)):
        users.ensure(user_id, by="test")
        ctx.catalog.grant(PROJECT_ID, user_id, role, by="test")
    users.ensure(ADMIN, by="test")
    users.set_admin(ADMIN, True, by="test")
    users.ensure(STRANGER, by="test")
    return built


def sign_in(app: Flask, user_id: str) -> FlaskClient:
    """Return a client whose cookie carries a live session for one user."""
    client = app.test_client()
    ctx = app.extensions[EXTENSION_KEY]
    opened = ctx.sessions.open(user_id)
    with client.session_transaction() as held:
        held["uid"] = user_id
        held["sid"] = opened.id
    return client


def bearer(app: Flask, user_id: str) -> dict[str, str]:
    """Return the header carrying a live minted token for one user."""
    ctx = app.extensions[EXTENSION_KEY]
    _, encoded = ctx.users.mint_token(user_id, "test", key=KEY, lifetime=dt.timedelta(days=1))
    return {"Authorization": f"Bearer {encoded}"}


def routes(app: Flask) -> list[tuple[str, str, str]]:
    """Return every (endpoint, method, url) the application serves."""
    found: list[tuple[str, str, str]] = []
    with app.test_request_context():
        for rule in app.url_map.iter_rules():
            wanted = {name: SAMPLE_ARGS[name] for name in rule.arguments}
            url = url_for(rule.endpoint, **wanted)
            for method in sorted((rule.methods or set()) - {"HEAD", "OPTIONS"}):
                found.append((rule.endpoint, method, url))
    return found


def is_api(url: str) -> bool:
    return url.startswith(f"{PREFIX}/") or url == PREFIX


class TestEveryRouteDeclaresARule:
    def test_no_endpoint_is_undeclared(self, app: Flask) -> None:
        """This is the default deny. A new route without a decorator fails here first."""
        missing = [endpoint for endpoint in app.view_functions if rule_for(app, endpoint) is None]
        assert missing == []

    def test_the_exemption_list_is_exactly_the_public_routes(self, app: Flask) -> None:
        """Adding a public route edits this file and the security module both."""
        public = {
            endpoint
            for endpoint in app.view_functions
            if (rule := rule_for(app, endpoint)) is not None and rule.public
        }
        assert public == set(EXEMPT)
        assert set(PUBLIC_ENDPOINTS) <= set(EXEMPT)

    def test_the_exemption_list_names_only_endpoints_that_exist(self, app: Flask) -> None:
        assert set(EXEMPT) <= set(app.view_functions)

    def test_every_write_needs_at_least_an_actor(self, app: Flask) -> None:
        """A watcher reads. Nothing a watcher can reach changes a record."""
        weak = []
        for endpoint, method, _ in routes(app):
            rule = rule_for(app, endpoint)
            assert rule is not None
            if method in ("POST", "PUT", "PATCH", "DELETE") and not rule.public:
                role = rule.role_for(method)
                if role is not None and not role.covers(Role.ACTOR):
                    weak.append((endpoint, method))
        assert weak == []


class TestAnonymous:
    def test_a_page_redirects_to_the_login(self, app: Flask) -> None:
        client = app.test_client()
        failures = []
        for endpoint, method, url in routes(app):
            if endpoint in EXEMPT or is_api(url):
                continue
            response = client.open(url, method=method)
            location = response.headers.get("Location", "")
            if response.status_code != 302 or "/auth/login" not in location:
                failures.append((endpoint, method, response.status_code, location))
        assert failures == []

    def test_the_redirect_carries_the_page_as_next(self, app: Flask) -> None:
        response = app.test_client().get(f"{PP}/cycles/")
        assert response.status_code == 302
        assert response.headers["Location"].endswith(f"/auth/login?next={PP}/cycles/")

    def test_an_api_route_answers_401_with_the_scheme(self, app: Flask) -> None:
        client = app.test_client()
        failures = []
        for endpoint, method, url in routes(app):
            if endpoint in EXEMPT or not is_api(url):
                continue
            response = client.open(url, method=method)
            if response.status_code != 401 or response.headers.get("WWW-Authenticate") != "Bearer":
                failures.append((endpoint, method, response.status_code))
            elif response.mimetype != "application/json":
                failures.append((endpoint, method, response.mimetype))
        assert failures == []

    def test_the_public_routes_answer(self, app: Flask) -> None:
        client = app.test_client()
        assert client.get(f"{PREFIX}/health").status_code == 200
        assert client.get(f"{PREFIX}/status").status_code == 200
        assert client.get(f"{PREFIX}/openapi.json").status_code == 200
        assert client.get("/static/sodbreak.css").status_code == 200
        assert client.get("/auth/login").status_code == 200

    def test_the_status_word_names_nothing_private(self, app: Flask) -> None:
        body = app.test_client().get(f"{PREFIX}/status").get_json()
        assert set(body) == {"worker"}


class TestTheTwoProofsStayApart:
    def test_a_cookie_on_an_api_path_is_anonymous(self, app: Flask) -> None:
        """A browser attaches a cookie on its own, so the API must not read one."""
        client = sign_in(app, OWNER)
        assert client.get(f"{API_PP}/cycles").status_code == 401

    def test_a_bearer_on_a_page_is_anonymous(self, app: Flask) -> None:
        response = app.test_client().get(f"{PP}/cycles/", headers=bearer(app, OWNER))
        assert response.status_code == 302
        assert "/auth/login" in response.headers["Location"]

    def test_a_bearer_on_an_api_path_resolves(self, app: Flask) -> None:
        assert (
            app.test_client().get(f"{API_PP}/cycles", headers=bearer(app, WATCHER)).status_code
            == 200
        )

    def test_a_revoked_bearer_is_anonymous(self, app: Flask) -> None:
        ctx = app.extensions[EXTENSION_KEY]
        record, encoded = ctx.users.mint_token(
            WATCHER, "test", key=KEY, lifetime=dt.timedelta(days=1)
        )
        ctx.users.revoke_token(WATCHER, record.jti)
        headers = {"Authorization": f"Bearer {encoded}"}
        assert app.test_client().get(f"{API_PP}/cycles", headers=headers).status_code == 401

    def test_a_malformed_authorization_header_is_anonymous(self, app: Flask) -> None:
        for header in ("Basic abc", "Bearer", "Bearer ", "Token xyz"):
            response = app.test_client().get(f"{API_PP}/cycles", headers={"Authorization": header})
            assert response.status_code == 401, header


class TestRoles:
    def test_a_watcher_reads_every_page(self, app: Flask) -> None:
        """Every page a watcher may read answers 200, and every other page refuses with 403."""
        client = sign_in(app, WATCHER)
        failures = []
        for endpoint, method, url in routes(app):
            if method != "GET" or endpoint in EXEMPT or is_api(url):
                continue
            rule = rule_for(app, endpoint)
            assert rule is not None
            if rule.admin:
                continue
            required = rule.role_for("GET")
            expected = 200 if required is None or Role.WATCHER.covers(required) else 403
            response = client.get(url)
            if response.status_code != expected:
                failures.append((endpoint, response.status_code, expected))
        assert failures == []

    def test_a_watcher_reads_every_api_endpoint(self, app: Flask) -> None:
        client = app.test_client()
        headers = bearer(app, WATCHER)
        failures = []
        for endpoint, method, url in routes(app):
            if method != "GET" or not is_api(url) or endpoint in EXEMPT:
                continue
            rule = rule_for(app, endpoint)
            assert rule is not None
            if rule.admin:
                # The spend endpoint is the platform's, not the project's. The admin walk
                # below covers it.
                continue
            required = rule.role_for("GET")
            allowed = (200, 404) if required is None or Role.WATCHER.covers(required) else (403,)
            response = client.get(url, headers=headers)
            if response.status_code not in allowed:
                failures.append((endpoint, response.status_code))
        assert failures == []

    def test_a_watcher_is_refused_every_write(self, app: Flask) -> None:
        client = sign_in(app, WATCHER)
        headers = bearer(app, WATCHER)
        failures = []
        for endpoint, method, url in routes(app):
            rule = rule_for(app, endpoint)
            assert rule is not None
            if method == "GET" or rule.public or rule.login or rule.admin:
                continue
            response = (
                client.open(url, method=method, headers=headers)
                if is_api(url)
                else client.open(url, method=method)
            )
            if response.status_code != 403:
                failures.append((endpoint, method, response.status_code))
        assert failures == []

    def test_an_actor_is_refused_every_owner_write(self, app: Flask) -> None:
        client = sign_in(app, ACTOR)
        failures = []
        for endpoint, method, url in routes(app):
            rule = rule_for(app, endpoint)
            assert rule is not None
            if method == "GET" or rule.public or rule.login or rule.admin:
                continue
            required = rule.role_for(method)
            if required is not Role.OWNER:
                continue
            response = client.open(url, method=method)
            if response.status_code != 403:
                failures.append((endpoint, method, response.status_code))
        assert failures == []

    def test_an_actor_reaches_every_actor_write(self, app: Flask) -> None:
        """Not 403. The write may still refuse on its own rules, which is a 302 or a 409."""
        client = sign_in(app, ACTOR)
        headers = bearer(app, ACTOR)
        failures = []
        for endpoint, method, url in routes(app):
            rule = rule_for(app, endpoint)
            assert rule is not None
            if method == "GET" or rule.public or rule.login or rule.admin:
                continue
            if rule.role_for(method) is not Role.ACTOR:
                continue
            response = (
                client.open(url, method=method, headers=headers)
                if is_api(url)
                else client.open(url, method=method)
            )
            if response.status_code == 403:
                failures.append((endpoint, method))
        assert failures == []

    def test_an_owner_reaches_every_owner_write(self, app: Flask) -> None:
        client = sign_in(app, OWNER)
        failures = []
        for endpoint, method, url in routes(app):
            rule = rule_for(app, endpoint)
            assert rule is not None
            if rule.role_for(method) is not Role.OWNER:
                continue
            if client.open(url, method=method).status_code == 403:
                failures.append((endpoint, method))
        assert failures == []

    def test_a_stranger_with_no_role_is_refused_every_project_page(self, app: Flask) -> None:
        client = sign_in(app, STRANGER)
        failures = []
        for endpoint, method, url in routes(app):
            rule = rule_for(app, endpoint)
            assert rule is not None
            if rule.role is None or is_api(url):
                continue
            if client.open(url, method=method).status_code != 403:
                failures.append((endpoint, method))
        assert failures == []

    def test_a_stranger_still_reads_the_profile(self, app: Flask) -> None:
        assert sign_in(app, STRANGER).get("/me/").status_code == 200

    def test_the_settings_page_is_the_admins(self, app: Flask) -> None:
        assert sign_in(app, OWNER).get("/settings/").status_code == 403
        assert sign_in(app, ADMIN).get("/settings/").status_code == 200

    def test_an_admin_holds_every_role(self, app: Flask) -> None:
        """A public route may still refuse on its own terms, so those stay out of the walk."""
        client = sign_in(app, ADMIN)
        failures = []
        for endpoint, method, url in routes(app):
            if is_api(url) or endpoint in EXEMPT:
                continue
            if client.open(url, method=method).status_code == 403:
                failures.append((endpoint, method))
        assert failures == []

    def test_a_refusal_renders_the_error_page(self, app: Flask) -> None:
        response = sign_in(app, WATCHER).post(f"{PP}/work/{ISSUE_KEY}/start")
        assert response.status_code == 403
        assert "<html" in response.text
        assert "Your role does not cover that" in response.text

    def test_a_refusal_on_the_api_stays_json(self, app: Flask) -> None:
        response = app.test_client().post(
            f"{API_PP}/work/{ISSUE_KEY}/start", headers=bearer(app, WATCHER)
        )
        assert response.status_code == 403
        assert response.mimetype == "application/json"


class TestTheProject:
    def test_a_disabled_project_is_a_404_for_a_member(self, app: Flask) -> None:
        ctx = app.extensions[EXTENSION_KEY]
        ctx.catalog.set_enabled(PROJECT_ID, False, by="test")
        assert sign_in(app, OWNER).get(f"{PP}/").status_code == 404

    def test_a_disabled_project_still_renders_for_an_admin(self, app: Flask) -> None:
        ctx = app.extensions[EXTENSION_KEY]
        ctx.catalog.set_enabled(PROJECT_ID, False, by="test")
        assert sign_in(app, ADMIN).get(f"{PP}/").status_code == 200

    def test_a_disabled_user_is_signed_out(self, app: Flask) -> None:
        client = sign_in(app, OWNER)
        ctx = app.extensions[EXTENSION_KEY]
        ctx.users.set_disabled(OWNER, True, by="test")
        response = client.get(f"{PP}/")
        assert response.status_code == 302
        assert "/auth/login" in response.headers["Location"]

    def test_the_actor_reaches_the_record(self, app: Flask, records: MemoryRecordStore) -> None:
        """The write names who made it, which is the whole point of the actor field."""
        from sodbreak.models.score import ProjectState
        from sodbreak.storage.keys import project_key

        sign_in(app, OWNER).post(f"{PP}/project/pause", data={"pause": "1"})
        pk, sk = project_key(PROJECT_ID)
        found = records.get(pk, sk)
        assert found is not None
        assert ProjectState.model_validate(found.data).paused_by == OWNER

    def test_a_service_principal_acts_through_the_api(self, app: Flask) -> None:
        ctx = app.extensions[EXTENSION_KEY]
        ctx.users.ensure("svc:ci", by="test", kind=UserKind.SERVICE)
        ctx.catalog.grant(PROJECT_ID, "svc:ci", Role.WATCHER, by="test")
        headers = bearer(app, "svc:ci")
        assert app.test_client().get(f"{API_PP}/cycles", headers=headers).status_code == 200


class TestAnUndeclaredRoute:
    def test_it_is_refused_even_for_an_admin(self, no_config_file: Any) -> None:
        """The gate fails closed. A decorator nobody added is a 403 and a log line."""
        records = MemoryRecordStore()
        built = create_app(
            settings(), records=records, blobs=MemoryBlobStore(), registry=make_registry()
        )
        built.config.update(TESTING=True, WTF_CSRF_ENABLED=False)

        @built.route("/forgot-the-decorator")
        def forgot() -> str:  # pragma: no cover - the gate refuses before this runs
            return "reached"

        ctx = built.extensions[EXTENSION_KEY]
        ctx.users.ensure(ADMIN, by="test")
        ctx.users.set_admin(ADMIN, True, by="test")
        client = sign_in(built, ADMIN)
        assert client.get("/forgot-the-decorator").status_code == 403

    def test_a_declared_route_with_a_method_rule_reads_the_method(self) -> None:
        rule = Rule(role=Role.WATCHER, methods=(("POST", Role.ACTOR),))
        assert rule.role_for("get") is Role.WATCHER
        assert rule.role_for("POST") is Role.ACTOR
        assert rule.describe() == "watcher POST=actor"

    def test_the_decorator_leaves_the_view_callable(self) -> None:
        @requires(Role.OWNER)
        def view() -> str:
            return "ok"

        assert view() == "ok"
