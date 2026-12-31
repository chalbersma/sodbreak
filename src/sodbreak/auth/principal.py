"""Turn what a request carried into one principal.

Three things can prove who a request is, and each one arrives a different way.

A **session cookie** carries a user id and a session id. The web layer reads the cookie and
calls :meth:`PrincipalResolver.from_session`.

A **bearer token** is either a token sodbreak minted or a token a configured external issuer
signed. :meth:`PrincipalResolver.from_bearer` tries the first and then the second.

The **dev user** is a configured id that every page request becomes, as an admin, with no
proof at all. :meth:`PrincipalResolver.dev` returns it. ``make dev`` and the test suite use
it, and ``auth.dev_user`` refuses to coexist with a real provider.

Every path ends in :meth:`PrincipalResolver._build`, which refuses a disabled account and
folds the enabled projects' ACLs into the principal's roles. So a route checks
:meth:`~sodbreak.models.auth.Principal.can` and reads nothing.

This module knows nothing about Flask. The cookie and the header are the web layer's to read.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sodbreak.auth.tokens import TokenError, read_token
from sodbreak.auth.users import AuthError
from sodbreak.logging import get_logger
from sodbreak.models.auth import Principal, User, UserKind, Via
from sodbreak.storage.base import StorageError

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Callable

    from sodbreak.auth.sessions import SessionStore
    from sodbreak.auth.tokens import ExternalVerifier
    from sodbreak.auth.users import UserDirectory
    from sodbreak.projects.catalog import ProjectCatalog

__all__ = ["PrincipalResolver"]

LOGGER = get_logger(__name__)


@dataclass(slots=True)
class PrincipalResolver:
    """Build a principal from a cookie, a bearer token, or the dev user.

    :ivar users: The user directory.
    :ivar sessions: The session store.
    :ivar catalog: The project catalog, for the roles.
    :ivar token_key: The key that verifies a minted token. ``None`` accepts none.
    :ivar verifier: The external token verifier. ``None`` accepts none.
    :ivar dev_user: The configured dev user id, or an empty string.
    :ivar now: The clock. A test replaces it.
    """

    users: UserDirectory
    sessions: SessionStore
    catalog: ProjectCatalog
    token_key: str | None = None
    verifier: ExternalVerifier | None = None
    dev_user: str = ""
    now: Callable[[], dt.datetime] = lambda: dt.datetime.now(tz=dt.UTC)

    def from_session(self, user_id: str, session_id: str) -> Principal | None:
        """Resolve a session cookie.

        :param user_id: The user id the cookie carries.
        :param session_id: The session id the cookie carries.
        :returns: The principal, or ``None`` when the session does not authenticate.
        """
        session = self.sessions.read(user_id, session_id, now=self.now())
        if session is None:
            return None
        user = self.users.get(session.user_id)
        if user is None:
            return None
        return self._build(user, Via.SESSION)

    def from_bearer(self, token: str) -> Principal | None:
        """Resolve a bearer token, minted or external.

        A minted token is tried first, because it is the common case and the cheaper check.
        An external token is tried when a verifier is configured. A refusal logs the reason
        at debug level and never the token.

        :param token: The compact JWT.
        :returns: The principal, or ``None`` when neither path accepts it.
        """
        moment = self.now()
        if self.token_key:
            try:
                claims = read_token(token, key=self.token_key, now=moment)
            except TokenError as exc:
                LOGGER.debug("a bearer token is not a minted one", extra={"reason": str(exc)})
            else:
                return self._from_minted(claims.user_id, claims.jti, moment)
        if self.verifier is not None:
            try:
                match = self.verifier.verify(token, now=moment)
            except TokenError as exc:
                LOGGER.debug("a bearer token is not an external one", extra={"reason": str(exc)})
            else:
                user = self.users.get(match.user_id)
                if user is None or not user.is_service():
                    LOGGER.warning(
                        "an external token matched an issuer whose principal does not exist",
                        extra={"issuer": match.name, "user": match.user_id},
                    )
                    return None
                return self._build(user, Via.ISSUER)
        return None

    def dev(self) -> Principal | None:
        """Resolve the dev user, when one is configured.

        The user is created on first use and marked admin in the principal alone. Nothing
        is written to make it an admin, so a store a dev shell touched carries no admin that
        a later real deployment would inherit.

        A store that does not answer still yields the dev user, built in memory. The dev
        shell is where a person goes to read why the store does not answer, so the pages
        have to render.

        :returns: The principal, or ``None`` when no dev user is configured.
        """
        if not self.dev_user:
            return None
        try:
            user = self.users.ensure(self.dev_user, by="dev", kind=UserKind.HUMAN, now=self.now())
        except (StorageError, AuthError) as exc:
            LOGGER.debug("the dev user is not stored", extra={"reason": str(exc)})
            user = User(id=self.dev_user, email=self.dev_user)
        return self._build(user.model_copy(update={"is_admin": True}), Via.DEV)

    def _from_minted(self, user_id: str, jti: str, moment: dt.datetime) -> Principal | None:
        """Finish resolving a minted token against its record.

        :param user_id: The ``sub`` claim.
        :param jti: The ``jti`` claim.
        :param moment: The current time.
        :returns: The principal, or ``None`` when the record is absent, revoked, or expired.
        """
        record = self.users.token(user_id, jti)
        if record is None or not record.is_live(moment):
            return None
        user = self.users.get(user_id)
        if user is None:
            return None
        principal = self._build(user, Via.TOKEN)
        if principal is not None:
            self.users.touch_token(record, now=moment)
        return principal

    def _build(self, user: User, via: Via) -> Principal | None:
        """Build the principal, or refuse a disabled account.

        :param user: The user.
        :param via: How the request proved itself.
        :returns: The principal, or ``None`` for a disabled account.
        """
        if user.disabled:
            return None
        try:
            roles = self.catalog.roles_for(user.id)
        except StorageError as exc:
            # No roles rather than no principal. An admin still reaches the pages that say
            # why the store is down, and everyone else reads a refusal rather than a 500.
            LOGGER.warning("the project roles could not be read", extra={"reason": str(exc)})
            roles = {}
        return Principal(user=user, via=via, roles=roles)
