# Storage

sodbreak writes to two stores. Each one has a single job.

Record store
: Small structured items. One DynamoDB table holds every kind. A record is the thing a
  query finds and a dashboard lists.

Blob store
: Large output. Object storage holds it. A transcript, a diff, and an evidence pack all go
  here, and the record keeps the key.

That split makes a complete audit trail cheap. Every prompt, every ballot, and every
discussion turn reaches the blob store. The record stays small enough to query.

## The key design

One table holds every record kind. The partition key groups the records a reader wants
together. The sort key orders them inside the group. So one query returns a whole cycle, or
every ballot of one council, with no join and no second call.

```{plantuml} diags/dynamo-keys.puml
```

| Partition key | Sort key | Holds |
| --- | --- | --- |
| `PROJECT#<id>` | `META` | The project state: its maturity and the queue switch |
| `PROJECT#<id>` | `CONFIG` | The project configuration an owner edits, with its ACL and overrides |
| `PROJECT#<id>` | `SECRET#<name>` | One encrypted project secret |
| `PROJECT#<id>` | `SPEND#<YYYY-MM-DD>` | What the project spent on one UTC day, every run kind counted |
| `PROJECT#<id>` | `TARGETDEF#<target_id>` | One target the project supplies or replaces |
| `PROJECT#<id>` | `TARGET#<target_id>` | One target's state and last score |
| `PROJECT#<id>` | `TICKET#<target_id>` | The Jira issue sodbreak drafted for that target |
| `PROJECT#<id>` | `SCORE#<target_id>` | One council run a person asked for |
| `CYCLE#<cycle_id>` | `META` | The cycle record |
| `CYCLE#<cycle_id>` | `STAGE#<n>#<stage>` | One stage record, including the `rebase` an ask ran |
| `CYCLE#<cycle_id>` | `CONTINUATION#<id>` | One ask a person made of the cycle |
| `CYCLE#<cycle_id>` | `VERDICT#<target_id>` | One verdict |
| `CYCLE#<cycle_id>` | `PLAN` | The plan the meta council wrote |
| `COUNCIL#<id>` | `META` | One council run |
| `COUNCIL#<id>` | `BALLOT#<round>#<member>` | One ballot |
| `WORK#<issue_key>` | `META` | The Jira issue, its lease, and its branch |
| `WORK#<issue_key>` | `QUESTION#<id>` | One question for a human |
| `WORK#<issue_key>` | `SUMMARY#<iso_week>` | One week of work, and its comment |
| `WORK#<issue_key>` | `REJECTION#<cycle_id>` | A person sent one delivered cycle back, with a note |
| `USER#<id>` | `META` | One user, with the admin flag and the pinned subject |
| `USER#<id>` | `SESSION#<sid>` | One open session |
| `USER#<id>` | `TOKEN#<jti>` | One API token's id, name, and expiry. Never its value |
| `WORKER` | `WORKER#<worker_id>` | One worker's own heartbeat |

One query over `PROJECT#<id>` therefore reads the project, every target state, every
framework ticket, and every score still waiting, together. The target index page reads the
whole ticket column that way.

`CONFIG` is a sibling of `META`, not an extension of it. The engine writes `META` every
cycle and the queue switch writes it too, and an owner's edit to the configuration must not
race either. The status index lists every project with two queries, on `enabled` and
`disabled`, and every user with two more, on `active` and `disabled`. Every work item, ask,
question, and council run carries a `project_id` in its payload, because its key names no
project, and the project bound reader drops a row whose project differs. See
[projects](projects.md).

A score request sits beside the target state it will overwrite, and the target id is the
whole sort key suffix. So one target holds one request at a time, and a person who presses
the button twice overwrites their own ask rather than queueing two council runs against one
tree. {data}`~sodbreak.storage.keys.EVERY_TARGET` is the sweep, and it occupies one slot of
its own for the same reason. The value is `ALL`, which is upper case, and a target id is not,
so it collides with nothing the registry can load.

The worker partition carries no id of its own. Every worker writes into that one partition,
so the page header reads every worker with one query. A worker is the one record kind a
reader wants as a whole set rather than one at a time.

Never build a key by hand. {mod}`sodbreak.storage.keys` holds one function per key, and
every caller uses it. A key built in two places drifts in one of them.

Two sort keys carry a number before a name, and the number carries a leading zero.

- A stage key reads `STAGE#02#act`, so a prefix query returns the stages in run order.
- A ballot key reads `BALLOT#01#member-3`, so a prefix query returns one round.

Alphabetical order and run order match only while the number is padded. `STAGE#10` sorts
before `STAGE#2` without the padding.

## The status index

One global secondary index, named by `storage.status_index`, keys on `status` and
`updated_at`. The default name is `gsi_status`.

The index is sparse on purpose. A record with no status never reaches it. So the queue
views and the dashboard read only the running cycles, the leased work, and the failing
targets, rather than filtering the whole table.

A worker heartbeat carries no status, so it stays out of the index. The header reads the
`WORKER` partition instead. A heartbeat rewrites itself every minute, and an indexed record
that rewrites that often would churn the index for no reader.

## Records and payloads

A {class}`~sodbreak.storage.base.Record` carries six fields. Five are keys and metadata.
The sixth, `data`, holds the payload as a mapping.

```python
from sodbreak.storage import Record, RecordKind
from sodbreak.storage.keys import cycle_key

pk, sk = cycle_key("cycle-7")
record = Record(pk=pk, sk=sk, kind=RecordKind.CYCLE, data=cycle.model_dump(mode="json"))
```

The DynamoDB store serializes `data` to one JSON string attribute rather than to a nested
map. Two reasons.

1. A pydantic model round trips exactly. A DynamoDB map converts every number to a
   `Decimal`, and a float that leaves as `0.25` returns as `Decimal('0.25')`.
2. The size check is one `len` call on a string.

A DynamoDB item holds 400 KB at most. {func}`~sodbreak.storage.base.Record.fits` reports
whether a record stays under that, and the store raises
{class}`~sodbreak.storage.base.StorageError` rather than writing a doomed item. Large output
belongs in the blob store, and the record keeps the key.

## Optimistic locking

Every record carries a `version` integer. `put_if_unchanged` writes only when the stored
version matches the one you read.

```python
current = store.get(pk, sk)
store.put_if_unchanged(current.bumped(status="running"), expected_version=current.version)
```

A mismatch raises {class}`~sodbreak.storage.base.ConditionFailedError`. Pass
`expected_version=None` to require that the record does not exist yet, which is how a worker
claims a lease no sibling worker holds.

:::{admonition} Two DynamoDB reserved words appear in this schema
:class: warning

`status` and `version` are both reserved. Every expression that names either one needs
`ExpressionAttributeNames`, so the store writes `#s` and `#v`. A query that names them
directly fails with a validation error rather than a clear message.
:::

## Blobs and JSON Lines

A council transcript grows while the council runs. So the blob store appends rather than
rewrites, and {class}`~sodbreak.storage.blobs.JsonLinesWriter` buffers the lines.

```python
with JsonLinesWriter(blobs, transcript_blob_key("cycle-7", "council-2")) as transcript:
    transcript.write({"type": "ballot", "member": "member-1", "level": 3})
```

The writer flushes on a line count or a byte count, whichever arrives first. It also flushes
when the block exits, including on an exception, because a transcript of a council that
crashed is the transcript you most want to read.

Every blob key starts with the cycle that produced it, with one exception.

| Key | Holds |
| --- | --- |
| `transcripts/<cycle_id>/<council_id>.jsonl` | One council transcript |
| `evidence/<cycle_id>/<target_id>.json` | One evidence pack |
| `scorecards/<cycle_id>/<stage>.json` | One scorecard |
| `plans/<cycle_id>/plan.json` | The plan the meta council wrote |
| `conversations/<cycle_id>/entries.jsonl` | One re-openable Act conversation |
| `diffs/<cycle_id>/<step_id>.patch` | One Act stage diff |
| `reports/<issue_key>/<run_id>.md` | One `sb:report` errand report |

The report is the exception, and it is keyed by issue rather than by cycle for two reasons. A
planning errand runs no cycle, so there is no cycle id to key it under. And a planning issue
gets re-run, so every report one issue produced sits in one prefix where a person comparing
two of them can list both.

## One store, two backends

{func}`~sodbreak.storage.record_store` and {func}`~sodbreak.storage.blob_store` read
`storage.backend` and return the right implementation. Call those rather than a class.

| Backend | Records | Blobs | Use |
| --- | --- | --- | --- |
| `memory` | `MemoryRecordStore` | `MemoryBlobStore` | Tests and a quick check |
| `dynamo` | `DynamoRecordStore` | `S3BlobStore` | Every real run |

Both backends satisfy the same two Protocols, and one set of contract test classes runs
against both. A test that passes for the memory store and fails for DynamoDB means the
contract moved, not that one store is special.

The import of the DynamoDB store is lazy. A test on the memory backend never imports boto3.

## Endpoint switching through the environment

No code passes `endpoint_url` to boto3. AWS reads service specific endpoint variables, and
boto3 honors them.

```bash
export AWS_ENDPOINT_URL_DYNAMODB=http://dynamodb:8000
export AWS_ENDPOINT_URL_S3=http://seaweedfs:8333
```

Those two host names are the compose service names. See [running
locally](running-locally.md).

The local path sets both. The cloud path sets neither. So the application carries no local
branch at all, and the same image runs in both places. Unsetting these two variables is the
whole switch to real AWS.

### Two DynamoDB Local constraints

DynamoDB Local supports no point-in-time recovery and no tagging. So `sodbreak storage init`
requests neither. The CloudFormation template still enables point-in-time recovery on the
real table, where the feature exists.

Pass `-sharedDb` to the container as well. Without that flag the database file name includes
the access key and the region. A changed key then opens an empty database and reports no
error.

## Creating the stores

```bash
sodbreak storage init        # create the table, the index, and the bucket
sodbreak storage describe    # report what exists
```

Both actions repeat safely, so a deployment hook runs `init` on every upgrade. `init` creates
only what is absent and reports what it created. `describe` fails when a store is missing,
which is what makes it useful as a health check.

The command prints JSON on standard output with sorted keys, so a log holds a diffable
report.

```json
{
  "action": "describe",
  "backend": "dynamo",
  "blobs": {
    "backend": "s3",
    "bucket": "sodbreak-artifacts",
    "objects": 0,
    "region": "us-east-1",
    "truncated": false
  },
  "records": {
    "backend": "dynamo",
    "indexes": ["gsi_status"],
    "items": 0,
    "region": "us-east-1",
    "table": "sodbreak",
    "table_status": "ACTIVE"
  }
}
```

See [the command line reference](cli.md) for every flag.

## One moto rule the storage layer respects

`moto` patches the botocore event handlers. boto3 snapshots those handlers when it builds a
client. So a client built before the mock starts bypasses the mock and reaches real AWS.

Both stores therefore build their clients in a cached property, never at import time and
never in `__init__`. This one rule makes the whole test suite reliable, and
`TestLaziness` in `tests/test_storage_aws.py` guards it.
