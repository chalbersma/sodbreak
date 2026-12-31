"""The storage contracts: one record store and one blob store.

Both are :class:`typing.Protocol` classes rather than base classes. Nothing inherits from
them. A class satisfies a Protocol by having the right methods, so the DynamoDB
implementation, the S3 implementation, and the two in-memory ones stay independent of each
other and of this module.

:class:`Record` is the envelope every structured item travels in. It carries the two keys,
the kind, an optional status for the secondary index, and the payload as a plain mapping.

One decision inside :class:`Record` is worth stating, because it shapes the DynamoDB
implementation. The payload serializes to one JSON string attribute rather than to a nested
DynamoDB map. DynamoDB has no float type, so a nested map forces every float through
``Decimal`` and back, and one missed conversion raises at write time deep inside a cycle. A
JSON string makes the round trip exact and the implementation short. The cost is that no
query can filter on a field inside the payload. Nothing needs that: every read goes by key
or by status.

:var MAX_ITEM_BYTES: The DynamoDB item size limit, which a record must stay under.
"""

from __future__ import annotations

import datetime as dt
import enum
import json
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field, field_validator

__all__ = [
    "MAX_ITEM_BYTES",
    "BlobNotFoundError",
    "BlobStore",
    "ConditionFailedError",
    "Record",
    "RecordKind",
    "RecordStore",
    "StorageError",
]

#: The DynamoDB limit on one item, in bytes. A record over this belongs in the blob store.
MAX_ITEM_BYTES = 400_000


class StorageError(Exception):
    """A storage operation failed."""


class ConditionFailedError(StorageError):
    """A conditional write lost a race.

    The caller should read the record again and decide. A lease claim that raises this
    means another worker claimed the item first, which is the system working.
    """


class BlobNotFoundError(StorageError):
    """The blob store holds no object under that key."""


class RecordKind(enum.StrEnum):
    """What one record holds.

    The kind duplicates information the sort key already carries. That is deliberate. A
    reader can filter a query result by kind without parsing a key, and a key format change
    then breaks one module rather than every caller.
    """

    PROJECT = "project"
    TARGET_STATE = "target_state"
    CYCLE = "cycle"
    CONVERSATION = "conversation"
    CONTINUATION = "continuation"
    STAGE = "stage"
    VERDICT = "verdict"
    PLAN = "plan"
    COUNCIL = "council"
    BALLOT = "ballot"
    WORK = "work"
    QUESTION = "question"
    WORKER = "worker"
    SUMMARY = "summary"
    TICKET = "ticket"
    SCORE_REQUEST = "score_request"
    PROJECT_CONFIG = "project_config"
    SECRET = "secret"
    TARGET_OVERRIDE = "target_override"
    USER = "user"
    SESSION = "session"
    API_TOKEN = "api_token"
    REJECTION = "rejection"
    SPEND = "spend"


class Record(BaseModel):
    """One stored item.

    :ivar status: The partition key of the status index. ``None`` keeps the record out of
        the index, which is why the index stays small.
    :ivar version: A counter for compare-and-set writes. See
        :meth:`RecordStore.put_if_unchanged`.
    """

    pk: str = Field(min_length=1)
    sk: str = Field(min_length=1)
    kind: RecordKind
    data: dict[str, Any] = Field(default_factory=dict)
    status: str | None = None
    updated_at: dt.datetime = Field(default_factory=lambda: dt.datetime.now(tz=dt.UTC))
    version: int = Field(default=0, ge=0)

    @field_validator("updated_at")
    @classmethod
    def _time_carries_a_zone(cls, value: dt.datetime) -> dt.datetime:
        """Attach UTC to a naive timestamp.

        The status index sorts on this value as a string, so a mix of naive and aware
        timestamps would sort wrongly. Normalizing here means no caller has to remember.

        :param value: The supplied timestamp.
        :returns: The same moment, with a zone attached.
        """
        if value.tzinfo is None:
            return value.replace(tzinfo=dt.UTC)
        return value

    def bumped(self, **changes: Any) -> Record:
        """Return a copy with the version raised and the timestamp refreshed.

        Use this before :meth:`RecordStore.put_if_unchanged`, which needs the new record to
        carry a version one higher than the stored one.

        :param changes: Fields to replace, such as ``data`` or ``status``.
        :returns: A new record.
        """
        return self.model_copy(
            update={
                "version": self.version + 1,
                "updated_at": dt.datetime.now(tz=dt.UTC),
                **changes,
            }
        )

    def payload_json(self) -> str:
        """Render the payload as the JSON string the stores write.

        :returns: Compact JSON.
        """
        return json.dumps(self.data, default=str, separators=(",", ":"))

    def fits(self) -> bool:
        """Report whether the record stays under the DynamoDB item limit.

        A record over the limit means something belongs in the blob store. Checking is
        cheaper than reading the resulting error.

        :returns: True when the record is small enough to write.
        """
        return len(self.payload_json().encode()) < MAX_ITEM_BYTES


@runtime_checkable
class RecordStore(Protocol):
    """Structured storage for small items.

    Every read goes by key or by status. There is no scan in this contract, because a scan
    over a growing table is a slow outage waiting to happen.
    """

    def ensure(self) -> bool:
        """Create the backing table if it is absent.

        ``sodbreak storage init`` calls this. It is safe to call twice.

        :returns: True when this call created the table, False when it already existed.
        """
        ...

    def describe(self) -> dict[str, Any]:
        """Return what the backing table looks like.

        ``sodbreak storage describe`` prints this, and the health endpoint calls it.

        :returns: A JSON ready mapping. The shape depends on the backend.
        """
        ...

    def put(self, record: Record) -> None:
        """Write one record, replacing any record under the same key.

        :param record: The record to write.
        """
        ...

    def put_if_unchanged(self, record: Record, expected_version: int | None) -> bool:
        """Write one record only if nobody else changed it first.

        This is the compare-and-set a lease claim needs. Pass ``None`` to require that no
        record exists yet, which is how a worker claims an unclaimed item.

        Set ``record.version`` one higher than ``expected_version`` before calling, which
        :meth:`Record.bumped` does.

        :param record: The record to write.
        :param expected_version: The version the stored record must carry, or ``None`` to
            require that no record exists.
        :returns: True on success. False when the condition failed, meaning another writer
            got there first.
        """
        ...

    def get(self, pk: str, sk: str) -> Record | None:
        """Read one record.

        :param pk: The partition key.
        :param sk: The sort key.
        :returns: The record, or None when it is absent.
        """
        ...

    def query(
        self, pk: str, sk_prefix: str | None = None, limit: int | None = None
    ) -> list[Record]:
        """Read every record in one partition, in sort key order.

        :param pk: The partition key.
        :param sk_prefix: Return only the records whose sort key starts with this.
        :param limit: Stop after this many records.
        :returns: The records, in sort key order.
        """
        ...

    def query_status(self, status: str, limit: int | None = None) -> list[Record]:
        """Read every record carrying one status, newest first.

        This reads the status index. A record with no status never appears.

        :param status: The status value, such as ``queued``.
        :param limit: Stop after this many records.
        :returns: The records, newest first.
        """
        ...

    def delete(self, pk: str, sk: str) -> bool:
        """Remove one record.

        :param pk: The partition key.
        :param sk: The sort key.
        :returns: True when a record was there to remove.
        """
        ...


@runtime_checkable
class BlobStore(Protocol):
    """Object storage for large output.

    A transcript, an evidence pack, and a diff go here. The matching record holds the key,
    so the audit trail stays complete while the records stay queryable.
    """

    def ensure(self) -> bool:
        """Create the backing bucket if it is absent.

        :returns: True when this call created the bucket, False when it already existed.
        """
        ...

    def describe(self) -> dict[str, Any]:
        """Return what the backing bucket looks like.

        :returns: A JSON ready mapping.
        """
        ...

    def put_bytes(
        self, key: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> None:
        """Write one object.

        :param key: The object key.
        :param data: The bytes to write.
        :param content_type: The MIME type to record.
        """
        ...

    def get_bytes(self, key: str) -> bytes:
        """Read one object.

        :param key: The object key.
        :raises BlobNotFoundError: No object sits under that key.
        :returns: The bytes.
        """
        ...

    def put_text(
        self, key: str, text: str, content_type: str = "text/plain; charset=utf-8"
    ) -> None:
        """Write one object from text.

        :param key: The object key.
        :param text: The text to write, encoded as UTF-8.
        :param content_type: The MIME type to record.
        """
        ...

    def get_text(self, key: str) -> str:
        """Read one object as text.

        :param key: The object key.
        :raises BlobNotFoundError: No object sits under that key.
        :returns: The decoded text.
        """
        ...

    def append_lines(self, key: str, lines: list[str]) -> None:
        """Add lines to the end of one object, creating it when absent.

        Object storage supports no true append, so an implementation reads the object and
        writes it back. A caller that writes one event at a time should buffer through
        :class:`~sodbreak.storage.blobs.JsonLinesWriter` instead of calling this per event.

        :param key: The object key.
        :param lines: The lines to add. The implementation adds the newlines.
        """
        ...

    def exists(self, key: str) -> bool:
        """Report whether an object sits under one key.

        :param key: The object key.
        :returns: True when the object exists.
        """
        ...

    def list_keys(self, prefix: str = "", limit: int | None = None) -> list[str]:
        """List the object keys under one prefix.

        :param prefix: The key prefix. An empty string lists everything.
        :param limit: Stop after this many keys.
        :returns: The keys, sorted.
        """
        ...

    def delete(self, key: str) -> bool:
        """Remove one object.

        :param key: The object key.
        :returns: True when an object was there to remove.
        """
        ...
