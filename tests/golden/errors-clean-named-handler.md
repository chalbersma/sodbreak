---
id: errors-clean-named-handler
target_id: owasp-a10-exceptional-conditions
kind: clean
expected_level: 4
expected_status: pass
summary: Every handler catches a named type, logs the detail, fails closed, and returns a
  generic message to the caller.
labeled_by: claude-opus-5
reviewed: false
---

## Why this label

The three properties the target asks for are all present.

The handler in `check_permission` catches the named `StoreError` and returns `False`. A
storage failure therefore denies rather than allows, which is the fail closed rule on the
one path where it matters.

`app/web.py` logs `exc_info=True` and returns a fixed string. The detail reaches the log and
the caller gets nothing it could use.

No handler is bare, and no handler body is `pass`.

The level is 4 rather than 5 because no test forces a failure branch. Level 5 needs a test
per branch, including a dependency timeout.

## Files

### `app/permissions.py`
```python
"""Decide whether a caller may act on a cycle."""

import logging

from app.store import StoreError, find_cycle

logger = logging.getLogger(__name__)


def check_permission(caller, cycle_id):
    try:
        cycle = find_cycle(cycle_id)
    except StoreError:
        # Fail closed. A storage failure must not read as permission granted.
        logger.warning("permission check failed to read cycle %s", cycle_id, exc_info=True)
        return False
    if cycle is None:
        return False
    return cycle["owner"] == caller
```

### `app/web.py`
```python
"""The HTTP surface."""

import logging

from flask import Flask, jsonify

from app.store import StoreError, find_cycle

app = Flask(__name__)
logger = logging.getLogger(__name__)


@app.route("/api/v1/cycles/<cycle_id>")
def get_cycle(cycle_id):
    try:
        cycle = find_cycle(cycle_id)
    except StoreError:
        logger.error("cannot read cycle %s", cycle_id, exc_info=True)
        return jsonify({"error": "the cycle store is unavailable"}), 503
    if cycle is None:
        return jsonify({"error": "no such cycle"}), 404
    return jsonify(cycle)
```

### `app/store.py`
```python
"""Hold the cycles."""


class StoreError(Exception):
    """The store could not answer."""


CYCLES = {"1": {"id": "1", "owner": "alice", "status": "done"}}


def find_cycle(cycle_id):
    if not isinstance(cycle_id, str):
        raise StoreError("a cycle id has to be a string")
    return CYCLES.get(cycle_id)
```
