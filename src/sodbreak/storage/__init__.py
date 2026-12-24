"""Record and blob storage.

Two stores, with one job each.

:class:`~sodbreak.storage.base.RecordStore`
    Small structured items. One DynamoDB table holds them all. A record is the thing a
    query finds and a dashboard lists.
:class:`~sodbreak.storage.base.BlobStore`
    Large output. Object storage holds it. A transcript, a diff, and an evidence pack all
    go here, and the record holds the key.

That split is what makes a complete audit trail cheap. Every prompt, every ballot, and
every discussion turn reaches the blob store, while the record stays small enough to query.

:func:`record_store` and :func:`blob_store` read the configured backend and return the
right implementation. Call those rather than a class, so a test can switch to the in-memory
store with one setting.

No code here passes ``endpoint_url`` to boto3. AWS reads ``AWS_ENDPOINT_URL_DYNAMODB`` and
``AWS_ENDPOINT_URL_S3`` from the environment, and the Helm chart sets them on the local path
only. So the application is identical locally and in the cloud.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sodbreak.storage.base import (
    BlobNotFoundError,
    BlobStore,
    ConditionFailedError,
    Record,
    RecordKind,
    RecordStore,
    StorageError,
)

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.config import Settings

__all__ = [
    "BlobNotFoundError",
    "BlobStore",
    "ConditionFailedError",
    "Record",
    "RecordKind",
    "RecordStore",
    "StorageError",
    "blob_store",
    "record_store",
]


def record_store(settings: Settings) -> RecordStore:
    """Build the configured record store.

    The import of :mod:`sodbreak.storage.dynamo` is lazy, so a test that uses the memory
    backend never imports boto3.

    :param settings: The resolved settings. ``storage.backend`` picks the implementation.
    :raises ValueError: The configured backend has no implementation.
    :returns: The store.
    """
    backend = settings.storage.backend.lower()
    if backend == "memory":
        from sodbreak.storage.memory import MemoryRecordStore

        return MemoryRecordStore()
    if backend == "dynamo":
        from sodbreak.storage.dynamo import DynamoRecordStore

        return DynamoRecordStore(
            table_name=settings.storage.table_name,
            region=settings.storage.region,
            status_index=settings.storage.status_index,
        )
    raise ValueError(f"unknown storage backend {settings.storage.backend!r}. Use dynamo or memory")


def blob_store(settings: Settings) -> BlobStore:
    """Build the configured blob store.

    :param settings: The resolved settings. ``storage.backend`` picks the implementation.
    :raises ValueError: The configured backend has no implementation.
    :returns: The store.
    """
    backend = settings.storage.backend.lower()
    if backend == "memory":
        from sodbreak.storage.memory import MemoryBlobStore

        return MemoryBlobStore()
    if backend == "dynamo":
        from sodbreak.storage.blobs import S3BlobStore

        return S3BlobStore(bucket=settings.storage.bucket, region=settings.storage.region)
    raise ValueError(f"unknown storage backend {settings.storage.backend!r}. Use dynamo or memory")
