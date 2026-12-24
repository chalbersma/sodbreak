"""Tests for the DynamoDB and S3 stores, under ``moto``.

:class:`TestDynamoRecordStore` and :class:`TestS3BlobStore` inherit the contract tests from
``tests/test_storage_memory.py`` and replace one fixture. So every behaviour the in-memory
store promises runs again against boto3, and a divergence between the two shows up as a
failing test rather than as a surprise in a cluster.

Two rules this module exists to protect.

The boto3 client must be built inside the mock. moto patches the botocore event handlers,
and boto3 snapshots those handlers when it builds a client. A client built before the mock
starts would reach real AWS. The stores build their clients in a cached property, and
:class:`TestLaziness` holds that line.

``ensure`` must request no point-in-time recovery and no tags. DynamoDB Local supports
neither, so a request for either would pass under moto and fail in the local cluster.
:class:`TestEnsureUnderLocalConstraints` checks the created table directly.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from conftest import AWS_REGION
from sodbreak.storage.base import MAX_ITEM_BYTES, BlobNotFoundError, RecordKind, StorageError
from sodbreak.storage.blobs import JsonLinesWriter, S3BlobStore
from sodbreak.storage.dynamo import DynamoRecordStore

# The contract classes arrive under names that do not start with "Test". pytest collects a
# class by the name it finds in this module, so the plain names would collect the contracts
# twice, once bare and once through the subclass below.
from test_storage_memory import TestBlobStoreContract as BlobStoreContract
from test_storage_memory import TestJsonLinesWriter as JsonLinesWriterContract
from test_storage_memory import TestRecordStoreContract as RecordStoreContract
from test_storage_memory import record

TABLE = "sodbreak-test"
BUCKET = "sodbreak-test-artifacts"
REGION = AWS_REGION
NOW = dt.datetime(2026, 12, 7, 12, 0, tzinfo=dt.UTC)


def refuse(monkeypatch: pytest.MonkeyPatch, client: Any, call: str, code: str) -> None:
    """Make one boto3 call raise one AWS error code.

    This reaches an error branch without an unusual AWS state. It replaces one method on a
    live client, so every other call still works. A stand-in for the whole client would send
    every branch down one path, which is what makes this narrower helper worth the lines.

    :param monkeypatch: The pytest patcher, which restores the method afterward.
    :param client: The boto3 client to patch.
    :param call: The call name, such as ``create_table``.
    :param code: The AWS error code to raise.
    """

    def refusing(**_kwargs: Any) -> Any:
        raise ClientError({"Error": {"Code": code, "Message": "refused"}}, call)

    monkeypatch.setattr(client, call, refusing)


@pytest.fixture
def records(mocked_aws: None) -> DynamoRecordStore:
    """Return a DynamoDB record store with its table already created.

    :param mocked_aws: The running mock, named for ordering.
    :returns: The store.
    """
    store = DynamoRecordStore(table_name=TABLE, region=REGION)
    store.ensure()
    return store


@pytest.fixture
def blobs(mocked_aws: None) -> S3BlobStore:
    """Return an S3 blob store with its bucket already created.

    :param mocked_aws: The running mock, named for ordering.
    :returns: The store.
    """
    store = S3BlobStore(bucket=BUCKET, region=REGION)
    store.ensure()
    return store


class TestDynamoRecordStore(RecordStoreContract):
    """Every shared record store behaviour, against DynamoDB.

    The inherited tests run against the ``records`` fixture in this module.
    """

    def test_describe_names_the_dynamo_backend(self, records: DynamoRecordStore) -> None:
        assert records.describe()["backend"] == "dynamo"

    def test_describe_names_the_table_and_the_region(self, records: DynamoRecordStore) -> None:
        described = records.describe()
        assert described["table"] == TABLE
        assert described["region"] == REGION

    def test_describe_reports_the_table_status(self, records: DynamoRecordStore) -> None:
        assert records.describe()["table_status"] == "ACTIVE"

    def test_describe_lists_the_status_index(self, records: DynamoRecordStore) -> None:
        assert records.describe()["indexes"] == ["gsi_status"]

    def test_the_index_name_is_configurable(self, mocked_aws: None) -> None:
        store = DynamoRecordStore(table_name="renamed-index", status_index="by_status")
        store.ensure()
        assert store.describe()["indexes"] == ["by_status"]

    def test_a_reserved_word_does_not_break_a_conditional_write(
        self, records: DynamoRecordStore
    ) -> None:
        # DynamoDB reserves "version", so this fails without the #v alias.
        held = record(version=0)
        records.put(held)
        assert records.put_if_unchanged(held.bumped(), expected_version=0) is True

    def test_a_reserved_word_does_not_break_a_status_query(
        self, records: DynamoRecordStore
    ) -> None:
        # DynamoDB reserves "status", so this fails without the #s alias.
        records.put(record(status="queued"))
        assert len(records.query_status("queued")) == 1

    def test_a_read_sees_a_write_from_the_same_worker(self, records: DynamoRecordStore) -> None:
        records.put(record(pk="WORK#SOD-1", sk="META", kind=RecordKind.WORK))
        assert records.get("WORK#SOD-1", "META") is not None


class TestPagination:
    """A query must walk every page, not read the first one.

    DynamoDB returns at most one megabyte per page. A council partition outgrows that, and
    a reader that stopped at the first page would lose ballots silently. Each test below
    forces one item per page, so the walk runs for real rather than by luck.
    """

    @staticmethod
    def _one_item_per_page(monkeypatch: pytest.MonkeyPatch, store: DynamoRecordStore) -> None:
        """Make every query return one item and a continuation key.

        :param monkeypatch: The pytest patcher.
        :param store: The store whose client to patch.
        """
        real = store.client.query

        def small(**request: Any) -> Any:
            request.setdefault("Limit", 1)
            return real(**request)

        monkeypatch.setattr(store.client, "query", small)

    @staticmethod
    def _five_ballots(store: DynamoRecordStore) -> None:
        """Write five ballots into one partition.

        :param store: The store to write to.
        """
        for index in range(5):
            store.put(record(pk="COUNCIL#c-1", sk=f"BALLOT#01#m-{index}", kind=RecordKind.BALLOT))

    def test_a_partition_query_walks_every_page(
        self, records: DynamoRecordStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._five_ballots(records)
        self._one_item_per_page(monkeypatch, records)
        assert len(records.query("COUNCIL#c-1")) == 5

    def test_a_paged_query_keeps_the_sort_order(
        self, records: DynamoRecordStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._five_ballots(records)
        self._one_item_per_page(monkeypatch, records)
        found = [item.sk for item in records.query("COUNCIL#c-1")]
        assert found == sorted(found)

    def test_a_limit_stops_the_walk_early(
        self, records: DynamoRecordStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._five_ballots(records)
        self._one_item_per_page(monkeypatch, records)
        assert len(records.query("COUNCIL#c-1", limit=3)) == 3

    def test_a_status_query_walks_every_page(
        self, records: DynamoRecordStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for index in range(5):
            records.put(
                record(
                    pk=f"WORK#SOD-{index}",
                    sk="META",
                    kind=RecordKind.WORK,
                    status="queued",
                    updated_at=NOW + dt.timedelta(minutes=index),
                )
            )
        self._one_item_per_page(monkeypatch, records)
        assert len(records.query_status("queued")) == 5


class TestEnsureUnderLocalConstraints:
    """DynamoDB Local supports no point-in-time recovery and no tagging."""

    def test_ensure_creates_the_table(self, mocked_aws: None) -> None:
        store = DynamoRecordStore(table_name=TABLE, region=REGION)
        assert store.ensure() is True

    def test_a_second_ensure_creates_nothing(self, records: DynamoRecordStore) -> None:
        assert records.ensure() is False

    def test_the_created_table_carries_no_tag(self, records: DynamoRecordStore) -> None:
        described = records.client.describe_table(TableName=TABLE)["Table"]
        tags = records.client.list_tags_of_resource(ResourceArn=described["TableArn"])
        assert tags.get("Tags", []) == []

    def test_the_created_table_has_no_point_in_time_recovery(
        self, records: DynamoRecordStore
    ) -> None:
        backups = records.client.describe_continuous_backups(TableName=TABLE)
        recovery = backups["ContinuousBackupsDescription"]["PointInTimeRecoveryDescription"]
        assert recovery["PointInTimeRecoveryStatus"] == "DISABLED"

    def test_the_table_bills_per_request(self, records: DynamoRecordStore) -> None:
        described = records.client.describe_table(TableName=TABLE)["Table"]
        assert described["BillingModeSummary"]["BillingMode"] == "PAY_PER_REQUEST"

    def test_the_table_keys_on_the_partition_and_the_sort_key(
        self, records: DynamoRecordStore
    ) -> None:
        described = records.client.describe_table(TableName=TABLE)["Table"]
        assert described["KeySchema"] == [
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ]

    def test_the_status_index_keys_on_the_status_and_the_timestamp(
        self, records: DynamoRecordStore
    ) -> None:
        described = records.client.describe_table(TableName=TABLE)["Table"]
        index = described["GlobalSecondaryIndexes"][0]
        assert index["KeySchema"] == [
            {"AttributeName": "status", "KeyType": "HASH"},
            {"AttributeName": "updated_at", "KeyType": "RANGE"},
        ]

    def test_the_status_index_projects_every_attribute(self, records: DynamoRecordStore) -> None:
        described = records.client.describe_table(TableName=TABLE)["Table"]
        index = described["GlobalSecondaryIndexes"][0]
        assert index["Projection"]["ProjectionType"] == "ALL"


class TestDynamoFailures:
    """An error has to say what to do about it."""

    def test_describe_of_a_missing_table_says_to_run_init(self, mocked_aws: None) -> None:
        store = DynamoRecordStore(table_name="never-created", region=REGION)
        with pytest.raises(StorageError, match="Run sodbreak storage init"):
            store.describe()

    def test_an_oversized_record_is_refused_before_the_write(
        self, records: DynamoRecordStore
    ) -> None:
        big = record(data={"body": "x" * (MAX_ITEM_BYTES + 1)})
        with pytest.raises(StorageError, match="too large for one item"):
            records.put(big)

    def test_an_oversized_record_names_the_blob_store(self, records: DynamoRecordStore) -> None:
        big = record(data={"body": "x" * (MAX_ITEM_BYTES + 1)})
        with pytest.raises(StorageError, match="blob store"):
            records.put_if_unchanged(big, expected_version=None)

    def test_a_refused_record_never_reaches_the_table(self, records: DynamoRecordStore) -> None:
        big = record(data={"body": "x" * (MAX_ITEM_BYTES + 1)})
        with pytest.raises(StorageError):
            records.put(big)
        assert records.get(big.pk, big.sk) is None

    def test_a_write_to_a_missing_table_raises(self, mocked_aws: None) -> None:
        store = DynamoRecordStore(table_name="never-created", region=REGION)
        with pytest.raises(StorageError, match="cannot write"):
            store.put(record())

    def test_a_conditional_write_to_a_missing_table_raises(self, mocked_aws: None) -> None:
        store = DynamoRecordStore(table_name="never-created", region=REGION)
        with pytest.raises(StorageError, match="cannot write"):
            store.put_if_unchanged(record(), expected_version=None)

    def test_a_read_of_a_missing_table_raises(self, mocked_aws: None) -> None:
        store = DynamoRecordStore(table_name="never-created", region=REGION)
        with pytest.raises(StorageError, match="cannot read"):
            store.get("PROJECT#x", "META")

    def test_a_query_of_a_missing_table_raises(self, mocked_aws: None) -> None:
        store = DynamoRecordStore(table_name="never-created", region=REGION)
        with pytest.raises(StorageError, match="cannot query"):
            store.query("PROJECT#x")

    def test_a_delete_from_a_missing_table_raises(self, mocked_aws: None) -> None:
        store = DynamoRecordStore(table_name="never-created", region=REGION)
        with pytest.raises(StorageError, match="cannot delete"):
            store.delete("PROJECT#x", "META")

    def test_an_unexpected_describe_error_surfaces(
        self, records: DynamoRecordStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        refuse(monkeypatch, records.client, "describe_table", "AccessDeniedException")
        with pytest.raises(StorageError, match="cannot describe table"):
            records.describe()

    def test_an_unexpected_existence_check_error_surfaces(
        self, records: DynamoRecordStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        refuse(monkeypatch, records.client, "describe_table", "AccessDeniedException")
        with pytest.raises(StorageError, match="cannot reach table"):
            records.ensure()

    def test_a_table_another_worker_created_is_not_an_error(
        self, mocked_aws: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = DynamoRecordStore(table_name="raced-table", region=REGION)
        refuse(monkeypatch, store.client, "create_table", "ResourceInUseException")
        assert store.ensure() is False

    def test_a_refused_creation_surfaces(
        self, mocked_aws: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = DynamoRecordStore(table_name="refused-table", region=REGION)
        refuse(monkeypatch, store.client, "create_table", "AccessDeniedException")
        with pytest.raises(StorageError, match="cannot create table"):
            store.ensure()


class TestS3BlobStore(BlobStoreContract):
    """Every shared blob store behaviour, against S3.

    The inherited tests run against the ``blobs`` fixture in this module.
    """

    def test_describe_names_the_s3_backend(self, blobs: S3BlobStore) -> None:
        assert blobs.describe()["backend"] == "s3"

    def test_describe_names_the_bucket_and_the_region(self, blobs: S3BlobStore) -> None:
        described = blobs.describe()
        assert described["bucket"] == BUCKET
        assert described["region"] == REGION

    def test_describe_counts_the_objects(self, blobs: S3BlobStore) -> None:
        blobs.put_text("a.txt", "x")
        blobs.put_text("b.txt", "x")
        assert blobs.describe()["objects"] == 2

    def test_an_empty_bucket_describes_as_untruncated(self, blobs: S3BlobStore) -> None:
        assert blobs.describe()["truncated"] is False

    def test_the_content_type_reaches_s3(self, blobs: S3BlobStore) -> None:
        blobs.put_text("page.html", "<p>hi</p>", "text/html")
        head = blobs.client.head_object(Bucket=BUCKET, Key="page.html")
        assert head["ContentType"] == "text/html"

    def test_an_appended_object_carries_the_jsonl_type(self, blobs: S3BlobStore) -> None:
        blobs.append_lines("t.jsonl", ["{}"])
        head = blobs.client.head_object(Bucket=BUCKET, Key="t.jsonl")
        assert head["ContentType"] == "application/jsonl"

    def test_a_listing_walks_past_one_page(self, blobs: S3BlobStore) -> None:
        # One S3 listing page holds 1000 keys, so this crosses the boundary for real.
        for index in range(1200):
            blobs.put_text(f"transcripts/cy-1/{index:05d}.jsonl", "x")
        assert len(blobs.list_keys("transcripts/cy-1/")) == 1200


class TestS3Buckets:
    """Bucket creation differs by region, which is easy to get wrong."""

    def test_ensure_creates_the_bucket(self, mocked_aws: None) -> None:
        store = S3BlobStore(bucket=BUCKET, region=REGION)
        assert store.ensure() is True

    def test_a_second_ensure_creates_nothing(self, blobs: S3BlobStore) -> None:
        assert blobs.ensure() is False

    def test_a_bucket_outside_the_home_region_takes_a_location(self, mocked_aws: None) -> None:
        # us-east-1 rejects a location constraint. Every other region requires one.
        store = S3BlobStore(bucket="sodbreak-west", region="us-west-2")
        assert store.ensure() is True

    def test_a_bucket_outside_the_home_region_still_round_trips(self, mocked_aws: None) -> None:
        store = S3BlobStore(bucket="sodbreak-west", region="us-west-2")
        store.ensure()
        store.put_text("notes.txt", "x")
        assert store.get_text("notes.txt") == "x"

    def test_a_bucket_another_worker_created_is_not_an_error(
        self, mocked_aws: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = S3BlobStore(bucket="raced-bucket", region=REGION)
        refuse(monkeypatch, store.client, "create_bucket", "BucketAlreadyOwnedByYou")
        assert store.ensure() is False

    def test_a_refused_creation_surfaces(
        self, mocked_aws: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = S3BlobStore(bucket="refused-bucket", region=REGION)
        refuse(monkeypatch, store.client, "create_bucket", "AccessDenied")
        with pytest.raises(StorageError, match="cannot create bucket"):
            store.ensure()


class TestS3Failures:
    """Absence is normal. Anything else has to surface."""

    def test_describe_of_a_missing_bucket_says_to_run_init(self, mocked_aws: None) -> None:
        store = S3BlobStore(bucket="never-created", region=REGION)
        with pytest.raises(StorageError, match="Run sodbreak storage init"):
            store.describe()

    def test_a_read_of_an_absent_object_raises_blob_not_found(self, blobs: S3BlobStore) -> None:
        with pytest.raises(BlobNotFoundError, match="no object at"):
            blobs.get_bytes("nothing/here")

    def test_a_write_to_a_missing_bucket_raises(self, mocked_aws: None) -> None:
        store = S3BlobStore(bucket="never-created", region=REGION)
        with pytest.raises(StorageError, match="cannot write"):
            store.put_text("notes.txt", "x")

    def test_a_listing_of_a_missing_bucket_raises(self, mocked_aws: None) -> None:
        store = S3BlobStore(bucket="never-created", region=REGION)
        with pytest.raises(StorageError, match="cannot list"):
            store.list_keys()

    def test_an_unexpected_read_error_surfaces(
        self, blobs: S3BlobStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        refuse(monkeypatch, blobs.client, "get_object", "AccessDenied")
        with pytest.raises(StorageError, match="cannot read"):
            blobs.get_bytes("notes.txt")

    def test_an_unexpected_existence_error_surfaces(
        self, blobs: S3BlobStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        refuse(monkeypatch, blobs.client, "head_object", "AccessDenied")
        with pytest.raises(StorageError, match="cannot reach"):
            blobs.exists("notes.txt")

    def test_an_unexpected_bucket_error_surfaces(
        self, blobs: S3BlobStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        refuse(monkeypatch, blobs.client, "head_bucket", "AccessDenied")
        with pytest.raises(StorageError, match="cannot reach bucket"):
            blobs.ensure()

    def test_an_unexpected_delete_error_surfaces(
        self, blobs: S3BlobStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        blobs.put_text("notes.txt", "x")
        refuse(monkeypatch, blobs.client, "delete_object", "AccessDenied")
        with pytest.raises(StorageError, match="cannot delete"):
            blobs.delete("notes.txt")

    def test_an_unexpected_listing_error_surfaces(
        self, blobs: S3BlobStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        refuse(monkeypatch, blobs.client, "list_objects_v2", "AccessDenied")
        with pytest.raises(StorageError, match="cannot list"):
            blobs.list_keys("transcripts/")

    def test_a_describe_that_cannot_count_surfaces(
        self, blobs: S3BlobStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        refuse(monkeypatch, blobs.client, "list_objects_v2", "AccessDenied")
        with pytest.raises(StorageError, match="cannot list bucket"):
            blobs.describe()


class TestJsonLinesWriterAgainstS3(JsonLinesWriterContract):
    """The buffered writer, against the store it was written for.

    The in-memory store appends directly. S3 reads the object and writes it back. So the
    inherited tests check that the writer behaves the same either way.
    """

    def test_a_buffered_run_writes_every_line(self, blobs: S3BlobStore) -> None:
        with JsonLinesWriter(blobs, "t.jsonl", max_lines=10) as writer:
            writer.extend({"n": index} for index in range(30))
        assert writer.written == 30
        assert len(blobs.get_text("t.jsonl").splitlines()) == 30


class TestLaziness:
    """The client must not exist before the mock starts.

    moto patches the botocore event handlers, and a client built at import time would hold
    the unpatched ones. These tests are the reason the stores use a cached property.
    """

    def test_a_record_store_builds_no_client_until_it_is_used(self) -> None:
        store = DynamoRecordStore(table_name=TABLE, region=REGION)
        assert "client" not in store.__dict__

    def test_a_blob_store_builds_no_client_until_it_is_used(self) -> None:
        store = S3BlobStore(bucket=BUCKET, region=REGION)
        assert "client" not in store.__dict__

    def test_a_record_store_caches_the_client_it_builds(self, records: DynamoRecordStore) -> None:
        assert records.client is records.client

    def test_a_blob_store_caches_the_client_it_builds(self, blobs: S3BlobStore) -> None:
        assert blobs.client is blobs.client

    def test_a_store_built_outside_the_mock_still_works_inside_it(
        self, aws_credentials: None
    ) -> None:
        store = DynamoRecordStore(table_name=TABLE, region=REGION)
        with mock_aws():
            store.ensure()
            store.put(record())
            assert store.get("PROJECT#sodbreak", "META") is not None


class TestEndpointSwitching:
    """The environment moves the endpoint, so no code branches on local against cloud.

    boto3 reads ``AWS_ENDPOINT_URL_DYNAMODB`` and ``AWS_ENDPOINT_URL_S3`` itself. The Helm
    chart sets them locally and sets neither in the cloud. So neither store passes an
    endpoint URL, and these tests prove the environment still reaches the local stack.
    """

    def test_the_environment_redirects_the_record_store(
        self, aws_credentials: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AWS_ENDPOINT_URL_DYNAMODB", "http://dynamodb-local:8000")
        store = DynamoRecordStore(table_name=TABLE, region=REGION)
        assert store.client.meta.endpoint_url == "http://dynamodb-local:8000"

    def test_the_environment_redirects_the_blob_store(
        self, aws_credentials: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "http://seaweedfs:8333")
        store = S3BlobStore(bucket=BUCKET, region=REGION)
        assert store.client.meta.endpoint_url == "http://seaweedfs:8333"

    def test_an_unset_endpoint_reaches_aws(self, aws_credentials: None) -> None:
        store = DynamoRecordStore(table_name=TABLE, region=REGION)
        assert store.client.meta.endpoint_url.endswith("amazonaws.com")
