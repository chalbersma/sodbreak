"""The user directory.

Who exists, who holds the platform admin flag, and which API tokens each user holds. Roles
live on the project record instead, because a role belongs to a project. See
:meth:`sodbreak.projects.catalog.ProjectCatalog.grant`.

**A login creates or updates the user.** :meth:`UserDirectory.upsert_on_login` is the one
path a person arrives through. It pins the OIDC ``sub`` on the first login, refuses a later
login whose ``sub`` differs, applies the ``auth.admins`` list, and refuses a disabled account.

**A grant can come first.** An owner adds an address to a project ACL before that person
has logged in. :meth:`UserDirectory.ensure` writes a placeholder record so the address exists,
and the first login fills in the rest.

**A token record holds no token.** :meth:`UserDirectory.mint_token` returns the JWT once and
stores the ``jti``, the name, and the expiry. A revocation deletes nothing; it stamps
``revoked_at`` so the page can say when.
"""

from __future__ import annotations

import datetime as dt
import secrets
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sodbreak.auth.tokens import mint_token
from sodbreak.logging import get_logger
from sodbreak.models.auth import ApiToken, User, UserKind, normalize_user_id
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import api_token_key, api_token_prefix, user_key

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Iterable

    from sodbreak.auth.identity import Claims
    from sodbreak.storage.base import RecordStore

__all__ = ["AuthError", "UserDirectory", "token_record", "user_record"]

LOGGER = get_logger(__name__)

#: How many random bytes a token id holds.
_JTI_BYTES = 16

#: The status index value of an account that may log in.
_ACTIVE = "active"

#: The status index value of an account that may not.
_DISABLED = "disabled"


class AuthError(Exception):
    """A login or a directory write is refused.

    The message says why in one sentence, because the login page shows it.
    """


def user_record(user: User, *, version: int = 0) -> Record:
    """Build the record one user travels in.

    The status is ``active`` or ``disabled``, so the status index lists every user with two
    queries.

    :param user: The user.
    :param version: The version to write.
    :returns: The record.
    """
    pk, sk = user_key(user.id)
    return Record(
        pk=pk,
        sk=sk,
        kind=RecordKind.USER,
        data=user.model_dump(mode="json"),
        status=user.status,
        version=version,
    )


def token_record(token: ApiToken, *, version: int = 0) -> Record:
    """Build the record one API token's state travels in.

    :param token: The token record.
    :param version: The version to write.
    :returns: The record.
    """
    pk, sk = api_token_key(token.user_id, token.jti)
    return Record(
        pk=pk,
        sk=sk,
        kind=RecordKind.API_TOKEN,
        data=token.model_dump(mode="json"),
        version=version,
    )


@dataclass(slots=True)
class UserDirectory:
    """Read and write users and their API tokens.

    :ivar records: The record store.
    """

    records: RecordStore

    # --- reads -------------------------------------------------------------------------

    def get(self, user_id: str) -> User | None:
        """Read one user.

        :param user_id: The user id, in any spelling.
        :returns: The user, or ``None`` when none exists.
        """
        try:
            normalized = normalize_user_id(user_id)
        except ValueError:
            return None
        pk, sk = user_key(normalized)
        found = self.records.get(pk, sk)
        return None if found is None else User.model_validate(found.data)

    def require(self, user_id: str) -> User:
        """Read one user, or refuse.

        :param user_id: The user id, in any spelling.
        :raises AuthError: No such user exists.
        :returns: The user.
        """
        found = self.get(user_id)
        if found is None:
            raise AuthError(f"no user {user_id!r} exists")
        return found

    def list(self, *, include_disabled: bool = True) -> list[User]:
        """List every user, in id order.

        :param include_disabled: Include the accounts that may not log in.
        :returns: The users.
        """
        statuses = (_ACTIVE, _DISABLED) if include_disabled else (_ACTIVE,)
        found: list[User] = []
        for status in statuses:
            for record in self.records.query_status(status):
                if record.kind is RecordKind.USER:
                    found.append(User.model_validate(record.data))
        return sorted(found, key=lambda user: user.id)

    # --- the login path ----------------------------------------------------------------

    def upsert_on_login(
        self, claims: Claims, *, admins: Iterable[str] = (), now: dt.datetime | None = None
    ) -> User:
        """Create or update the user a login proved.

        :param claims: The verified claims from the provider.
        :param admins: The ``auth.admins`` list, normalized.
        :param now: The current time. ``None`` reads the clock.
        :raises AuthError: The claims carry no usable email, the account is disabled, or the
            pinned subject differs from the one the provider sent.
        :returns: The user, as stored.
        """
        moment = now or dt.datetime.now(tz=dt.UTC)
        try:
            user_id = normalize_user_id(claims.email)
        except ValueError as exc:
            raise AuthError("the provider sent no usable email address") from exc
        pk, sk = user_key(user_id)
        found = self.records.get(pk, sk)
        is_admin = user_id in set(admins)
        if found is None:
            user = User(
                id=user_id,
                email=user_id,
                display_name=claims.name,
                subject=claims.subject,
                is_admin=is_admin,
                created_at=moment,
                updated_at=moment,
                last_login_at=moment,
            )
            if not self.records.put_if_unchanged(user_record(user), None):
                return self.upsert_on_login(claims, admins=admins, now=now)
            LOGGER.info("a new user logged in", extra={"user": user_id, "admin": is_admin})
            return user
        held = User.model_validate(found.data)
        if held.disabled:
            raise AuthError("this account is disabled")
        if held.is_service():
            raise AuthError("a service principal cannot log in")
        if held.subject is not None and held.subject != claims.subject:
            raise AuthError(
                "this address is pinned to a different identity. An admin can reset the pin"
            )
        user = held.model_copy(
            update={
                "subject": claims.subject,
                "display_name": claims.name or held.display_name,
                "email": user_id,
                "is_admin": held.is_admin or is_admin,
                "updated_at": moment,
                "last_login_at": moment,
            }
        )
        self.records.put_if_unchanged(user_record(user, version=found.version + 1), found.version)
        LOGGER.info("a user logged in", extra={"user": user_id})
        return user

    # --- directory writes --------------------------------------------------------------

    def ensure(
        self,
        user_id: str,
        *,
        by: str,
        kind: UserKind = UserKind.HUMAN,
        now: dt.datetime | None = None,
    ) -> User:
        """Return one user, creating a placeholder when none exists.

        An owner grants a role to an address before the person's first login, and an admin
        creates a service principal for an external issuer. Both arrive here.

        :param user_id: The user id, in any spelling.
        :param by: Who asked.
        :param kind: What to create when nothing exists.
        :param now: The current time. ``None`` reads the clock.
        :raises AuthError: The id is not a user id, or the kind contradicts the id shape.
        :returns: The user.
        """
        try:
            normalized = normalize_user_id(user_id)
        except ValueError as exc:
            raise AuthError(str(exc)) from exc
        if (kind is UserKind.SERVICE) != normalized.startswith("svc:"):
            raise AuthError(
                f"{normalized} does not fit the kind {kind.value}. A service principal "
                "starts with svc:, and a person is an email address"
            )
        found = self.get(normalized)
        if found is not None:
            return found
        moment = now or dt.datetime.now(tz=dt.UTC)
        user = User(
            id=normalized,
            email=normalized if kind is UserKind.HUMAN else "",
            kind=kind,
            created_at=moment,
            updated_at=moment,
        )
        if not self.records.put_if_unchanged(user_record(user), None):
            # Somebody wrote the same user first, which is the common reason. A store that
            # refuses every conditional write is the other, and the built user still serves
            # this one call.
            return self.get(normalized) or user
        LOGGER.info("a user was created", extra={"user": normalized, "kind": kind.value, "by": by})
        return user

    def set_admin(self, user_id: str, is_admin: bool, *, by: str) -> User:
        """Grant or revoke the platform admin flag.

        :param user_id: The user id, in any spelling.
        :param is_admin: The new value.
        :param by: Who changed it.
        :raises AuthError: No such user exists, or another writer won.
        :returns: The user, as stored.
        """
        user = self._change(user_id, {"is_admin": is_admin})
        LOGGER.info(
            "a person changed the admin flag",
            extra={"user": user.id, "admin": is_admin, "by": by},
        )
        return user

    def set_disabled(self, user_id: str, disabled: bool, *, by: str) -> User:
        """Turn one account off or on.

        A disabled account cannot log in and its tokens stop working. The caller closes its
        sessions too, through :meth:`sodbreak.auth.sessions.SessionStore.close_all`.

        :param user_id: The user id, in any spelling.
        :param disabled: True turns the account off.
        :param by: Who changed it.
        :raises AuthError: No such user exists, or another writer won.
        :returns: The user, as stored.
        """
        user = self._change(user_id, {"disabled": disabled})
        LOGGER.info(
            "a person changed whether an account may log in",
            extra={"user": user.id, "disabled": disabled, "by": by},
        )
        return user

    def reset_subject(self, user_id: str, *, by: str) -> User:
        """Forget the pinned OIDC subject, so the next login pins a new one.

        :param user_id: The user id, in any spelling.
        :param by: Who reset it.
        :raises AuthError: No such user exists, or another writer won.
        :returns: The user, as stored.
        """
        user = self._change(user_id, {"subject": None})
        LOGGER.info("a person reset a pinned subject", extra={"user": user.id, "by": by})
        return user

    # --- API tokens --------------------------------------------------------------------

    def mint_token(
        self,
        user_id: str,
        name: str,
        *,
        key: str,
        lifetime: dt.timedelta,
        now: dt.datetime | None = None,
    ) -> tuple[ApiToken, str]:
        """Mint one API token for one user.

        :param user_id: The user id, in any spelling.
        :param name: What the person calls it.
        :param key: The signing key.
        :param lifetime: How long it lasts.
        :param now: The current time. ``None`` reads the clock.
        :raises AuthError: No such user exists, or the account is disabled.
        :returns: The stored record and the JWT. The JWT is shown once and stored nowhere.
        """
        user = self.require(user_id)
        if user.disabled:
            raise AuthError("this account is disabled")
        moment = now or dt.datetime.now(tz=dt.UTC)
        token = ApiToken(
            jti=secrets.token_urlsafe(_JTI_BYTES),
            user_id=user.id,
            name=name.strip() or "token",
            created_at=moment,
            expires_at=moment + lifetime,
        )
        self.records.put(token_record(token))
        encoded = mint_token(
            key=key,
            user_id=user.id,
            jti=token.jti,
            issued_at=moment,
            expires_at=token.expires_at,
        )
        LOGGER.info("a person minted an API token", extra={"user": user.id, "token": token.jti})
        return token, encoded

    def token(self, user_id: str, jti: str) -> ApiToken | None:
        """Read one token's record.

        :param user_id: The user id.
        :param jti: The token id.
        :returns: The record, or ``None``.
        """
        pk, sk = api_token_key(user_id, jti)
        found = self.records.get(pk, sk)
        return None if found is None else ApiToken.model_validate(found.data)

    def tokens(self, user_id: str) -> list[ApiToken]:
        """List every token one user holds, newest first, revoked ones included.

        :param user_id: The user id.
        :returns: The records.
        """
        pk, _ = api_token_key(user_id, "")
        found = [
            ApiToken.model_validate(record.data)
            for record in self.records.query(pk, sk_prefix=api_token_prefix())
        ]
        found.sort(key=lambda token: token.created_at, reverse=True)
        return found

    def revoke_token(self, user_id: str, jti: str, *, now: dt.datetime | None = None) -> bool:
        """Revoke one token.

        :param user_id: The user id.
        :param jti: The token id.
        :param now: The current time. ``None`` reads the clock.
        :returns: True when a live token was there to revoke.
        """
        pk, sk = api_token_key(user_id, jti)
        found = self.records.get(pk, sk)
        if found is None:
            return False
        token = ApiToken.model_validate(found.data)
        if token.revoked_at is not None:
            return False
        revoked = token.model_copy(update={"revoked_at": now or dt.datetime.now(tz=dt.UTC)})
        self.records.put(token_record(revoked, version=found.version + 1))
        LOGGER.info("a person revoked an API token", extra={"user": user_id, "token": jti})
        return True

    def touch_token(self, token: ApiToken, *, now: dt.datetime) -> None:
        """Record that one token was used, at most once an hour.

        A write per request would double the cost of every API call for a timestamp nobody
        reads that often, so this writes only when the stored one is an hour old.

        :param token: The token's record.
        :param now: The current time.
        """
        if token.last_used_at is not None and now - token.last_used_at < dt.timedelta(hours=1):
            return
        pk, sk = api_token_key(token.user_id, token.jti)
        found = self.records.get(pk, sk)
        if found is None:
            return
        touched = token.model_copy(update={"last_used_at": now})
        self.records.put_if_unchanged(
            token_record(touched, version=found.version + 1), found.version
        )

    # --- internals ---------------------------------------------------------------------

    def _change(self, user_id: str, changes: dict[str, object]) -> User:
        """Apply a conditional change to one user.

        :param user_id: The user id, in any spelling.
        :param changes: The fields to replace.
        :raises AuthError: No such user exists, or another writer won.
        :returns: The user, as stored.
        """
        held = self.require(user_id)
        pk, sk = user_key(held.id)
        found = self.records.get(pk, sk)
        assert found is not None  # require() read it a moment ago.
        user = held.model_copy(update={**changes, "updated_at": dt.datetime.now(tz=dt.UTC)})
        if not self.records.put_if_unchanged(
            user_record(user, version=found.version + 1), found.version
        ):
            raise AuthError(f"another writer changed {held.id}. Reload and try again")
        return user
