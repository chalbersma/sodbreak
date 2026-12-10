"""Tests for the record envelope, the in-memory stores, and the buffered writer.

The in-memory stores define the behaviour the DynamoDB and S3 stores must match. So
:class:`TestRecordStoreContract` and :class:`TestBlobStoreContract` are written against the
Protocol rather than against the class, and ``tests/test_storage_aws.py`` reuses them under
``moto``. A behaviour that holds in memory and not against AWS is a bug in one of the two,
and a shared contract test is what makes it visible.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from sodbreak.config import Settings, load_settings
from sodbreak.storage import blob_store, record_store
from sodbreak.storage.base import (
    MAX_ITEM_BYTES,
    BlobNotFoundError,
    BlobStore,
    Record,
    RecordKind,
    RecordStore,
)
from sodbreak.storage.blobs import JsonLinesWriter
from sodbreak.storage.memory import MemoryBlobStore, MemoryRecordStore

NOW = dt.datetime(2026, 12, 7, 12, 0, tzinfo=dt.UTC)


def record(
    pk: str = "PROJECT#sodbreak",
    sk: str = "META",
    kind: RecordKind = RecordKind.PROJECT,
    **changes: object,
) -> Record:
    """Build a record, with any field replaced.

    :param pk: The partition key.
    :param sk: The sort key.
    :param kind: The record kind.
    :param changes: Other fields to set.
    :returns: The record.
    """
    fields: dict[str, object] = {"pk": pk, "sk": sk, "kind": kind}
    fields.update(changes)
    return Record(**fields)  # type: ignore[arg-type]


@pytest.fixture
def records() -> MemoryRecordStore:
    """Return an empty in-memory record store.

    :returns: The store.
    """
    return MemoryRecordStore()


@pytest.fixture
def blobs() -> MemoryBlobStore:
    """Return an empty in-memory blob store.

    :returns: The store.
    """
    return MemoryBlobStore()


class TestRecord:
    """The envelope every structured item travels in."""

    def test_a_record_defaults_to_an_empty_payload(self) -> None:
        assert record().data == {}

    def test_a_record_defaults_to_version_zero(self) -> None:
        assert record().version == 0

    def test_a_record_defaults_to_no_status(self) -> None:
        assert record().status is None

    def test_an_empty_partition_key_fails_validation(self) -> None:
        with pytest.raises(ValidationError):
            record(pk="")

    def test_an_empty_sort_key_fails_validation(self) -> None:
        with pytest.raises(ValidationError):
            record(sk="")

    def test_a_negative_version_fails_validation(self) -> None:
        with pytest.raises(ValidationError):
            record(version=-1)

    def test_a_naive_timestamp_gains_utc(self) -> None:
        naive = dt.datetime(2026, 12, 7, 12, 0)
        assert record(updated_at=naive).updated_at.tzinfo is dt.UTC

    def test_an_aware_timestamp_keeps_its_zone(self) -> None:
        zone = dt.timezone(dt.timedelta(hours=-5))
        aware = dt.datetime(2026, 12, 7, 12, 0, tzinfo=zone)
        assert record(updated_at=aware).updated_at.tzinfo is zone

    def test_the_payload_renders_as_compact_json(self) -> None:
        rendered = record(data={"a": 1, "b": "two"}).payload_json()
        assert rendered == '{"a":1,"b":"two"}'

    def test_a_date_in_the_payload_renders_as_a_string(self) -> None:
        rendered = record(data={"until": dt.date(2026, 12, 7)}).payload_json()
        assert json.loads(rendered) == {"until": "2026-12-07"}

    def test_a_float_survives_the_payload_round_trip(self) -> None:
        held = record(data={"usd": 1.23456})
        assert json.loads(held.payload_json())["usd"] == 1.23456

    def test_a_small_record_fits_one_item(self) -> None:
        assert record().fits() is True

    def test_an_oversized_record_does_not_fit(self) -> None:
        assert record(data={"body": "x" * (MAX_ITEM_BYTES + 1)}).fits() is False

    def test_a_bump_raises_the_version_by_one(self) -> None:
        assert record(version=4).bumped().version == 5

    def test_a_bump_refreshes_the_timestamp(self) -> None:
        held = record(updated_at=NOW)
        assert held.bumped().updated_at > NOW

    def test_a_bump_applies_the_supplied_changes(self) -> None:
        bumped = record().bumped(status="queued", data={"a": 1})
        assert bumped.status == "queued"
        assert bumped.data == {"a": 1}

    def test_a_bump_leaves_the_original_untouched(self) -> None:
        held = record(version=4)
        held.bumped(status="queued")
        assert held.version == 4
        assert held.status is None

    def test_every_kind_has_a_lowercase_value(self) -> None:
        assert all(str(kind) == str(kind).lower() for kind in RecordKind)


class TestRecordStoreContract:
    """Behaviour every record store must share.

    ``tests/test_storage_aws.py`` subclasses this against DynamoDB under ``moto``, so each
    check runs twice. The ``records`` fixture is what the subclass replaces.
    """

    def test_the_store_satisfies_the_protocol(self, records: RecordStore) -> None:
        assert isinstance(records, RecordStore)

    def test_a_record_round_trips(self, records: RecordStore) -> None:
        records.put(record(data={"maturity": 3}))
        found = records.get("PROJECT#sodbreak", "META")
        assert found is not None
        assert found.data == {"maturity": 3}

    def test_a_float_survives_the_round_trip_exactly(self, records: RecordStore) -> None:
        records.put(record(data={"usd": 1.23456, "quorum": 0.9}))
        found = records.get("PROJECT#sodbreak", "META")
        assert found is not None
        assert found.data == {"usd": 1.23456, "quorum": 0.9}

    def test_the_kind_survives_the_round_trip(self, records: RecordStore) -> None:
        records.put(record(kind=RecordKind.VERDICT))
        found = records.get("PROJECT#sodbreak", "META")
        assert found is not None
        assert found.kind is RecordKind.VERDICT

    def test_the_timestamp_survives_the_round_trip(self, records: RecordStore) -> None:
        records.put(record(updated_at=NOW))
        found = records.get("PROJECT#sodbreak", "META")
        assert found is not None
        assert found.updated_at == NOW

    def test_an_absent_record_reads_back_as_none(self, records: RecordStore) -> None:
        assert records.get("PROJECT#nobody", "META") is None

    def test_a_second_put_replaces_the_first(self, records: RecordStore) -> None:
        records.put(record(data={"maturity": 1}))
        records.put(record(data={"maturity": 2}))
        found = records.get("PROJECT#sodbreak", "META")
        assert found is not None
        assert found.data == {"maturity": 2}

    def test_a_query_returns_one_partition_in_sort_order(self, records: RecordStore) -> None:
        for index, stage in enumerate(["improve", "plan", "act", "observe"]):
            records.put(
                record(
                    pk="CYCLE#cy-1",
                    sk=f"STAGE#{index:02d}#{stage}",
                    kind=RecordKind.STAGE,
                )
            )
        found = records.query("CYCLE#cy-1")
        assert [item.sk.split("#")[-1] for item in found] == [
            "improve",
            "plan",
            "act",
            "observe",
        ]

    def test_a_query_sees_no_other_partition(self, records: RecordStore) -> None:
        records.put(record(pk="CYCLE#cy-1", sk="META", kind=RecordKind.CYCLE))
        records.put(record(pk="CYCLE#cy-2", sk="META", kind=RecordKind.CYCLE))
        assert len(records.query("CYCLE#cy-1")) == 1

    def test_a_prefix_narrows_a_query(self, records: RecordStore) -> None:
        records.put(record(pk="COUNCIL#c-1", sk="META", kind=RecordKind.COUNCIL))
        records.put(record(pk="COUNCIL#c-1", sk="BALLOT#01#m-1", kind=RecordKind.BALLOT))
        records.put(record(pk="COUNCIL#c-1", sk="BALLOT#02#m-1", kind=RecordKind.BALLOT))
        found = records.query("COUNCIL#c-1", sk_prefix="BALLOT#01#")
        assert [item.sk for item in found] == ["BALLOT#01#m-1"]

    def test_a_limit_caps_a_query(self, records: RecordStore) -> None:
        for index in range(5):
            records.put(record(pk="COUNCIL#c-1", sk=f"BALLOT#01#m-{index}", kind=RecordKind.BALLOT))
        assert len(records.query("COUNCIL#c-1", limit=2)) == 2

    def test_an_empty_partition_queries_to_nothing(self, records: RecordStore) -> None:
        assert records.query("CYCLE#nobody") == []

    def test_a_status_query_finds_the_matching_records(self, records: RecordStore) -> None:
        records.put(record(pk="WORK#SOD-1", sk="META", kind=RecordKind.WORK, status="queued"))
        records.put(record(pk="WORK#SOD-2", sk="META", kind=RecordKind.WORK, status="done"))
        found = records.query_status("queued")
        assert [item.pk for item in found] == ["WORK#SOD-1"]

    def test_a_status_query_returns_the_newest_first(self, records: RecordStore) -> None:
        records.put(
            record(
                pk="WORK#SOD-1",
                sk="META",
                kind=RecordKind.WORK,
                status="queued",
                updated_at=NOW,
            )
        )
        records.put(
            record(
                pk="WORK#SOD-2",
                sk="META",
                kind=RecordKind.WORK,
                status="queued",
                updated_at=NOW + dt.timedelta(hours=1),
            )
        )
        found = records.query_status("queued")
        assert [item.pk for item in found] == ["WORK#SOD-2", "WORK#SOD-1"]

    def test_a_record_with_no_status_never_reaches_the_index(self, records: RecordStore) -> None:
        records.put(record(pk="WORK#SOD-1", sk="META", kind=RecordKind.WORK))
        assert records.query_status("queued") == []

    def test_a_status_query_takes_a_limit(self, records: RecordStore) -> None:
        for index in range(4):
            records.put(
                record(
                    pk=f"WORK#SOD-{index}",
                    sk="META",
                    kind=RecordKind.WORK,
                    status="queued",
                    updated_at=NOW + dt.timedelta(minutes=index),
                )
            )
        assert len(records.query_status("queued", limit=2)) == 2

    def test_a_first_write_succeeds_when_the_item_must_be_absent(
        self, records: RecordStore
    ) -> None:
        assert records.put_if_unchanged(record(), expected_version=None) is True

    def test_a_second_write_fails_when_the_item_must_be_absent(self, records: RecordStore) -> None:
        records.put(record())
        assert records.put_if_unchanged(record(), expected_version=None) is False

    def test_a_write_succeeds_when_the_version_matches(self, records: RecordStore) -> None:
        held = record(version=0)
        records.put(held)
        assert records.put_if_unchanged(held.bumped(), expected_version=0) is True

    def test_a_write_fails_when_the_version_moved(self, records: RecordStore) -> None:
        held = record(version=0)
        records.put(held)
        records.put(held.bumped())
        assert records.put_if_unchanged(held.bumped(), expected_version=0) is False

    def test_a_versioned_write_to_an_absent_item_fails(self, records: RecordStore) -> None:
        assert records.put_if_unchanged(record(version=1), expected_version=0) is False

    def test_the_winner_of_a_race_is_the_stored_record(self, records: RecordStore) -> None:
        held = record(version=0, data={"owner": "none"})
        records.put(held)
        records.put_if_unchanged(held.bumped(data={"owner": "worker-1"}), 0)
        records.put_if_unchanged(held.bumped(data={"owner": "worker-2"}), 0)
        found = records.get(held.pk, held.sk)
        assert found is not None
        assert found.data == {"owner": "worker-1"}

    def test_a_delete_removes_the_record(self, records: RecordStore) -> None:
        records.put(record())
        assert records.delete("PROJECT#sodbreak", "META") is True
        assert records.get("PROJECT#sodbreak", "META") is None

    def test_a_delete_of_an_absent_record_reports_false(self, records: RecordStore) -> None:
        assert records.delete("PROJECT#nobody", "META") is False

    def test_describe_names_the_backend(self, records: RecordStore) -> None:
        assert records.describe()["backend"] in {"memory", "dynamo"}

    def test_ensure_is_safe_to_call_twice(self, records: RecordStore) -> None:
        records.ensure()
        assert records.ensure() is False


class TestMemoryRecordStore:
    """Behaviour the in-memory store adds on top of the contract."""

    def test_ensure_creates_nothing(self, records: MemoryRecordStore) -> None:
        assert records.ensure() is False

    def test_describe_counts_the_items(self, records: MemoryRecordStore) -> None:
        records.put(record(pk="CYCLE#cy-1", sk="META", kind=RecordKind.CYCLE))
        records.put(record(pk="CYCLE#cy-1", sk="PLAN", kind=RecordKind.PLAN))
        described = records.describe()
        assert described == {"backend": "memory", "items": 2, "partitions": 1}

    def test_a_mutated_read_does_not_change_the_store(self, records: MemoryRecordStore) -> None:
        records.put(record(data={"maturity": 1}))
        found = records.get("PROJECT#sodbreak", "META")
        assert found is not None
        found.data["maturity"] = 99
        again = records.get("PROJECT#sodbreak", "META")
        assert again is not None
        assert again.data == {"maturity": 1}

    def test_a_mutated_write_does_not_change_the_store(self, records: MemoryRecordStore) -> None:
        held = record(data={"maturity": 1})
        records.put(held)
        held.data["maturity"] = 99
        found = records.get("PROJECT#sodbreak", "META")
        assert found is not None
        assert found.data == {"maturity": 1}

    def test_clear_empties_the_store(self, records: MemoryRecordStore) -> None:
        records.put(record())
        records.clear()
        assert records.describe()["items"] == 0


class TestBlobStoreContract:
    """Behaviour every blob store must share."""

    def test_the_store_satisfies_the_protocol(self, blobs: BlobStore) -> None:
        assert isinstance(blobs, BlobStore)

    def test_bytes_round_trip(self, blobs: BlobStore) -> None:
        blobs.put_bytes("diffs/cy-1/step-3.patch", b"diff --git a b")
        assert blobs.get_bytes("diffs/cy-1/step-3.patch") == b"diff --git a b"

    def test_text_round_trips(self, blobs: BlobStore) -> None:
        blobs.put_text("notes.txt", "a council met")
        assert blobs.get_text("notes.txt") == "a council met"

    def test_a_non_ascii_character_survives_the_round_trip(self, blobs: BlobStore) -> None:
        blobs.put_text("notes.txt", "président")
        assert blobs.get_text("notes.txt") == "président"

    def test_an_absent_object_raises(self, blobs: BlobStore) -> None:
        with pytest.raises(BlobNotFoundError, match="no object at"):
            blobs.get_bytes("nothing/here")

    def test_an_absent_object_raises_on_the_text_read_too(self, blobs: BlobStore) -> None:
        with pytest.raises(BlobNotFoundError):
            blobs.get_text("nothing/here")

    def test_a_written_object_exists(self, blobs: BlobStore) -> None:
        blobs.put_text("notes.txt", "x")
        assert blobs.exists("notes.txt") is True

    def test_an_absent_object_does_not_exist(self, blobs: BlobStore) -> None:
        assert blobs.exists("notes.txt") is False

    def test_append_creates_the_object(self, blobs: BlobStore) -> None:
        blobs.append_lines("transcripts/cy-1/c-1.jsonl", ['{"type":"brief"}'])
        assert blobs.get_text("transcripts/cy-1/c-1.jsonl") == '{"type":"brief"}\n'

    def test_append_adds_to_the_end(self, blobs: BlobStore) -> None:
        key = "transcripts/cy-1/c-1.jsonl"
        blobs.append_lines(key, ['{"n":1}'])
        blobs.append_lines(key, ['{"n":2}', '{"n":3}'])
        assert blobs.get_text(key).splitlines() == ['{"n":1}', '{"n":2}', '{"n":3}']

    def test_append_of_nothing_creates_no_object(self, blobs: BlobStore) -> None:
        blobs.append_lines("transcripts/cy-1/c-1.jsonl", [])
        assert blobs.exists("transcripts/cy-1/c-1.jsonl") is False

    def test_a_listing_returns_sorted_keys(self, blobs: BlobStore) -> None:
        for name in ["b", "a", "c"]:
            blobs.put_text(f"transcripts/cy-1/{name}.jsonl", "x")
        assert blobs.list_keys("transcripts/cy-1/") == [
            "transcripts/cy-1/a.jsonl",
            "transcripts/cy-1/b.jsonl",
            "transcripts/cy-1/c.jsonl",
        ]

    def test_a_prefix_narrows_a_listing(self, blobs: BlobStore) -> None:
        blobs.put_text("transcripts/cy-1/a.jsonl", "x")
        blobs.put_text("transcripts/cy-2/b.jsonl", "x")
        assert blobs.list_keys("transcripts/cy-1/") == ["transcripts/cy-1/a.jsonl"]

    def test_an_empty_prefix_lists_everything(self, blobs: BlobStore) -> None:
        blobs.put_text("transcripts/cy-1/a.jsonl", "x")
        blobs.put_text("diffs/cy-1/step-1.patch", "x")
        assert len(blobs.list_keys()) == 2

    def test_a_listing_takes_a_limit(self, blobs: BlobStore) -> None:
        for index in range(5):
            blobs.put_text(f"transcripts/cy-1/{index}.jsonl", "x")
        assert len(blobs.list_keys("transcripts/", limit=2)) == 2

    def test_a_listing_of_an_unused_prefix_is_empty(self, blobs: BlobStore) -> None:
        assert blobs.list_keys("nothing/") == []

    def test_a_delete_removes_the_object(self, blobs: BlobStore) -> None:
        blobs.put_text("notes.txt", "x")
        assert blobs.delete("notes.txt") is True
        assert blobs.exists("notes.txt") is False

    def test_a_delete_of_an_absent_object_reports_false(self, blobs: BlobStore) -> None:
        assert blobs.delete("notes.txt") is False

    def test_describe_names_the_backend(self, blobs: BlobStore) -> None:
        assert blobs.describe()["backend"] in {"memory", "s3"}

    def test_ensure_is_safe_to_call_twice(self, blobs: BlobStore) -> None:
        blobs.ensure()
        assert blobs.ensure() is False


class TestMemoryBlobStore:
    """Behaviour the in-memory store adds on top of the contract."""

    def test_ensure_creates_nothing(self, blobs: MemoryBlobStore) -> None:
        assert blobs.ensure() is False

    def test_describe_counts_the_objects_and_the_bytes(self, blobs: MemoryBlobStore) -> None:
        blobs.put_bytes("a", b"12345")
        blobs.put_bytes("b", b"123")
        assert blobs.describe() == {"backend": "memory", "objects": 2, "bytes": 8}

    def test_the_content_type_is_recorded(self, blobs: MemoryBlobStore) -> None:
        blobs.put_text("page.html", "<p>hi</p>", "text/html")
        assert blobs.content_type("page.html") == "text/html"

    def test_text_defaults_to_a_utf8_content_type(self, blobs: MemoryBlobStore) -> None:
        blobs.put_text("notes.txt", "x")
        assert blobs.content_type("notes.txt") == "text/plain; charset=utf-8"

    def test_bytes_default_to_an_octet_stream(self, blobs: MemoryBlobStore) -> None:
        blobs.put_bytes("blob.bin", b"x")
        assert blobs.content_type("blob.bin") == "application/octet-stream"

    def test_an_appended_object_gets_the_jsonl_content_type(self, blobs: MemoryBlobStore) -> None:
        blobs.append_lines("t.jsonl", ["{}"])
        assert blobs.content_type("t.jsonl") == "application/jsonl"

    def test_an_absent_object_has_no_content_type(self, blobs: MemoryBlobStore) -> None:
        assert blobs.content_type("nothing") is None

    def test_a_delete_forgets_the_content_type(self, blobs: MemoryBlobStore) -> None:
        blobs.put_text("notes.txt", "x")
        blobs.delete("notes.txt")
        assert blobs.content_type("notes.txt") is None

    def test_a_mutated_write_does_not_change_the_store(self, blobs: MemoryBlobStore) -> None:
        payload = bytearray(b"first")
        blobs.put_bytes("blob.bin", bytes(payload))
        payload[0] = ord("X")
        assert blobs.get_bytes("blob.bin") == b"first"

    def test_clear_empties_the_store(self, blobs: MemoryBlobStore) -> None:
        blobs.put_text("notes.txt", "x")
        blobs.clear()
        assert blobs.describe()["objects"] == 0


class TestJsonLinesWriter:
    """The writer buffers, because object storage supports no true append."""

    def test_a_write_below_the_threshold_stays_buffered(self, blobs: MemoryBlobStore) -> None:
        writer = JsonLinesWriter(blobs, "t.jsonl", max_lines=5)
        writer.write({"n": 1})
        assert writer.pending == 1
        assert blobs.exists("t.jsonl") is False

    def test_the_line_count_triggers_a_flush(self, blobs: MemoryBlobStore) -> None:
        writer = JsonLinesWriter(blobs, "t.jsonl", max_lines=2)
        writer.write({"n": 1})
        writer.write({"n": 2})
        assert writer.pending == 0
        assert writer.written == 2

    def test_the_byte_count_triggers_a_flush(self, blobs: MemoryBlobStore) -> None:
        writer = JsonLinesWriter(blobs, "t.jsonl", max_lines=1000, max_bytes=10)
        writer.write({"text": "a long enough payload"})
        assert writer.written == 1

    def test_an_explicit_flush_writes_the_buffer(self, blobs: MemoryBlobStore) -> None:
        writer = JsonLinesWriter(blobs, "t.jsonl", max_lines=100)
        writer.write({"n": 1})
        assert writer.flush() == 1
        assert blobs.get_text("t.jsonl") == '{"n":1}\n'

    def test_a_flush_of_an_empty_buffer_writes_nothing(self, blobs: MemoryBlobStore) -> None:
        writer = JsonLinesWriter(blobs, "t.jsonl")
        assert writer.flush() == 0
        assert blobs.exists("t.jsonl") is False

    def test_the_context_manager_flushes_on_exit(self, blobs: MemoryBlobStore) -> None:
        with JsonLinesWriter(blobs, "t.jsonl", max_lines=100) as writer:
            writer.write({"n": 1})
            assert blobs.exists("t.jsonl") is False
        assert blobs.get_text("t.jsonl") == '{"n":1}\n'

    def test_an_exception_still_flushes_the_partial_transcript(
        self, blobs: MemoryBlobStore
    ) -> None:
        writer = JsonLinesWriter(blobs, "t.jsonl", max_lines=100)
        with pytest.raises(RuntimeError, match="the council died"), writer:
            writer.write({"n": 1})
            raise RuntimeError("the council died")
        assert blobs.get_text("t.jsonl") == '{"n":1}\n'

    def test_every_event_lands_in_order(self, blobs: MemoryBlobStore) -> None:
        with JsonLinesWriter(blobs, "t.jsonl", max_lines=2) as writer:
            writer.extend({"n": index} for index in range(5))
        lines = [json.loads(line) for line in blobs.get_text("t.jsonl").splitlines()]
        assert [item["n"] for item in lines] == [0, 1, 2, 3, 4]

    def test_a_rendered_line_writes_through_unchanged(self, blobs: MemoryBlobStore) -> None:
        with JsonLinesWriter(blobs, "t.jsonl", max_lines=1) as writer:
            writer.write_line('{"type":"verdict"}')
        assert blobs.get_text("t.jsonl") == '{"type":"verdict"}\n'

    def test_a_path_in_a_payload_renders_as_a_string(self, blobs: MemoryBlobStore) -> None:
        with JsonLinesWriter(blobs, "t.jsonl", max_lines=1) as writer:
            writer.write({"source": Path("src/a.py")})
        assert json.loads(blobs.get_text("t.jsonl")) == {"source": "src/a.py"}

    def test_the_written_count_sums_every_flush(self, blobs: MemoryBlobStore) -> None:
        with JsonLinesWriter(blobs, "t.jsonl", max_lines=2) as writer:
            writer.extend({"n": index} for index in range(7))
        assert writer.written == 7


class TestTheFactories:
    """One setting picks the implementation, so a test can switch backends."""

    @pytest.fixture
    def settings(self, no_config_file: Path) -> Settings:
        """Return settings holding the shipped defaults.

        :param no_config_file: Keeps a stray TOML file out of the resolution.
        :returns: The settings.
        """
        return load_settings()

    def test_the_memory_backend_returns_the_memory_record_store(self, settings: Settings) -> None:
        chosen = _with_backend(settings, "memory")
        assert isinstance(record_store(chosen), MemoryRecordStore)

    def test_the_memory_backend_returns_the_memory_blob_store(self, settings: Settings) -> None:
        chosen = _with_backend(settings, "memory")
        assert isinstance(blob_store(chosen), MemoryBlobStore)

    def test_the_backend_name_is_case_insensitive(self, settings: Settings) -> None:
        chosen = _with_backend(settings, "MEMORY")
        assert isinstance(record_store(chosen), MemoryRecordStore)

    def test_an_unknown_record_backend_raises(self, settings: Settings) -> None:
        chosen = _with_backend(settings, "postgres")
        with pytest.raises(ValueError, match="unknown storage backend"):
            record_store(chosen)

    def test_an_unknown_blob_backend_raises(self, settings: Settings) -> None:
        chosen = _with_backend(settings, "postgres")
        with pytest.raises(ValueError, match="unknown storage backend"):
            blob_store(chosen)

    def test_the_dynamo_backend_returns_a_dynamo_record_store(self, settings: Settings) -> None:
        from sodbreak.storage.dynamo import DynamoRecordStore

        chosen = _with_backend(settings, "dynamo")
        built = record_store(chosen)
        assert isinstance(built, DynamoRecordStore)
        assert built.table_name == chosen.storage.table_name

    def test_the_dynamo_backend_returns_an_s3_blob_store(self, settings: Settings) -> None:
        from sodbreak.storage.blobs import S3BlobStore

        chosen = _with_backend(settings, "dynamo")
        built = blob_store(chosen)
        assert isinstance(built, S3BlobStore)
        assert built.bucket == chosen.storage.bucket

    def test_building_a_dynamo_store_makes_no_client(self, settings: Settings) -> None:
        chosen = _with_backend(settings, "dynamo")
        built = record_store(chosen)
        assert "client" not in built.__dict__


def _with_backend(settings: Settings, backend: str) -> Settings:
    """Return the settings with one storage backend replaced.

    :param settings: The settings to copy.
    :param backend: The backend name.
    :returns: A new settings instance.
    """
    storage = settings.storage.model_copy(update={"backend": backend})
    return settings.model_copy(update={"storage": storage})
