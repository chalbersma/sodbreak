"""Tests for :mod:`sodbreak.projects.secrets`.

The one property that matters most: a plain value reaches no record. Every test that writes
a secret reads the raw record back and asserts the value is not in it.
"""

from __future__ import annotations

import json

import pytest

from sodbreak.models.project import SecretKind
from sodbreak.projects.secrets import (
    KEY_SEPARATOR,
    SecretStore,
    SecretStoreError,
    generate_key,
)
from sodbreak.storage.keys import project_secret_key
from sodbreak.storage.memory import MemoryRecordStore

VALUE = "not-a-real-token-value"


@pytest.fixture
def records() -> MemoryRecordStore:
    return MemoryRecordStore()


@pytest.fixture
def store(records: MemoryRecordStore) -> SecretStore:
    return SecretStore(records=records, project_id="alpha", key=generate_key())


class TestWriteAndRead:
    def test_a_value_round_trips(self, store: SecretStore) -> None:
        store.set("JIRA_TOKEN", VALUE, by="a@b.c", kind=SecretKind.CREDENTIAL)
        assert store.reveal("JIRA_TOKEN") == VALUE

    def test_the_record_holds_no_plain_value(
        self, store: SecretStore, records: MemoryRecordStore
    ) -> None:
        store.set("JIRA_TOKEN", VALUE, by="a@b.c")
        pk, sk = project_secret_key("alpha", "JIRA_TOKEN")
        found = records.get(pk, sk)
        assert found is not None
        assert VALUE not in json.dumps(found.data)

    def test_the_names_carry_the_metadata_and_no_value(self, store: SecretStore) -> None:
        store.set("B_KEY", VALUE, by="a@b.c", kind=SecretKind.API_KEY, note="for vllm")
        store.set("A_KEY", VALUE, by="a@b.c", expose_to_sandbox=True)
        names = store.names()
        assert [secret.name for secret in names] == ["A_KEY", "B_KEY"]
        assert names[0].expose_to_sandbox and not names[1].expose_to_sandbox
        assert names[1].kind is SecretKind.API_KEY
        assert names[1].note == "for vllm"
        assert all(VALUE not in secret.ciphertext for secret in names)

    def test_a_second_set_replaces_the_value_and_keeps_the_creation_time(
        self, store: SecretStore
    ) -> None:
        first = store.set("X", "one", by="a@b.c")
        second = store.set("X", "two", by="b@b.c")
        assert store.reveal("X") == "two"
        assert second.created_at == first.created_at
        assert second.set_by == "b@b.c"

    def test_an_absent_secret_reveals_none(self, store: SecretStore) -> None:
        assert store.reveal("ABSENT") is None
        assert store.get("ABSENT") is None

    def test_an_empty_value_is_refused(self, store: SecretStore) -> None:
        with pytest.raises(SecretStoreError, match="empty"):
            store.set("X", "", by="a@b.c")

    def test_a_bad_name_is_refused(self, store: SecretStore) -> None:
        with pytest.raises(Exception, match="name"):
            store.set("lower", VALUE, by="a@b.c")

    def test_delete_removes_the_record(self, store: SecretStore) -> None:
        store.set("X", VALUE, by="a@b.c")
        assert store.delete("X", by="a@b.c")
        assert not store.delete("X", by="a@b.c")
        assert store.reveal("X") is None

    def test_reveal_all_can_keep_only_the_sandbox_ones(self, store: SecretStore) -> None:
        store.set("HOST_ONLY", "h", by="a@b.c")
        store.set("IN_SANDBOX", "s", by="a@b.c", expose_to_sandbox=True)
        assert store.reveal_all() == {"HOST_ONLY": "h", "IN_SANDBOX": "s"}
        assert store.reveal_all(sandbox_only=True) == {"IN_SANDBOX": "s"}


class TestNoKey:
    def test_no_key_refuses_a_write_and_names_the_variable(
        self, records: MemoryRecordStore
    ) -> None:
        store = SecretStore(records=records, project_id="alpha", key=None)
        assert not store.has_key()
        with pytest.raises(SecretStoreError, match="SODBREAK_SECRETS_KEY"):
            store.set("X", VALUE, by="a@b.c")

    def test_an_empty_key_counts_as_no_key(self, records: MemoryRecordStore) -> None:
        assert not SecretStore(records=records, project_id="alpha", key="  ").has_key()

    def test_no_key_still_lists_names(self, records: MemoryRecordStore, store: SecretStore) -> None:
        store.set("X", VALUE, by="a@b.c")
        blind = SecretStore(records=records, project_id="alpha", key=None)
        assert [secret.name for secret in blind.names()] == ["X"]
        with pytest.raises(SecretStoreError):
            blind.reveal("X")

    def test_a_value_that_is_not_a_fernet_key_is_refused(self, records: MemoryRecordStore) -> None:
        store = SecretStore(records=records, project_id="alpha", key="not-a-key")
        with pytest.raises(SecretStoreError, match="not a Fernet key"):
            store.set("X", VALUE, by="a@b.c")


class TestRotation:
    def test_a_second_key_decrypts_what_the_first_wrote(self, records: MemoryRecordStore) -> None:
        old, new = generate_key(), generate_key()
        SecretStore(records=records, project_id="alpha", key=old).set("X", VALUE, by="a@b.c")
        both = SecretStore(records=records, project_id="alpha", key=f"{new}{KEY_SEPARATOR}{old}")
        assert both.reveal("X") == VALUE

    def test_rotate_rewrites_under_the_first_key(self, records: MemoryRecordStore) -> None:
        old, new = generate_key(), generate_key()
        SecretStore(records=records, project_id="alpha", key=old).set("X", VALUE, by="a@b.c")
        both = SecretStore(records=records, project_id="alpha", key=f"{new}{KEY_SEPARATOR}{old}")
        assert both.rotate() == 1
        only_new = SecretStore(records=records, project_id="alpha", key=new)
        assert only_new.reveal("X") == VALUE

    def test_the_old_key_alone_stops_decrypting_after_a_rotation(
        self, records: MemoryRecordStore
    ) -> None:
        old, new = generate_key(), generate_key()
        SecretStore(records=records, project_id="alpha", key=old).set("X", VALUE, by="a@b.c")
        SecretStore(records=records, project_id="alpha", key=f"{new}{KEY_SEPARATOR}{old}").rotate()
        with pytest.raises(SecretStoreError, match="no configured key decrypts X"):
            SecretStore(records=records, project_id="alpha", key=old).reveal("X")

    def test_a_rotation_with_no_decrypting_key_refuses(self, records: MemoryRecordStore) -> None:
        SecretStore(records=records, project_id="alpha", key=generate_key()).set(
            "X", VALUE, by="a@b.c"
        )
        with pytest.raises(SecretStoreError, match="Add the key that wrote it"):
            SecretStore(records=records, project_id="alpha", key=generate_key()).rotate()

    def test_two_projects_do_not_see_each_other(self, records: MemoryRecordStore) -> None:
        key = generate_key()
        SecretStore(records=records, project_id="alpha", key=key).set("X", "a", by="a@b.c")
        SecretStore(records=records, project_id="beta", key=key).set("X", "b", by="a@b.c")
        assert SecretStore(records=records, project_id="alpha", key=key).reveal("X") == "a"
        assert SecretStore(records=records, project_id="beta", key=key).reveal("X") == "b"


class TestTheRunKinds:
    """A secret says which runs reach it, and an older record reaches every run."""

    def test_the_default_is_every_kind(self, store: SecretStore) -> None:
        from sodbreak.models.project import SecretUse

        secret = store.set("A_KEY", VALUE, by="a@b.c", expose_to_sandbox=True)
        assert secret.uses == list(SecretUse)
        assert secret.reaches("cycle") and secret.reaches("ops") and secret.reaches("planning")

    def test_a_named_kind_is_stored_sorted_and_deduplicated(self, store: SecretStore) -> None:
        from sodbreak.models.project import SecretUse

        secret = store.set(
            "A_KEY", VALUE, by="a@b.c", expose_to_sandbox=True, uses=["ops", "ops", "cycle"]
        )
        assert secret.uses == [SecretUse.CYCLE, SecretUse.OPS]
        assert secret.reaches("ops")
        assert not secret.reaches("planning")

    def test_a_host_secret_reaches_no_sandbox(self, store: SecretStore) -> None:
        secret = store.set("JIRA_TOKEN", VALUE, by="a@b.c", uses=["ops"])
        assert not secret.reaches("ops")

    def test_a_record_with_no_uses_reads_as_every_run(self, store: SecretStore) -> None:
        from sodbreak.models.project import ProjectSecret

        older = ProjectSecret(
            project_id="p", name="OLD", ciphertext="x", expose_to_sandbox=True, uses=[]
        )
        assert older.reaches("cycle") and older.reaches("ops")
