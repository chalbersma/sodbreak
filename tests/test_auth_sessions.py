"""Tests for :mod:`sodbreak.auth.sessions`.

Two rules matter. Every login opens a session with a fresh id, which closes session fixation.
A closed or expired session never authenticates again, whatever the cookie says.
"""

from __future__ import annotations

import datetime as dt

import pytest

from sodbreak.auth.sessions import SessionStore
from sodbreak.storage.memory import MemoryRecordStore

NOW = dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.UTC)


@pytest.fixture
def store() -> SessionStore:
    return SessionStore(records=MemoryRecordStore(), lifetime=dt.timedelta(hours=2))


class TestSessions:
    def test_a_login_opens_a_session_that_reads_back(self, store: SessionStore) -> None:
        opened = store.open("a@b.c", now=NOW, user_agent="Mozilla/5.0")
        found = store.read("a@b.c", opened.id, now=NOW)
        assert found is not None
        assert found.user_id == "a@b.c"
        assert found.user_agent == "Mozilla/5.0"
        assert found.expires_at == NOW + dt.timedelta(hours=2)

    def test_every_login_gets_a_fresh_id(self, store: SessionStore) -> None:
        """The id a browser held before the login never authenticates afterwards."""
        first = store.open("a@b.c", now=NOW)
        second = store.open("a@b.c", now=NOW)
        assert first.id != second.id
        assert len(first.id) > 32

    def test_an_expired_session_reads_as_none(self, store: SessionStore) -> None:
        opened = store.open("a@b.c", now=NOW)
        assert store.read("a@b.c", opened.id, now=NOW + dt.timedelta(hours=2)) is None

    def test_a_closed_session_reads_as_none(self, store: SessionStore) -> None:
        opened = store.open("a@b.c", now=NOW)
        assert store.close("a@b.c", opened.id)
        assert store.read("a@b.c", opened.id, now=NOW) is None
        assert not store.close("a@b.c", opened.id)

    def test_another_users_cookie_cannot_read_a_session(self, store: SessionStore) -> None:
        opened = store.open("a@b.c", now=NOW)
        assert store.read("x@b.c", opened.id, now=NOW) is None

    def test_live_lists_the_open_ones_newest_first(self, store: SessionStore) -> None:
        old = store.open("a@b.c", now=NOW - dt.timedelta(hours=1))
        new = store.open("a@b.c", now=NOW)
        store.open("a@b.c", now=NOW - dt.timedelta(hours=3))
        assert [session.id for session in store.live("a@b.c", now=NOW)] == [new.id, old.id]

    def test_close_all_ends_every_session(self, store: SessionStore) -> None:
        store.open("a@b.c", now=NOW)
        store.open("a@b.c", now=NOW)
        store.open("x@b.c", now=NOW)
        assert store.close_all("a@b.c") == 2
        assert store.live("a@b.c", now=NOW) == []
        assert len(store.live("x@b.c", now=NOW)) == 1

    def test_a_long_user_agent_is_trimmed(self, store: SessionStore) -> None:
        opened = store.open("a@b.c", now=NOW, user_agent="x" * 1000)
        assert len(opened.user_agent) == 200
