"""The DynamoDB record store.

One table holds every record. :mod:`sodbreak.storage.keys` owns the key design, and this
module owns only the boto3 calls.

Three rules shape this file.

**The client is lazy.** moto patches the botocore event handlers, and boto3 snapshots those
handlers when it builds a client. A client built at import time would therefore bypass the
mock, and the test suite would reach real AWS. So :attr:`DynamoRecordStore.client` is a
cached property, and nothing in this module touches boto3 at import time.

**No endpoint URL appears here.** boto3 reads ``AWS_ENDPOINT_URL_DYNAMODB`` from the
environment. The local path sets it, and the cloud path does not. So the code is identical
in both places.

**:meth:`DynamoRecordStore.ensure` requests no point-in-time recovery and no tags.**
DynamoDB Local supports neither, and a request for either fails there. The CloudFormation
template turns on point-in-time recovery for the real table, where it belongs.

Two attribute names need an alias in every expression. DynamoDB reserves both ``status`` and
``version``, so the compare-and-set condition uses ``#s`` and ``#v``. A plain name raises a
validation error rather than a clear one, which is why the aliases appear even where they
look unnecessary.
"""

from __future__ import annotations

import datetime as dt
import functools
import json
from typing import TYPE_CHECKING, Any

import boto3
from botocore.exceptions import ClientError

from sodbreak.logging import get_logger
from sodbreak.storage.base import Record, RecordKind, StorageError

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Iterator

__all__ = ["DynamoRecordStore"]

_log = get_logger(__name__)

#: The error code DynamoDB returns when a conditional write loses its race.
CONDITION_FAILED_CODE = "ConditionalCheckFailedException"

#: The error code DynamoDB returns for a table that does not exist.
NOT_FOUND_CODE = "ResourceNotFoundException"

#: The error code DynamoDB returns when a table already exists.
ALREADY_EXISTS_CODE = "ResourceInUseException"


def _encode(record: Record) -> dict[str, Any]:
    """Render one record as a DynamoDB item.

    The payload becomes one JSON string. See :mod:`sodbreak.storage.base` for why. A record
    with no status gets no ``status`` attribute at all, which is what keeps the status index
    sparse.

    :param record: The record to render.
    :returns: The item, in the low level attribute value form.
    """
    item: dict[str, Any] = {
        "pk": {"S": record.pk},
        "sk": {"S": record.sk},
        "kind": {"S": str(record.kind)},
        "data": {"S": record.payload_json()},
        "updated_at": {"S": record.updated_at.isoformat()},
        "version": {"N": str(record.version)},
    }
    if record.status is not None:
        item["status"] = {"S": record.status}
    return item


def _decode(item: dict[str, Any]) -> Record:
    """Build one record from a DynamoDB item.

    :param item: The item, in the low level attribute value form.
    :returns: The record.
    """
    status = item["status"]["S"] if "status" in item else None
    return Record(
        pk=item["pk"]["S"],
        sk=item["sk"]["S"],
        kind=RecordKind(item["kind"]["S"]),
        data=json.loads(item["data"]["S"]),
        status=status,
        updated_at=dt.datetime.fromisoformat(item["updated_at"]["S"]),
        version=int(item["version"]["N"]),
    )


class DynamoRecordStore:
    """A record store backed by one DynamoDB table.

    It satisfies :class:`~sodbreak.storage.base.RecordStore`.

    :param table_name: The table name.
    :param region: The AWS region.
    :param status_index: The name of the global secondary index on the status.
    """

    def __init__(
        self,
        table_name: str,
        region: str = "us-east-1",
        status_index: str = "gsi_status",
    ) -> None:
        """Record the names. This builds no client."""
        self.table_name = table_name
        self.region = region
        self.status_index = status_index

    @functools.cached_property
    def client(self) -> Any:
        """Return the boto3 DynamoDB client, building it on first use.

        The laziness is load bearing. See the module docstring.

        :returns: The client.
        """
        return boto3.client("dynamodb", region_name=self.region)

    def ensure(self) -> bool:
        """Create the table and its status index if the table is absent.

        The request carries no point-in-time recovery setting and no tags, because DynamoDB
        Local rejects both. It is safe to call this twice.

        :raises StorageError: DynamoDB refused the call for some other reason.
        :returns: True when this call created the table, False when it already existed.
        """
        if self._table_exists():
            return False
        try:
            self.client.create_table(
                TableName=self.table_name,
                BillingMode="PAY_PER_REQUEST",
                KeySchema=[
                    {"AttributeName": "pk", "KeyType": "HASH"},
                    {"AttributeName": "sk", "KeyType": "RANGE"},
                ],
                AttributeDefinitions=[
                    {"AttributeName": "pk", "AttributeType": "S"},
                    {"AttributeName": "sk", "AttributeType": "S"},
                    {"AttributeName": "status", "AttributeType": "S"},
                    {"AttributeName": "updated_at", "AttributeType": "S"},
                ],
                GlobalSecondaryIndexes=[
                    {
                        "IndexName": self.status_index,
                        "KeySchema": [
                            {"AttributeName": "status", "KeyType": "HASH"},
                            {"AttributeName": "updated_at", "KeyType": "RANGE"},
                        ],
                        "Projection": {"ProjectionType": "ALL"},
                    }
                ],
            )
        except ClientError as exc:
            if _code(exc) == ALREADY_EXISTS_CODE:
                return False
            raise StorageError(f"cannot create table {self.table_name!r}: {exc}") from exc
        self.client.get_waiter("table_exists").wait(TableName=self.table_name)
        _log.info("created the record table", extra={"table": self.table_name})
        return True

    def describe(self) -> dict[str, Any]:
        """Return what the table looks like.

        :raises StorageError: The table does not exist.
        :returns: The name, the status, the item count, and the index names.
        """
        try:
            described = self.client.describe_table(TableName=self.table_name)["Table"]
        except ClientError as exc:
            if _code(exc) == NOT_FOUND_CODE:
                raise StorageError(
                    f"table {self.table_name!r} does not exist. Run sodbreak storage init"
                ) from exc
            raise StorageError(f"cannot describe table {self.table_name!r}: {exc}") from exc
        indexes = described.get("GlobalSecondaryIndexes") or []
        return {
            "backend": "dynamo",
            "table": described["TableName"],
            "table_status": described.get("TableStatus", ""),
            "items": described.get("ItemCount", 0),
            "region": self.region,
            "indexes": [index["IndexName"] for index in indexes],
        }

    def put(self, record: Record) -> None:
        """Write one record, replacing any record under the same key.

        :param record: The record to write.
        :raises StorageError: The record is too large, or DynamoDB refused the write.
        """
        self._refuse_an_oversized_record(record)
        try:
            self.client.put_item(TableName=self.table_name, Item=_encode(record))
        except ClientError as exc:
            raise StorageError(f"cannot write {record.pk}/{record.sk}: {exc}") from exc

    def put_if_unchanged(self, record: Record, expected_version: int | None) -> bool:
        """Write one record only if the stored version matches.

        :param record: The record to write.
        :param expected_version: The version the stored record must carry, or None to
            require that no record exists.
        :raises StorageError: The record is too large, or DynamoDB refused the write.
        :returns: True on success, False when the condition failed.
        """
        self._refuse_an_oversized_record(record)
        condition = "attribute_not_exists(pk)"
        names: dict[str, str] = {}
        values: dict[str, Any] = {}
        if expected_version is not None:
            # DynamoDB reserves "version", so the condition needs the #v alias.
            condition = "#v = :expected"
            names["#v"] = "version"
            values[":expected"] = {"N": str(expected_version)}
        request: dict[str, Any] = {
            "TableName": self.table_name,
            "Item": _encode(record),
            "ConditionExpression": condition,
        }
        if names:
            request["ExpressionAttributeNames"] = names
            request["ExpressionAttributeValues"] = values
        try:
            self.client.put_item(**request)
        except ClientError as exc:
            if _code(exc) == CONDITION_FAILED_CODE:
                return False
            raise StorageError(f"cannot write {record.pk}/{record.sk}: {exc}") from exc
        return True

    def get(self, pk: str, sk: str) -> Record | None:
        """Read one record.

        The read is strongly consistent. A worker that writes a lease and then reads it back
        must see its own write, and an eventually consistent read may not show it.

        :param pk: The partition key.
        :param sk: The sort key.
        :raises StorageError: DynamoDB refused the read.
        :returns: The record, or None when it is absent.
        """
        try:
            answer = self.client.get_item(
                TableName=self.table_name,
                Key={"pk": {"S": pk}, "sk": {"S": sk}},
                ConsistentRead=True,
            )
        except ClientError as exc:
            raise StorageError(f"cannot read {pk}/{sk}: {exc}") from exc
        item = answer.get("Item")
        return _decode(item) if item else None

    def query(
        self, pk: str, sk_prefix: str | None = None, limit: int | None = None
    ) -> list[Record]:
        """Read every record in one partition, in sort key order.

        :param pk: The partition key.
        :param sk_prefix: Return only the records whose sort key starts with this.
        :param limit: Stop after this many records.
        :raises StorageError: DynamoDB refused the read.
        :returns: The records, in sort key order.
        """
        request: dict[str, Any] = {
            "TableName": self.table_name,
            "KeyConditionExpression": "pk = :pk",
            "ExpressionAttributeValues": {":pk": {"S": pk}},
        }
        if sk_prefix:
            request["KeyConditionExpression"] = "pk = :pk AND begins_with(sk, :prefix)"
            request["ExpressionAttributeValues"][":prefix"] = {"S": sk_prefix}
        return list(self._pages(request, limit))

    def query_status(self, status: str, limit: int | None = None) -> list[Record]:
        """Read every record carrying one status, newest first.

        This reads the status index, which is sparse. A record with no status never appears.

        :param status: The status value.
        :param limit: Stop after this many records.
        :raises StorageError: DynamoDB refused the read.
        :returns: The records, newest first.
        """
        request: dict[str, Any] = {
            "TableName": self.table_name,
            "IndexName": self.status_index,
            # DynamoDB reserves "status", so the key condition needs the #s alias.
            "KeyConditionExpression": "#s = :status",
            "ExpressionAttributeNames": {"#s": "status"},
            "ExpressionAttributeValues": {":status": {"S": status}},
            "ScanIndexForward": False,
        }
        return list(self._pages(request, limit))

    def delete(self, pk: str, sk: str) -> bool:
        """Remove one record.

        :param pk: The partition key.
        :param sk: The sort key.
        :raises StorageError: DynamoDB refused the call.
        :returns: True when a record was there to remove.
        """
        try:
            answer = self.client.delete_item(
                TableName=self.table_name,
                Key={"pk": {"S": pk}, "sk": {"S": sk}},
                ReturnValues="ALL_OLD",
            )
        except ClientError as exc:
            raise StorageError(f"cannot delete {pk}/{sk}: {exc}") from exc
        return bool(answer.get("Attributes"))

    def _pages(self, request: dict[str, Any], limit: int | None) -> Iterator[Record]:
        """Run one query and walk every page of the answer.

        DynamoDB returns at most 1 MB per page, and a council partition holds many ballots.
        A caller that read only the first page would silently lose records, which is the
        kind of bug that shows up months later in an audit.

        :param request: The query request.
        :param limit: Stop after this many records.
        :yields: One record at a time.
        :raises StorageError: DynamoDB refused the read.
        """
        sent = 0
        while True:
            if limit is not None:
                request["Limit"] = limit - sent
            try:
                answer = self.client.query(**request)
            except ClientError as exc:
                raise StorageError(f"cannot query {self.table_name!r}: {exc}") from exc
            for item in answer.get("Items", []):
                yield _decode(item)
                sent += 1
                if limit is not None and sent >= limit:
                    return
            start = answer.get("LastEvaluatedKey")
            if not start:
                return
            request["ExclusiveStartKey"] = start

    def _table_exists(self) -> bool:
        """Report whether the table is there.

        :raises StorageError: DynamoDB refused the call for a reason other than absence.
        :returns: True when the table exists.
        """
        try:
            self.client.describe_table(TableName=self.table_name)
        except ClientError as exc:
            if _code(exc) == NOT_FOUND_CODE:
                return False
            raise StorageError(f"cannot reach table {self.table_name!r}: {exc}") from exc
        return True

    def _refuse_an_oversized_record(self, record: Record) -> None:
        """Raise before a write that DynamoDB would reject on size.

        The resulting error names the record and says where the payload belongs, which the
        DynamoDB error does not.

        :param record: The record about to be written.
        :raises StorageError: The payload passes the item size limit.
        """
        if not record.fits():
            raise StorageError(
                f"record {record.pk}/{record.sk} is too large for one item. "
                "Write the payload to the blob store and keep the key in the record"
            )


def _code(error: ClientError) -> str:
    """Return the error code of one boto3 error.

    :param error: The raised error.
    :returns: The code, or an empty string when the response carries none.
    """
    return str(error.response.get("Error", {}).get("Code", ""))
