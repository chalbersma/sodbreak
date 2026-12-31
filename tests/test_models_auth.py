"""Tests for :mod:`sodbreak.models.auth`.

Three rules carry the weight. A user id has one spelling, so one person cannot become two
records. A role nests, so a route that asks for an actor accepts an owner. A principal reads
an admin as an owner everywhere, so the ACL never has to name one.
"""

from __future__ import annotations

import datetime as dt

import pytest
from pydantic import ValidationError

from sodbreak.models.auth import (
    ApiToken,
    Principal,
    Role,
    Session,
    User,
    UserKind,
    Via,
    normalize_user_id,
)

NOW = dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.UTC)


class TestNormalizeUserId:
    @pytest.mark.parametrize(
        ("typed", "stored"),
        [
            ("You@Example.COM", "you@example.com"),
            ("  you@example.com ", "you@example.com"),
            ("svc:github-ci", "svc:github-ci"),
            ("SVC:CI", "svc:ci"),
        ],
    )
    def test_one_spelling(self, typed: str, stored: str) -> None:
        assert normalize_user_id(typed) == stored

    @pytest.mark.parametrize("bad", ["", "   ", "nobody", "svc:Has Space", "svc:", "a@b"])
    def test_a_value_that_is_neither_shape_is_refused(self, bad: str) -> None:
        with pytest.raises(ValueError, match="user id"):
            normalize_user_id(bad)

    def test_the_user_model_applies_it(self) -> None:
        assert User(id="You@Example.com").id == "you@example.com"

    def test_the_user_model_refuses_a_non_id(self) -> None:
        with pytest.raises(ValidationError):
            User(id="nobody")


class TestRole:
    def test_the_roles_nest(self) -> None:
        assert Role.OWNER.covers(Role.ACTOR)
        assert Role.OWNER.covers(Role.WATCHER)
        assert Role.ACTOR.covers(Role.WATCHER)

    def test_a_role_covers_itself(self) -> None:
        for role in Role:
            assert role.covers(role)

    def test_a_narrower_role_does_not_cover_a_wider_one(self) -> None:
        assert not Role.WATCHER.covers(Role.ACTOR)
        assert not Role.ACTOR.covers(Role.OWNER)

    def test_the_rank_orders_the_three(self) -> None:
        assert Role.WATCHER.rank < Role.ACTOR.rank < Role.OWNER.rank


class TestUser:
    def test_the_status_follows_the_disabled_flag(self) -> None:
        assert User(id="a@b.c").status == "active"
        assert User(id="a@b.c", disabled=True).status == "disabled"

    def test_a_service_principal_knows_it_is_one(self) -> None:
        assert User(id="svc:ci", kind=UserKind.SERVICE).is_service()
        assert not User(id="a@b.c").is_service()

    def test_the_label_prefers_the_display_name(self) -> None:
        assert User(id="a@b.c", display_name="Ada").label() == "Ada"
        assert User(id="a@b.c").label() == "a@b.c"

    def test_a_new_user_has_no_pinned_subject(self) -> None:
        assert User(id="a@b.c").subject is None


class TestSessionAndToken:
    def test_a_session_is_live_until_it_expires(self) -> None:
        session = Session(
            id="s", user_id="a@b.c", created_at=NOW, expires_at=NOW + dt.timedelta(hours=1)
        )
        assert session.is_live(NOW)
        assert not session.is_live(NOW + dt.timedelta(hours=1))

    def test_a_revoked_session_is_not_live(self) -> None:
        session = Session(
            id="s",
            user_id="a@b.c",
            created_at=NOW,
            expires_at=NOW + dt.timedelta(hours=1),
            revoked_at=NOW,
        )
        assert not session.is_live(NOW)

    def test_a_token_is_live_until_it_expires_or_is_revoked(self) -> None:
        token = ApiToken(
            jti="j",
            user_id="a@b.c",
            name="laptop",
            created_at=NOW,
            expires_at=NOW + dt.timedelta(days=1),
        )
        assert token.is_live(NOW)
        assert not token.is_live(NOW + dt.timedelta(days=2))
        assert not token.model_copy(update={"revoked_at": NOW}).is_live(NOW)


class TestPrincipal:
    def make(self, *, admin: bool = False, roles: dict[str, Role] | None = None) -> Principal:
        return Principal(user=User(id="a@b.c", is_admin=admin), via=Via.SESSION, roles=roles or {})

    def test_the_id_is_the_user_id(self) -> None:
        assert self.make().id == "a@b.c"

    def test_a_held_role_covers_a_narrower_requirement(self) -> None:
        principal = self.make(roles={"alpha": Role.ACTOR})
        assert principal.can("alpha", Role.WATCHER)
        assert principal.can("alpha", Role.ACTOR)
        assert not principal.can("alpha", Role.OWNER)

    def test_no_role_means_no_access(self) -> None:
        assert not self.make(roles={"alpha": Role.OWNER}).can("beta", Role.WATCHER)

    def test_an_admin_is_an_owner_everywhere(self) -> None:
        principal = self.make(admin=True)
        assert principal.is_admin
        assert principal.role_in("anything") is Role.OWNER
        assert principal.can("anything", Role.OWNER)

    def test_the_project_ids_list_the_explicit_grants_in_order(self) -> None:
        principal = self.make(roles={"zeta": Role.WATCHER, "alpha": Role.OWNER})
        assert principal.project_ids() == ["alpha", "zeta"]

    def test_an_admin_lists_no_implicit_project(self) -> None:
        """A page that lists an admin's projects reads the catalog, not the principal."""
        assert self.make(admin=True).project_ids() == []
