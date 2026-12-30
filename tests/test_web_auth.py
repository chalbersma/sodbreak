"""The login, the logout, and the profile page, through a fake identity provider.

The fake answers the authorize URL and the code exchange the way a provider would, so these
tests cover the state check, the session that a login opens, the logout that closes it, and
the API token a person mints on the profile page.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

import pytest
from flask import Flask

from sodbreak.auth.identity import Claims, IdentityError
from sodbreak.config import Settings
from sodbreak.models.auth import Role
from sodbreak.storage.memory import MemoryBlobStore, MemoryRecordStore
from sodbreak.web.app import create_app
from sodbreak.web.context import EXTENSION_KEY
from test_web_reader import PROJECT_ID, make_registry, seed

if TYPE_CHECKING:
    from flask.testing import FlaskClient

PREFIX = "/api/v1"

#: Every project page and every project endpoint sits under one of these.
PP = f"/p/{PROJECT_ID}"
API_PP = f"{PREFIX}/projects/{PROJECT_ID}"
KEY = "not-a-real-signing-key-but-long-enough"
ISSUER = "https://login.example.com"
PERSON = "You@Example.com"


class FakeIdentity:
    """A provider that answers from memory and records what it was asked."""

    def __init__(self, claims: Claims | None = None) -> None:
        """Hold the claims the exchange answers with.

        :param claims: The claims. ``None`` answers a default person.
        """
        self.claims = claims or Claims(subject="sub-1", email=PERSON, name="You")
        self.started: list[tuple[str, str, str]] = []
        self.exchanged: list[tuple[str, str, str]] = []

    def authorize_url(self, *, state: str, nonce: str, redirect_uri: str) -> str:
        """Record the start and point at a fake authorize endpoint."""
        self.started.append((state, nonce, redirect_uri))
        return f"{ISSUER}/authorize?state={state}&nonce={nonce}"

    def exchange(self, *, code: str, redirect_uri: str, nonce: str) -> Claims:
        """Answer the claims, or refuse a code that says to."""
        self.exchanged.append((code, redirect_uri, nonce))
        if code == "refused":
            raise IdentityError("the provider refused the code")
        return self.claims


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "project": {"id": PROJECT_ID, "maturity": 2},
        "storage": {"backend": "memory"},
        "web": {"api_prefix": PREFIX},
        "web_secret_key": KEY,
        "auth": {"issuer": ISSUER, "client_id": "sodbreak", "admins": ["admin@example.com"]},
    }
    values.update(overrides)
    return Settings(**values)


@pytest.fixture
def identity() -> FakeIdentity:
    return FakeIdentity()


@pytest.fixture
def app(identity: FakeIdentity, no_config_file: Any) -> Flask:
    records, blobs = MemoryRecordStore(), MemoryBlobStore()
    seed(records, blobs)
    built = create_app(
        settings(), records=records, blobs=blobs, registry=make_registry(), identity=identity
    )
    built.config.update(TESTING=True, WTF_CSRF_ENABLED=False, SERVER_NAME="sodbreak.test")
    return built


@pytest.fixture
def client(app: Flask) -> FlaskClient:
    return app.test_client()


def start_login(client: FlaskClient, next_path: str = "/cycles/") -> str:
    """Start a login and return the state the browser carries."""
    response = client.get("/auth/login", query_string={"next": next_path})
    assert response.status_code == 302, response.text
    location = response.headers["Location"]
    assert location.startswith(f"{ISSUER}/authorize")
    return parse_qs(urlparse(location).query)["state"][0]


def finish_login(client: FlaskClient, state: str, code: str = "good") -> Any:
    return client.get("/auth/callback", query_string={"code": code, "state": state})


class TestLogin:
    def test_the_login_sends_the_browser_to_the_provider(
        self, client: FlaskClient, identity: FakeIdentity
    ) -> None:
        state = start_login(client)
        assert identity.started[0][0] == state
        assert identity.started[0][2].endswith("/auth/callback")

    def test_the_callback_opens_a_session_and_returns_to_the_page(
        self, app: Flask, client: FlaskClient
    ) -> None:
        state = start_login(client, "/cycles/")
        response = finish_login(client, state)
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/cycles/")
        ctx = app.extensions[EXTENSION_KEY]
        user = ctx.users.get(PERSON)
        assert user is not None
        assert user.subject == "sub-1"
        assert len(ctx.sessions.live(user.id)) == 1

    def test_a_signed_in_person_reaches_their_pages(self, app: Flask, client: FlaskClient) -> None:
        ctx = app.extensions[EXTENSION_KEY]
        ctx.catalog.grant(PROJECT_ID, PERSON, Role.WATCHER, by="test")
        finish_login(client, start_login(client))
        assert client.get(f"{PP}/").status_code == 200
        assert client.get("/me/").status_code == 200

    def test_a_person_with_no_role_signs_in_and_is_refused_the_project(
        self, client: FlaskClient
    ) -> None:
        finish_login(client, start_login(client))
        assert client.get(f"{PP}/").status_code == 403
        assert client.get("/").status_code == 200
        assert client.get("/me/").status_code == 200

    def test_the_admins_list_makes_an_admin(self, app: Flask, client: FlaskClient) -> None:
        app.extensions[EXTENSION_KEY].identity.claims = Claims(
            subject="sub-9", email="admin@example.com"
        )
        finish_login(client, start_login(client))
        assert client.get("/settings/").status_code == 200

    def test_a_state_the_session_does_not_hold_is_refused(
        self, client: FlaskClient, identity: FakeIdentity
    ) -> None:
        start_login(client)
        response = finish_login(client, "forged-state")
        assert response.status_code == 403
        assert "did not start in this browser" in response.text
        assert identity.exchanged == []

    def test_a_callback_with_no_login_started_is_refused(self, client: FlaskClient) -> None:
        assert finish_login(client, "anything").status_code == 403

    def test_a_refused_exchange_renders_the_reason(self, client: FlaskClient) -> None:
        state = start_login(client)
        response = finish_login(client, state, code="refused")
        assert response.status_code == 403
        assert "refused the code" in response.text

    def test_a_provider_error_renders_the_reason(self, client: FlaskClient) -> None:
        start_login(client)
        response = client.get(
            "/auth/callback",
            query_string={"error": "access_denied", "error_description": "You said no"},
        )
        assert response.status_code == 403
        assert "You said no" in response.text

    def test_a_disabled_account_cannot_sign_in(self, app: Flask, client: FlaskClient) -> None:
        ctx = app.extensions[EXTENSION_KEY]
        ctx.users.ensure(PERSON, by="test")
        ctx.users.set_disabled(PERSON, True, by="test")
        response = finish_login(client, start_login(client))
        assert response.status_code == 403
        assert "disabled" in response.text

    def test_the_state_is_single_use(self, client: FlaskClient) -> None:
        state = start_login(client)
        finish_login(client, state)
        client.delete_cookie("session")
        assert finish_login(client, state).status_code == 403

    @pytest.mark.parametrize(
        "bad", ["https://evil.example.com/", "//evil.example.com", "javascript:alert(1)"]
    )
    def test_an_unsafe_next_lands_on_the_root(self, client: FlaskClient, bad: str) -> None:
        """A redirect target a person can edit is an open redirect, so only a path passes."""
        state = start_login(client, bad)
        response = finish_login(client, state)
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/")
        assert "evil" not in response.headers["Location"]
        assert "javascript" not in response.headers["Location"]

    def test_a_signed_in_person_who_visits_the_login_is_sent_on(self, client: FlaskClient) -> None:
        finish_login(client, start_login(client))
        response = client.get("/auth/login", query_string={"next": "/work/"})
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/work/")


class TestLogout:
    def test_a_logout_closes_the_session(self, app: Flask, client: FlaskClient) -> None:
        ctx = app.extensions[EXTENSION_KEY]
        ctx.catalog.grant(PROJECT_ID, PERSON, Role.WATCHER, by="test")
        finish_login(client, start_login(client))
        assert client.get(f"{PP}/").status_code == 200
        response = client.post("/auth/logout", data={"logout": "1"})
        assert response.status_code == 302
        assert "/auth/login" in response.headers["Location"]
        assert client.get(f"{PP}/").status_code == 302
        assert ctx.sessions.live(PERSON.casefold()) == []

    def test_the_old_cookie_is_dead_after_a_logout(self, app: Flask, client: FlaskClient) -> None:
        """A cookie copied before the logout authenticates nothing afterwards."""
        ctx = app.extensions[EXTENSION_KEY]
        ctx.catalog.grant(PROJECT_ID, PERSON, Role.WATCHER, by="test")
        finish_login(client, start_login(client))
        with client.session_transaction() as held:
            copied = dict(held)
        client.post("/auth/logout", data={"logout": "1"})
        with client.session_transaction() as held:
            held.update(copied)
        assert client.get(f"{PP}/").status_code == 302

    def test_a_logout_needs_a_session(self, client: FlaskClient) -> None:
        response = client.post("/auth/logout", data={"logout": "1"})
        assert response.status_code == 302
        assert "/auth/login" in response.headers["Location"]


class TestTheProfilePage:
    @pytest.fixture
    def signed_in(self, app: Flask, client: FlaskClient) -> FlaskClient:
        app.extensions[EXTENSION_KEY].catalog.grant(PROJECT_ID, PERSON, Role.ACTOR, by="test")
        finish_login(client, start_login(client))
        return client

    def test_the_page_names_the_person_and_their_roles(self, signed_in: FlaskClient) -> None:
        text = signed_in.get("/me/").text
        assert "you@example.com" in text
        assert PROJECT_ID in text
        assert "actor" in text

    def test_a_minted_token_shows_once_and_works_on_the_api(
        self, signed_in: FlaskClient, app: Flask
    ) -> None:
        response = signed_in.post("/me/tokens", data={"name": "laptop", "days": "7"})
        assert response.status_code == 200
        assert "Copy it now" in response.text
        token = response.text.split("<pre>")[1].split("</pre>")[0].strip()
        api = app.test_client()
        headers = {"Authorization": f"Bearer {token}"}
        assert api.get(f"{API_PP}/cycles", headers=headers).status_code == 200
        assert token not in signed_in.get("/me/").text

    def test_the_days_are_capped(self, signed_in: FlaskClient, app: Flask) -> None:
        signed_in.post("/me/tokens", data={"name": "long", "days": "9999"})
        ctx = app.extensions[EXTENSION_KEY]
        token = ctx.users.tokens(PERSON.casefold())[0]
        assert (token.expires_at - token.created_at).days == ctx.settings.auth.token_max_days

    def test_a_revoked_token_stops_working(self, signed_in: FlaskClient, app: Flask) -> None:
        response = signed_in.post("/me/tokens", data={"name": "laptop", "days": "7"})
        token = response.text.split("<pre>")[1].split("</pre>")[0].strip()
        ctx = app.extensions[EXTENSION_KEY]
        jti = ctx.users.tokens(PERSON.casefold())[0].jti
        signed_in.post(f"/me/tokens/{jti}/revoke", data={"revoke": "1"})
        headers = {"Authorization": f"Bearer {token}"}
        assert app.test_client().get(f"{API_PP}/cycles", headers=headers).status_code == 401
        assert "revoked" in signed_in.get("/me/").text

    def test_a_bad_token_request_renders_the_form_again(self, signed_in: FlaskClient) -> None:
        response = signed_in.post("/me/tokens", data={"name": "", "days": "7"})
        assert response.status_code == 200
        assert "did not arrive whole" in response.text

    def test_closing_every_session_signs_out(self, signed_in: FlaskClient, app: Flask) -> None:
        response = signed_in.post("/me/sessions/close-all", data={"close": "1"})
        assert response.status_code == 302
        assert signed_in.get("/me/").status_code == 302
        assert app.extensions[EXTENSION_KEY].sessions.live(PERSON.casefold()) == []

    def test_no_signing_key_mints_nothing(
        self, no_config_file: Any, identity: FakeIdentity
    ) -> None:
        records, blobs = MemoryRecordStore(), MemoryBlobStore()
        built = create_app(
            settings(web_secret_key=None),
            records=records,
            blobs=blobs,
            registry=make_registry(),
            identity=identity,
        )
        built.config.update(TESTING=True, WTF_CSRF_ENABLED=False, SERVER_NAME="sodbreak.test")
        client = built.test_client()
        finish_login(client, start_login(client))
        text = client.get("/me/").text
        assert "mints no API token" in text
        response = client.post("/me/tokens", data={"name": "x", "days": "1"})
        assert response.status_code == 302


class TestNoProvider:
    def test_the_login_page_says_nothing_is_configured(self, no_config_file: Any) -> None:
        built = create_app(
            settings(auth={}),
            records=MemoryRecordStore(),
            blobs=MemoryBlobStore(),
            registry=make_registry(),
        )
        built.config.update(TESTING=True)
        response = built.test_client().get("/auth/login")
        assert response.status_code == 200
        assert "no identity provider configured" in response.text
        assert built.test_client().get("/").status_code == 302

    def test_the_callback_is_refused(self, no_config_file: Any) -> None:
        built = create_app(
            settings(auth={}),
            records=MemoryRecordStore(),
            blobs=MemoryBlobStore(),
            registry=make_registry(),
        )
        built.config.update(TESTING=True)
        response = built.test_client().get(
            "/auth/callback", query_string={"code": "x", "state": "y"}
        )
        assert response.status_code == 403


class TestTheDevUser:
    def test_the_dev_user_needs_no_login(self, no_config_file: Any) -> None:
        built = create_app(
            settings(auth={"dev_user": "dev@example.invalid"}),
            records=MemoryRecordStore(),
            blobs=MemoryBlobStore(),
            registry=make_registry(),
        )
        built.config.update(TESTING=True)
        client = built.test_client()
        assert client.get("/").status_code == 200
        assert client.get(f"{PP}/").status_code == 200
        assert client.get("/settings/").status_code == 200
        assert client.get(f"{API_PP}/cycles").status_code == 200
        text = client.get("/me/").text
        assert "dev@example.invalid" in text
        assert "Sign out" not in text
