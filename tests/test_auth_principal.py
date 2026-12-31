"""Tests for :mod:`sodbreak.auth.principal`.

Every path that proves a request ends in one principal, and every refusal ends in ``None``.
The tests walk the three paths and the refusals on each.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest
from joserfc import jwt
from joserfc.jwk import KeySet, RSAKey

from sodbreak.auth.principal import PrincipalResolver
from sodbreak.auth.sessions import SessionStore
from sodbreak.auth.tokens import ExternalVerifier, StaticKeySource
from sodbreak.auth.users import UserDirectory
from sodbreak.config import ExternalIssuer, Settings
from sodbreak.models.auth import Role, UserKind, Via
from sodbreak.models.project import ProjectConfig
from sodbreak.projects.catalog import ProjectCatalog
from sodbreak.storage.memory import MemoryRecordStore
from sodbreak.targets.registry import load_registry

NOW = dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.UTC)
KEY = "not-a-real-signing-key-but-long-enough"
ISSUER = "https://token.actions.githubusercontent.com"


@pytest.fixture(scope="module")
def rsa() -> RSAKey:
    return RSAKey.generate_key(2048, parameters={"kid": "k1"})


@pytest.fixture
def records() -> MemoryRecordStore:
    return MemoryRecordStore()


@pytest.fixture
def users(records: MemoryRecordStore) -> UserDirectory:
    return UserDirectory(records=records)


@pytest.fixture
def sessions(records: MemoryRecordStore) -> SessionStore:
    return SessionStore(records=records, lifetime=dt.timedelta(hours=1))


@pytest.fixture
def catalog(records: MemoryRecordStore, no_config_file: Path) -> ProjectCatalog:
    settings = Settings(storage={"backend": "memory"})
    catalog = ProjectCatalog(records=records, settings=settings, library=load_registry())
    catalog.create(ProjectConfig(id="alpha", acl={"a@example.com": Role.ACTOR}), by="x")
    catalog.create(ProjectConfig(id="beta", acl={"svc:ci": Role.WATCHER}), by="x")
    return catalog


def resolver(
    users: UserDirectory,
    sessions: SessionStore,
    catalog: ProjectCatalog,
    *,
    rsa: RSAKey | None = None,
    dev_user: str = "",
    token_key: str | None = KEY,
) -> PrincipalResolver:
    verifier = None
    if rsa is not None:
        verifier = ExternalVerifier(
            issuers={
                "github": ExternalIssuer(issuer=ISSUER, audience="sodbreak", user_id="svc:ci")
            },
            key_source=StaticKeySource(
                {ISSUER: KeySet.import_key_set(KeySet([rsa]).as_dict(private=False))}
            ),
        )
    return PrincipalResolver(
        users=users,
        sessions=sessions,
        catalog=catalog,
        token_key=token_key,
        verifier=verifier,
        dev_user=dev_user,
        now=lambda: NOW,
    )


class TestSessions:
    def test_a_live_session_resolves_with_its_roles(
        self, users: UserDirectory, sessions: SessionStore, catalog: ProjectCatalog
    ) -> None:
        users.ensure("a@example.com", by="x")
        opened = sessions.open("a@example.com", now=NOW)
        principal = resolver(users, sessions, catalog).from_session("a@example.com", opened.id)
        assert principal is not None
        assert principal.via is Via.SESSION
        assert principal.roles == {"alpha": Role.ACTOR}
        assert principal.can("alpha", Role.WATCHER)
        assert not principal.can("beta", Role.WATCHER)

    def test_an_expired_session_is_anonymous(
        self, users: UserDirectory, sessions: SessionStore, catalog: ProjectCatalog
    ) -> None:
        users.ensure("a@example.com", by="x")
        opened = sessions.open("a@example.com", now=NOW - dt.timedelta(hours=2))
        assert resolver(users, sessions, catalog).from_session("a@example.com", opened.id) is None

    def test_a_closed_session_is_anonymous(
        self, users: UserDirectory, sessions: SessionStore, catalog: ProjectCatalog
    ) -> None:
        users.ensure("a@example.com", by="x")
        opened = sessions.open("a@example.com", now=NOW)
        sessions.close("a@example.com", opened.id)
        assert resolver(users, sessions, catalog).from_session("a@example.com", opened.id) is None

    def test_a_disabled_user_is_anonymous(
        self, users: UserDirectory, sessions: SessionStore, catalog: ProjectCatalog
    ) -> None:
        users.ensure("a@example.com", by="x")
        opened = sessions.open("a@example.com", now=NOW)
        users.set_disabled("a@example.com", True, by="x")
        assert resolver(users, sessions, catalog).from_session("a@example.com", opened.id) is None

    def test_a_session_of_a_vanished_user_is_anonymous(
        self, users: UserDirectory, sessions: SessionStore, catalog: ProjectCatalog
    ) -> None:
        opened = sessions.open("ghost@example.com", now=NOW)
        assert (
            resolver(users, sessions, catalog).from_session("ghost@example.com", opened.id) is None
        )


class TestMintedTokens:
    def test_a_live_token_resolves(
        self, users: UserDirectory, sessions: SessionStore, catalog: ProjectCatalog
    ) -> None:
        users.ensure("a@example.com", by="x")
        record, encoded = users.mint_token(
            "a@example.com", "t", key=KEY, lifetime=dt.timedelta(days=1), now=NOW
        )
        principal = resolver(users, sessions, catalog).from_bearer(encoded)
        assert principal is not None
        assert principal.via is Via.TOKEN
        assert principal.roles == {"alpha": Role.ACTOR}
        touched = users.token("a@example.com", record.jti)
        assert touched is not None and touched.last_used_at == NOW

    def test_a_revoked_token_is_anonymous(
        self, users: UserDirectory, sessions: SessionStore, catalog: ProjectCatalog
    ) -> None:
        users.ensure("a@example.com", by="x")
        record, encoded = users.mint_token(
            "a@example.com", "t", key=KEY, lifetime=dt.timedelta(days=1), now=NOW
        )
        users.revoke_token("a@example.com", record.jti, now=NOW)
        assert resolver(users, sessions, catalog).from_bearer(encoded) is None

    def test_a_token_with_no_record_is_anonymous(
        self, users: UserDirectory, sessions: SessionStore, catalog: ProjectCatalog
    ) -> None:
        from sodbreak.auth.tokens import mint_token

        users.ensure("a@example.com", by="x")
        forged = mint_token(
            key=KEY,
            user_id="a@example.com",
            jti="unknown",
            issued_at=NOW,
            expires_at=NOW + dt.timedelta(days=1),
        )
        assert resolver(users, sessions, catalog).from_bearer(forged) is None

    def test_a_token_signed_with_another_key_is_anonymous(
        self, users: UserDirectory, sessions: SessionStore, catalog: ProjectCatalog
    ) -> None:
        users.ensure("a@example.com", by="x")
        _, encoded = users.mint_token(
            "a@example.com",
            "t",
            key="a-different-key-that-is-long-enough",
            lifetime=dt.timedelta(days=1),
            now=NOW,
        )
        assert resolver(users, sessions, catalog).from_bearer(encoded) is None

    def test_no_signing_key_accepts_no_minted_token(
        self, users: UserDirectory, sessions: SessionStore, catalog: ProjectCatalog
    ) -> None:
        users.ensure("a@example.com", by="x")
        _, encoded = users.mint_token(
            "a@example.com", "t", key=KEY, lifetime=dt.timedelta(days=1), now=NOW
        )
        assert resolver(users, sessions, catalog, token_key=None).from_bearer(encoded) is None

    def test_a_disabled_users_token_is_anonymous(
        self, users: UserDirectory, sessions: SessionStore, catalog: ProjectCatalog
    ) -> None:
        users.ensure("a@example.com", by="x")
        _, encoded = users.mint_token(
            "a@example.com", "t", key=KEY, lifetime=dt.timedelta(days=1), now=NOW
        )
        users.set_disabled("a@example.com", True, by="x")
        assert resolver(users, sessions, catalog).from_bearer(encoded) is None


class TestExternalTokens:
    def token(self, rsa: RSAKey, **claims: object) -> str:
        payload: dict[str, object] = {
            "iss": ISSUER,
            "sub": "repo:acme/widgets",
            "aud": "sodbreak",
            "exp": int((NOW + dt.timedelta(minutes=5)).timestamp()),
        }
        payload.update(claims)
        return jwt.encode({"alg": "RS256", "kid": "k1"}, payload, rsa)

    def test_a_matching_token_acts_as_the_service_principal(
        self, users: UserDirectory, sessions: SessionStore, catalog: ProjectCatalog, rsa: RSAKey
    ) -> None:
        users.ensure("svc:ci", by="x", kind=UserKind.SERVICE)
        principal = resolver(users, sessions, catalog, rsa=rsa).from_bearer(self.token(rsa))
        assert principal is not None
        assert principal.via is Via.ISSUER
        assert principal.id == "svc:ci"
        assert principal.roles == {"beta": Role.WATCHER}

    def test_a_principal_nobody_created_is_anonymous(
        self, users: UserDirectory, sessions: SessionStore, catalog: ProjectCatalog, rsa: RSAKey
    ) -> None:
        assert resolver(users, sessions, catalog, rsa=rsa).from_bearer(self.token(rsa)) is None

    def test_a_human_record_under_the_mapped_id_is_refused(
        self, users: UserDirectory, sessions: SessionStore, catalog: ProjectCatalog, rsa: RSAKey
    ) -> None:
        """The mapped id has to be a service principal, so a token cannot act as a person."""
        catalog.create(ProjectConfig(id="gamma"), by="x")
        resolved = resolver(users, sessions, catalog, rsa=rsa)
        resolved.verifier.issuers = {  # type: ignore[union-attr]
            "github": ExternalIssuer(issuer=ISSUER, audience="sodbreak", user_id="a@example.com")
        }
        users.ensure("a@example.com", by="x")
        assert resolved.from_bearer(self.token(rsa)) is None

    def test_no_verifier_means_no_external_token(
        self, users: UserDirectory, sessions: SessionStore, catalog: ProjectCatalog, rsa: RSAKey
    ) -> None:
        users.ensure("svc:ci", by="x", kind=UserKind.SERVICE)
        assert resolver(users, sessions, catalog).from_bearer(self.token(rsa)) is None

    def test_a_wrong_audience_is_anonymous(
        self, users: UserDirectory, sessions: SessionStore, catalog: ProjectCatalog, rsa: RSAKey
    ) -> None:
        users.ensure("svc:ci", by="x", kind=UserKind.SERVICE)
        token = self.token(rsa, aud="other")
        assert resolver(users, sessions, catalog, rsa=rsa).from_bearer(token) is None


class TestDevUser:
    def test_the_dev_user_is_an_admin_without_a_record_saying_so(
        self, users: UserDirectory, sessions: SessionStore, catalog: ProjectCatalog
    ) -> None:
        principal = resolver(users, sessions, catalog, dev_user="dev@example.invalid").dev()
        assert principal is not None
        assert principal.via is Via.DEV
        assert principal.is_admin
        assert principal.can("alpha", Role.OWNER)
        stored = users.require("dev@example.invalid")
        assert not stored.is_admin

    def test_no_dev_user_means_none(
        self, users: UserDirectory, sessions: SessionStore, catalog: ProjectCatalog
    ) -> None:
        assert resolver(users, sessions, catalog).dev() is None
