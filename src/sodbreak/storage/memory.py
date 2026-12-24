"""In-memory stores, for tests and for a seeded demonstration.

These are the stores the fast test layer uses. They need no container, no cluster, and no
credential, so most of the suite never touches boto3 at all. The DynamoDB tests under
`moto` then cover only the boto3 paths.

Both classes copy on write and copy on read. A caller that mutates a record it read must
not change what the store holds, because a real store would not behave that way and a test
that relies on it would pass against memory and fail against DynamoDB.
"""

from __future__ import annotations

import threading
from typing import Any

from sodbreak.storage.base import BlobNotFoundError, Record

__all__ = ["MemoryBlobStore", "MemoryRecordStore"]


class MemoryRecordStore:
    """A record store held in a dictionary.

    It satisfies :class:`~sodbreak.storage.base.RecordStore`. A lock guards the mapping, so
    a threaded test of the lease logic behaves the way DynamoDB would.
    """

    def __init__(self) -> None:
        """Build an empty store."""
        self._items: dict[tuple[str, str], Record] = {}
        self._lock = threading.Lock()

    def ensure(self) -> bool:
        """Do nothing, because a dictionary needs no creating.

        :returns: False, because no table was created.
        """
        return False

    def describe(self) -> dict[str, Any]:
        """Return a summary of what the store holds.

        :returns: The backend name and the item count.
        """
        with self._lock:
            return {
                "backend": "memory",
                "items": len(self._items),
                "partitions": len({pk for pk, _ in self._items}),
            }

    def put(self, record: Record) -> None:
        """Write one record, replacing any record under the same key.

        :param record: The record to write.
        """
        with self._lock:
            self._items[(record.pk, record.sk)] = record.model_copy(deep=True)

    def put_if_unchanged(self, record: Record, expected_version: int | None) -> bool:
        """Write one record only if the stored version matches.

        :param record: The record to write.
        :param expected_version: The version the stored record must carry, or None to
            require that no record exists.
        :returns: True on success, False when the condition failed.
        """
        with self._lock:
            current = self._items.get((record.pk, record.sk))
            if expected_version is None:
                if current is not None:
                    return False
            elif current is None or current.version != expected_version:
                return False
            self._items[(record.pk, record.sk)] = record.model_copy(deep=True)
            return True

    def get(self, pk: str, sk: str) -> Record | None:
        """Read one record.

        :param pk: The partition key.
        :param sk: The sort key.
        :returns: A copy of the record, or None when it is absent.
        """
        with self._lock:
            found = self._items.get((pk, sk))
            return found.model_copy(deep=True) if found else None

    def query(
        self, pk: str, sk_prefix: str | None = None, limit: int | None = None
    ) -> list[Record]:
        """Read every record in one partition, in sort key order.

        :param pk: The partition key.
        :param sk_prefix: Return only the records whose sort key starts with this.
        :param limit: Stop after this many records.
        :returns: Copies of the records, in sort key order.
        """
        with self._lock:
            found = [
                record.model_copy(deep=True)
                for (key, sk), record in self._items.items()
                if key == pk and (sk_prefix is None or sk.startswith(sk_prefix))
            ]
        found.sort(key=lambda record: record.sk)
        return found[:limit] if limit else found

    def query_status(self, status: str, limit: int | None = None) -> list[Record]:
        """Read every record carrying one status, newest first.

        :param status: The status value.
        :param limit: Stop after this many records.
        :returns: Copies of the records, newest first.
        """
        with self._lock:
            found = [
                record.model_copy(deep=True)
                for record in self._items.values()
                if record.status == status
            ]
        found.sort(key=lambda record: record.updated_at, reverse=True)
        return found[:limit] if limit else found

    def delete(self, pk: str, sk: str) -> bool:
        """Remove one record.

        :param pk: The partition key.
        :param sk: The sort key.
        :returns: True when a record was there to remove.
        """
        with self._lock:
            return self._items.pop((pk, sk), None) is not None

    def clear(self) -> None:
        """Empty the store.

        This is not part of the Protocol. A test fixture uses it between cases.
        """
        with self._lock:
            self._items.clear()


class MemoryBlobStore:
    """A blob store held in a dictionary.

    It satisfies :class:`~sodbreak.storage.base.BlobStore`. :meth:`append_lines` appends
    directly here, where the S3 implementation has to read and rewrite the object.
    """

    def __init__(self) -> None:
        """Build an empty store."""
        self._objects: dict[str, bytes] = {}
        self._types: dict[str, str] = {}
        self._lock = threading.Lock()

    def ensure(self) -> bool:
        """Do nothing, because a dictionary needs no creating.

        :returns: False, because no bucket was created.
        """
        return False

    def describe(self) -> dict[str, Any]:
        """Return a summary of what the store holds.

        :returns: The backend name, the object count, and the total size.
        """
        with self._lock:
            return {
                "backend": "memory",
                "objects": len(self._objects),
                "bytes": sum(len(value) for value in self._objects.values()),
            }

    def put_bytes(
        self, key: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> None:
        """Write one object.

        :param key: The object key.
        :param data: The bytes to write.
        :param content_type: The MIME type to record.
        """
        with self._lock:
            self._objects[key] = bytes(data)
            self._types[key] = content_type

    def get_bytes(self, key: str) -> bytes:
        """Read one object.

        :param key: The object key.
        :raises BlobNotFoundError: No object sits under that key.
        :returns: The bytes.
        """
        with self._lock:
            try:
                return self._objects[key]
            except KeyError as exc:
                raise BlobNotFoundError(f"no object at {key!r}") from exc

    def put_text(
        self, key: str, text: str, content_type: str = "text/plain; charset=utf-8"
    ) -> None:
        """Write one object from text.

        :param key: The object key.
        :param text: The text to write.
        :param content_type: The MIME type to record.
        """
        self.put_bytes(key, text.encode(), content_type)

    def get_text(self, key: str) -> str:
        """Read one object as text.

        :param key: The object key.
        :raises BlobNotFoundError: No object sits under that key.
        :returns: The decoded text.
        """
        return self.get_bytes(key).decode()

    def append_lines(self, key: str, lines: list[str]) -> None:
        """Add lines to the end of one object, creating it when absent.

        :param key: The object key.
        :param lines: The lines to add. This method adds the newlines.
        """
        if not lines:
            return
        addition = "".join(f"{line}\n" for line in lines).encode()
        with self._lock:
            self._objects[key] = self._objects.get(key, b"") + addition
            self._types.setdefault(key, "application/jsonl")

    def exists(self, key: str) -> bool:
        """Report whether an object sits under one key.

        :param key: The object key.
        :returns: True when the object exists.
        """
        with self._lock:
            return key in self._objects

    def list_keys(self, prefix: str = "", limit: int | None = None) -> list[str]:
        """List the object keys under one prefix.

        :param prefix: The key prefix.
        :param limit: Stop after this many keys.
        :returns: The keys, sorted.
        """
        with self._lock:
            keys = sorted(key for key in self._objects if key.startswith(prefix))
        return keys[:limit] if limit else keys

    def delete(self, key: str) -> bool:
        """Remove one object.

        :param key: The object key.
        :returns: True when an object was there to remove.
        """
        with self._lock:
            self._types.pop(key, None)
            return self._objects.pop(key, None) is not None

    def content_type(self, key: str) -> str | None:
        """Return the recorded MIME type of one object.

        This is not part of the Protocol. A test uses it to confirm the right type reached
        the store.

        :param key: The object key.
        :returns: The MIME type, or None when the object is absent.
        """
        with self._lock:
            return self._types.get(key)

    def clear(self) -> None:
        """Empty the store.

        This is not part of the Protocol. A test fixture uses it between cases.
        """
        with self._lock:
            self._objects.clear()
            self._types.clear()
