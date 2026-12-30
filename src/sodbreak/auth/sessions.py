"""The browser sessions.

The cookie carries two values, the user id and the session id, signed by Flask. The record
store holds the session itself. So a logout deletes one record and the cookie stops working
on every web replica at once, and a session expires on the server whatever the cookie says.

A login always opens a new session. Reusing the one the browser already held would let an
attacker who planted a session id before the login own it afterwards, which is session
fixation. The old id simply never authenticates again.

:var SESSION_ID_BYTES: How many random bytes a session id holds.
"""

from __future__ import annotations

import datetime as dt
import secrets
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sodbreak.logging import get_logger
from sodbreak.models.auth import Session
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import session_key, session_prefix

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.storage.base import RecordStore

__all__ = ["SESSION_ID_BYTES", "SessionStore", "session_record"]

LOGGER = get_logger(__name__)

#: How many random bytes a session id holds. 32 bytes is 256 bits, which nobody guesses.
SESSION_ID_BYTES = 32

#: How much of the user agent string a session keeps. It is a reading aid on the profile page
#: and nothing more, so a long one is cut.
_USER_AGENT_CHARS = 200


def session_record(session: Session, *, version: int = 0) -> Record:
    """Build the record one session travels in.

    The record carries no status, so the status index never holds a session.

    :param session: The session.
    :param version: The version to write.
    :returns: The record.
    """
    pk, sk = session_key(session.user_id, session.id)
    return Record(
        pk=pk,
        sk=sk,
        kind=RecordKind.SESSION,
        data=session.model_dump(mode="json"),
        version=version,
    )


@dataclass(slots=True)
class SessionStore:
    """Open, read, and close sessions.

    :ivar records: The record store.
    :ivar lifetime: How long a new session lasts.
    """

    records: RecordStore
    lifetime: dt.timedelta = dt.timedelta(hours=12)

    def open(
        self, user_id: str, *, now: dt.datetime | None = None, user_agent: str = ""
    ) -> Session:
        """Open a new session for one user.

        :param user_id: The normalized user id.
        :param now: The current time. ``None`` reads the clock.
        :param user_agent: What the browser said it was.
        :returns: The new session, with a fresh id.
        """
        moment = now or dt.datetime.now(tz=dt.UTC)
        session = Session(
            id=secrets.token_urlsafe(SESSION_ID_BYTES),
            user_id=user_id,
            created_at=moment,
            expires_at=moment + self.lifetime,
            user_agent=user_agent[:_USER_AGENT_CHARS],
        )
        self.records.put(session_record(session))
        LOGGER.info("a session opened", extra={"user": user_id})
        return session

    def read(
        self, user_id: str, session_id: str, *, now: dt.datetime | None = None
    ) -> Session | None:
        """Read one session, if it still authenticates.

        :param user_id: The user id from the cookie.
        :param session_id: The session id from the cookie.
        :param now: The current time. ``None`` reads the clock.
        :returns: The session, or ``None`` when it is absent, revoked, or expired.
        """
        pk, sk = session_key(user_id, session_id)
        found = self.records.get(pk, sk)
        if found is None:
            return None
        session = Session.model_validate(found.data)
        if not session.is_live(now or dt.datetime.now(tz=dt.UTC)):
            return None
        return session

    def close(self, user_id: str, session_id: str) -> bool:
        """Close one session, so its cookie never authenticates again.

        :param user_id: The user id.
        :param session_id: The session id.
        :returns: True when a session was there to close.
        """
        pk, sk = session_key(user_id, session_id)
        closed = self.records.delete(pk, sk)
        if closed:
            LOGGER.info("a session closed", extra={"user": user_id})
        return closed

    def live(self, user_id: str, *, now: dt.datetime | None = None) -> list[Session]:
        """List the sessions one user still holds.

        :param user_id: The user id.
        :param now: The current time. ``None`` reads the clock.
        :returns: The live sessions, newest first.
        """
        moment = now or dt.datetime.now(tz=dt.UTC)
        pk, _ = session_key(user_id, "")
        found = [
            Session.model_validate(record.data)
            for record in self.records.query(pk, sk_prefix=session_prefix())
        ]
        live = [session for session in found if session.is_live(moment)]
        live.sort(key=lambda session: session.created_at, reverse=True)
        return live

    def close_all(self, user_id: str) -> int:
        """Close every session one user holds.

        A person who lost a laptop presses this. An admin who disables a user calls it too,
        so the disable takes effect before the sessions would have expired.

        :param user_id: The user id.
        :returns: How many sessions closed, expired ones included.
        """
        pk, _ = session_key(user_id, "")
        closed = 0
        for record in self.records.query(pk, sk_prefix=session_prefix()):
            if self.records.delete(record.pk, record.sk):
                closed += 1
        LOGGER.info("every session closed", extra={"user": user_id, "count": closed})
        return closed
