"""The object store, for transcripts, evidence packs, and diffs.

S3 runs in the cloud. SeaweedFS runs locally. One boto3 client serves both, because boto3 reads
``AWS_ENDPOINT_URL_S3`` from the environment. So this module passes no endpoint URL.

The client is lazy, for the same reason it is lazy in :mod:`sodbreak.storage.dynamo`. moto
patches the botocore event handlers, and a client built at import time would bypass the mock.

:class:`JsonLinesWriter` exists because object storage supports no true append. A council
writes one transcript event at a time, and a read and rewrite per event would cost one
request pair per event and grow quadratically. The writer buffers instead, and it flushes on
a line count, on a byte count, and on exit. A caller that writes a stream of events should
always use it rather than call :meth:`S3BlobStore.append_lines` per event.
"""

from __future__ import annotations

import functools
import json
from types import TracebackType
from typing import TYPE_CHECKING, Any, Self

import boto3
from botocore.exceptions import ClientError

from sodbreak.logging import get_logger
from sodbreak.storage.base import BlobNotFoundError, BlobStore, StorageError

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Iterable

__all__ = ["JsonLinesWriter", "S3BlobStore"]

_log = get_logger(__name__)

#: The region that takes no location constraint. Every other region needs one.
HOME_REGION = "us-east-1"

#: The error codes S3 returns for an absent object or bucket.
MISSING_CODES = frozenset({"404", "NoSuchKey", "NoSuchBucket", "NotFound"})

#: The error codes S3 returns when the caller already owns the bucket.
OWNED_CODES = frozenset({"BucketAlreadyExists", "BucketAlreadyOwnedByYou"})

#: The MIME type of a JSON Lines object.
JSONL_TYPE = "application/jsonl"


class S3BlobStore:
    """An object store backed by one S3 bucket.

    It satisfies :class:`~sodbreak.storage.base.BlobStore`.

    :param bucket: The bucket name.
    :param region: The AWS region.
    """

    def __init__(self, bucket: str, region: str = HOME_REGION) -> None:
        """Record the names. This builds no client."""
        self.bucket = bucket
        self.region = region

    @functools.cached_property
    def client(self) -> Any:
        """Return the boto3 S3 client, building it on first use.

        :returns: The client.
        """
        return boto3.client("s3", region_name=self.region)

    def ensure(self) -> bool:
        """Create the bucket if it is absent.

        ``us-east-1`` rejects a location constraint, and every other region requires one.
        So the request shape depends on the region. It is safe to call this twice.

        :raises StorageError: S3 refused the call.
        :returns: True when this call created the bucket, False when it already existed.
        """
        if self._bucket_exists():
            return False
        request: dict[str, Any] = {"Bucket": self.bucket}
        if self.region != HOME_REGION:
            request["CreateBucketConfiguration"] = {"LocationConstraint": self.region}
        try:
            self.client.create_bucket(**request)
        except ClientError as exc:
            if _code(exc) in OWNED_CODES:
                return False
            raise StorageError(f"cannot create bucket {self.bucket!r}: {exc}") from exc
        _log.info("created the blob bucket", extra={"bucket": self.bucket})
        return True

    def describe(self) -> dict[str, Any]:
        """Return what the bucket looks like.

        The object count comes from a prefix listing capped at one page, so this stays one
        request on a bucket holding a million transcripts.

        :raises StorageError: The bucket does not exist.
        :returns: The name, the region, and a sample object count.
        """
        if not self._bucket_exists():
            raise StorageError(f"bucket {self.bucket!r} does not exist. Run sodbreak storage init")
        try:
            answer = self.client.list_objects_v2(Bucket=self.bucket, MaxKeys=1000)
        except ClientError as exc:
            raise StorageError(f"cannot list bucket {self.bucket!r}: {exc}") from exc
        return {
            "backend": "s3",
            "bucket": self.bucket,
            "region": self.region,
            "objects": answer.get("KeyCount", 0),
            "truncated": bool(answer.get("IsTruncated", False)),
        }

    def put_bytes(
        self, key: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> None:
        """Write one object.

        :param key: The object key.
        :param data: The bytes to write.
        :param content_type: The MIME type to record.
        :raises StorageError: S3 refused the write.
        """
        try:
            self.client.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type)
        except ClientError as exc:
            raise StorageError(f"cannot write {key!r}: {exc}") from exc

    def get_bytes(self, key: str) -> bytes:
        """Read one object.

        :param key: The object key.
        :raises BlobNotFoundError: No object sits under that key.
        :raises StorageError: S3 refused the read.
        :returns: The bytes.
        """
        try:
            answer = self.client.get_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if _code(exc) in MISSING_CODES:
                raise BlobNotFoundError(f"no object at {key!r}") from exc
            raise StorageError(f"cannot read {key!r}: {exc}") from exc
        body = answer["Body"]
        try:
            return bytes(body.read())
        finally:
            body.close()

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

        S3 supports no append, so this reads the object and writes it back. The cost grows
        with the object size. Use :class:`JsonLinesWriter` for a stream of events.

        :param key: The object key.
        :param lines: The lines to add. This method adds the newlines.
        """
        if not lines:
            return
        addition = "".join(f"{line}\n" for line in lines).encode()
        try:
            held = self.get_bytes(key)
        except BlobNotFoundError:
            held = b""
        self.put_bytes(key, held + addition, JSONL_TYPE)

    def exists(self, key: str) -> bool:
        """Report whether an object sits under one key.

        :param key: The object key.
        :raises StorageError: S3 refused the call.
        :returns: True when the object exists.
        """
        try:
            self.client.head_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if _code(exc) in MISSING_CODES:
                return False
            raise StorageError(f"cannot reach {key!r}: {exc}") from exc
        return True

    def list_keys(self, prefix: str = "", limit: int | None = None) -> list[str]:
        """List the object keys under one prefix.

        The listing walks every page, because a transcript prefix outgrows one page.

        :param prefix: The key prefix. An empty string lists everything.
        :param limit: Stop after this many keys.
        :raises StorageError: S3 refused the call.
        :returns: The keys, sorted.
        """
        found: list[str] = []
        token: str | None = None
        while True:
            request: dict[str, Any] = {"Bucket": self.bucket, "Prefix": prefix}
            if token:
                request["ContinuationToken"] = token
            try:
                answer = self.client.list_objects_v2(**request)
            except ClientError as exc:
                raise StorageError(f"cannot list {prefix!r}: {exc}") from exc
            found.extend(item["Key"] for item in answer.get("Contents", []))
            if limit is not None and len(found) >= limit:
                break
            token = answer.get("NextContinuationToken")
            if not token:
                break
        found.sort()
        return found[:limit] if limit else found

    def delete(self, key: str) -> bool:
        """Remove one object.

        S3 reports success for a delete of an absent object, so this checks first. The
        extra request keeps the return value honest.

        :param key: The object key.
        :raises StorageError: S3 refused the call.
        :returns: True when an object was there to remove.
        """
        if not self.exists(key):
            return False
        try:
            self.client.delete_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            raise StorageError(f"cannot delete {key!r}: {exc}") from exc
        return True

    def _bucket_exists(self) -> bool:
        """Report whether the bucket is there.

        :raises StorageError: S3 refused the call for a reason other than absence.
        :returns: True when the bucket exists.
        """
        try:
            self.client.head_bucket(Bucket=self.bucket)
        except ClientError as exc:
            if _code(exc) in MISSING_CODES:
                return False
            raise StorageError(f"cannot reach bucket {self.bucket!r}: {exc}") from exc
        return True


class JsonLinesWriter:
    """A buffered JSON Lines writer over one blob key.

    A council produces tens of events. One read and rewrite per event would cost two
    requests per event and rewrite a growing object every time. This buffers the lines and
    flushes them in batches.

    Use it as a context manager, so the exit flushes whatever is left. An exception still
    flushes, because a partial transcript explains a crash and a lost one does not.

    :param store: The blob store to write through.
    :param key: The object key.
    :param max_lines: Flush once the buffer holds this many lines.
    :param max_bytes: Flush once the buffer holds this many bytes.
    """

    def __init__(
        self,
        store: BlobStore,
        key: str,
        max_lines: int = 25,
        max_bytes: int = 256_000,
    ) -> None:
        """Build an empty writer."""
        self.store = store
        self.key = key
        self.max_lines = max_lines
        self.max_bytes = max_bytes
        self._buffer: list[str] = []
        self._held = 0
        self._written = 0

    @property
    def pending(self) -> int:
        """Return how many lines wait in the buffer.

        :returns: The buffered line count.
        """
        return len(self._buffer)

    @property
    def written(self) -> int:
        """Return how many lines reached the store.

        :returns: The flushed line count.
        """
        return self._written

    def write(self, payload: dict[str, Any]) -> None:
        """Add one event, flushing when the buffer is full.

        :param payload: The event. It must hold JSON ready values only.
        """
        self.write_line(json.dumps(payload, default=str, separators=(",", ":")))

    def write_line(self, line: str) -> None:
        """Add one already rendered line, flushing when the buffer is full.

        A caller holding a pydantic model should render it with that model's own method,
        such as :meth:`sodbreak.models.council.TranscriptEvent.to_jsonl`, and pass the
        result here.

        :param line: The line. It must carry no newline of its own.
        """
        self._buffer.append(line)
        self._held += len(line.encode()) + 1
        if len(self._buffer) >= self.max_lines or self._held >= self.max_bytes:
            self.flush()

    def extend(self, payloads: Iterable[dict[str, Any]]) -> None:
        """Add several events.

        :param payloads: The events.
        """
        for payload in payloads:
            self.write(payload)

    def flush(self) -> int:
        """Send the buffered lines to the store.

        :returns: How many lines this call wrote. Zero means the buffer was empty.
        """
        if not self._buffer:
            return 0
        sending = self._buffer
        self._buffer = []
        self._held = 0
        self.store.append_lines(self.key, sending)
        self._written += len(sending)
        return len(sending)

    def __enter__(self) -> Self:
        """Enter the context.

        :returns: The writer.
        """
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        """Flush on the way out, whether or not the body raised.

        :param kind: The exception type, when the body raised.
        :param value: The exception, when the body raised.
        :param trace: The traceback, when the body raised.
        """
        self.flush()


def _code(error: ClientError) -> str:
    """Return the error code of one boto3 error.

    :param error: The raised error.
    :returns: The code, or an empty string when the response carries none.
    """
    return str(error.response.get("Error", {}).get("Code", ""))
