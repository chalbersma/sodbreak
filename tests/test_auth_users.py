"""Tests for :mod:`sodbreak.auth.users`.

The login path carries the weight. A first login creates the user and pins the subject. A
second login with another subject is refused. The admins list makes an admin on first login
and nobody else. A disabled account and a service principal cannot log in.
"""

from __future__ import annotations

import datetime as dt

import pytest

from sodbreak.auth.identity import Claims
from sodbreak.auth.tokens import read_token
from sodbreak.auth.users import AuthError, UserDirectory
from sodbreak.models.auth import UserKind
from sodbreak.storage.memory import MemoryRecordStore

NOW = dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.UTC)
KEY = "not-a-real-signing-key-but-long-enough"


def claims(**overrides: str) -> Claims:
    values = {"subject": "sub-1", "email": "You@Example.com", "name": "You"}
    values.update(overrides)
    return Claims(**values)


@pytest.fixture
def users() -> UserDirectory:
    return UserDirectory(records=MemoryRecordStore())


class TestLogin:
    def test_a_first_login_creates_the_user_and_pins_the_subject(
        self, users: UserDirectory
    ) -> None:
        user = users.upsert_on_login(claims(), now=NOW)
        assert user.id == "you@example.com"
        assert user.subject == "sub-1"
        assert user.display_name == "You"
        assert user.last_login_at == NOW
        assert not user.is_admin
        assert users.get("YOU@example.com") == user

    def test_the_admins_list_makes_an_admin_on_first_login(self, users: UserDirectory) -> None:
        user = users.upsert_on_login(claims(), admins=["you@example.com"], now=NOW)
        assert user.is_admin

    def test_the_admins_list_does_not_demote_an_existing_admin(self, users: UserDirectory) -> None:
        users.upsert_on_login(claims(), admins=["you@example.com"], now=NOW)
        again = users.upsert_on_login(claims(), admins=[], now=NOW)
        assert again.is_admin

    def test_a_later_login_updates_the_name_and_the_time(self, users: UserDirectory) -> None:
        users.upsert_on_login(claims(), now=NOW)
        later = users.upsert_on_login(claims(name="You Renamed"), now=NOW + dt.timedelta(days=1))
        assert later.display_name == "You Renamed"
        assert later.last_login_at == NOW + dt.timedelta(days=1)

    def test_a_different_subject_is_refused(self, users: UserDirectory) -> None:
        users.upsert_on_login(claims(), now=NOW)
        with pytest.raises(AuthError, match="pinned"):
            users.upsert_on_login(claims(subject="sub-2"), now=NOW)

    def test_a_reset_pin_accepts_the_next_subject(self, users: UserDirectory) -> None:
        users.upsert_on_login(claims(), now=NOW)
        users.reset_subject("you@example.com", by="admin@example.com")
        assert users.upsert_on_login(claims(subject="sub-2"), now=NOW).subject == "sub-2"

    def test_a_pre_provisioned_user_pins_on_first_login(self, users: UserDirectory) -> None:
        users.ensure("you@example.com", by="owner@example.com")
        assert users.require("you@example.com").subject is None
        assert users.upsert_on_login(claims(), now=NOW).subject == "sub-1"

    def test_a_disabled_account_cannot_log_in(self, users: UserDirectory) -> None:
        users.upsert_on_login(claims(), now=NOW)
        users.set_disabled("you@example.com", True, by="admin@example.com")
        with pytest.raises(AuthError, match="disabled"):
            users.upsert_on_login(claims(), now=NOW)

    def test_a_service_principal_cannot_log_in(self, users: UserDirectory) -> None:
        users.ensure("svc:ci", by="admin@example.com", kind=UserKind.SERVICE)
        with pytest.raises(AuthError, match="service principal"):
            users.upsert_on_login(claims(email="svc:ci"), now=NOW)

    def test_claims_with_no_email_are_refused(self, users: UserDirectory) -> None:
        with pytest.raises(AuthError, match="email"):
            users.upsert_on_login(claims(email=""), now=NOW)


class TestDirectory:
    def test_ensure_creates_a_placeholder_once(self, users: UserDirectory) -> None:
        first = users.ensure("You@Example.com", by="owner@example.com", now=NOW)
        second = users.ensure("you@example.com", by="owner@example.com", now=NOW)
        assert first == second
        assert first.kind is UserKind.HUMAN
        assert first.email == "you@example.com"

    def test_ensure_refuses_a_kind_that_contradicts_the_id(self, users: UserDirectory) -> None:
        with pytest.raises(AuthError, match="svc:"):
            users.ensure("you@example.com", by="x", kind=UserKind.SERVICE)
        with pytest.raises(AuthError, match="svc:"):
            users.ensure("svc:ci", by="x", kind=UserKind.HUMAN)

    def test_ensure_refuses_a_non_id(self, users: UserDirectory) -> None:
        with pytest.raises(AuthError, match="user id"):
            users.ensure("nobody", by="x")

    def test_a_service_principal_has_no_email(self, users: UserDirectory) -> None:
        service = users.ensure("svc:ci", by="x", kind=UserKind.SERVICE)
        assert service.is_service()
        assert service.email == ""

    def test_list_reads_the_status_index(self, users: UserDirectory) -> None:
        users.ensure("b@example.com", by="x")
        users.ensure("a@example.com", by="x")
        users.set_disabled("a@example.com", True, by="x")
        assert [user.id for user in users.list()] == ["a@example.com", "b@example.com"]
        assert [user.id for user in users.list(include_disabled=False)] == ["b@example.com"]

    def test_the_admin_flag_toggles(self, users: UserDirectory) -> None:
        users.ensure("a@example.com", by="x")
        assert users.set_admin("a@example.com", True, by="x").is_admin
        assert not users.set_admin("a@example.com", False, by="x").is_admin

    def test_a_change_to_an_unknown_user_is_refused(self, users: UserDirectory) -> None:
        with pytest.raises(AuthError, match="no user"):
            users.set_admin("ghost@example.com", True, by="x")

    def test_get_with_a_non_id_is_none(self, users: UserDirectory) -> None:
        assert users.get("nobody") is None


class TestTokens:
    def test_a_minted_token_verifies_and_names_its_record(self, users: UserDirectory) -> None:
        users.ensure("a@example.com", by="x")
        record, encoded = users.mint_token(
            "a@example.com", "laptop", key=KEY, lifetime=dt.timedelta(days=7), now=NOW
        )
        claims = read_token(encoded, key=KEY, now=NOW)
        assert claims.jti == record.jti
        assert claims.user_id == "a@example.com"
        assert record.expires_at == NOW + dt.timedelta(days=7)
        assert users.token("a@example.com", record.jti) == record

    def test_the_token_text_is_stored_nowhere(self, users: UserDirectory) -> None:
        users.ensure("a@example.com", by="x")
        _, encoded = users.mint_token(
            "a@example.com", "laptop", key=KEY, lifetime=dt.timedelta(days=7), now=NOW
        )
        store = users.records
        assert isinstance(store, MemoryRecordStore)
        for pk, sk in list(store._items):
            record = store.get(pk, sk)
            assert record is not None
            assert encoded not in str(record.data)

    def test_tokens_list_newest_first_and_keep_revoked_ones(self, users: UserDirectory) -> None:
        users.ensure("a@example.com", by="x")
        old, _ = users.mint_token(
            "a@example.com", "old", key=KEY, lifetime=dt.timedelta(days=1), now=NOW
        )
        new, _ = users.mint_token(
            "a@example.com",
            "new",
            key=KEY,
            lifetime=dt.timedelta(days=1),
            now=NOW + dt.timedelta(hours=1),
        )
        assert users.revoke_token("a@example.com", old.jti, now=NOW)
        listed = users.tokens("a@example.com")
        assert [token.name for token in listed] == ["new", "old"]
        assert listed[1].revoked_at == NOW
        assert not users.revoke_token("a@example.com", old.jti, now=NOW)
        assert not users.revoke_token("a@example.com", "ghost", now=NOW)
        assert new.is_live(NOW)

    def test_a_disabled_account_mints_nothing(self, users: UserDirectory) -> None:
        users.ensure("a@example.com", by="x")
        users.set_disabled("a@example.com", True, by="x")
        with pytest.raises(AuthError, match="disabled"):
            users.mint_token("a@example.com", "t", key=KEY, lifetime=dt.timedelta(days=1))

    def test_a_blank_name_gets_a_default(self, users: UserDirectory) -> None:
        users.ensure("a@example.com", by="x")
        record, _ = users.mint_token("a@example.com", "  ", key=KEY, lifetime=dt.timedelta(days=1))
        assert record.name == "token"

    def test_touch_writes_at_most_once_an_hour(self, users: UserDirectory) -> None:
        users.ensure("a@example.com", by="x")
        record, _ = users.mint_token(
            "a@example.com", "t", key=KEY, lifetime=dt.timedelta(days=1), now=NOW
        )
        users.touch_token(record, now=NOW)
        first = users.token("a@example.com", record.jti)
        assert first is not None and first.last_used_at == NOW
        users.touch_token(first, now=NOW + dt.timedelta(minutes=30))
        second = users.token("a@example.com", record.jti)
        assert second is not None and second.last_used_at == NOW
        users.touch_token(second, now=NOW + dt.timedelta(hours=2))
        third = users.token("a@example.com", record.jti)
        assert third is not None and third.last_used_at == NOW + dt.timedelta(hours=2)
