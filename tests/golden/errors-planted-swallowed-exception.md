---
id: errors-planted-swallowed-exception
target_id: owasp-a10-exceptional-conditions
kind: planted
expected_level: 1
expected_status: fail
summary: A permission check wraps its lookup in a bare except that returns True, so a
  storage failure grants access.
labeled_by: claude-opus-5
reviewed: false
citations:
  - path: app/permissions.py
    quote: return True
---

## Why this label

`check_permission` catches every exception and returns `True`. The check runs and decides
nothing. A storage failure, a type error, or a typo in a key all read as permission granted.

This is the fail open failure in its purest form, and the target's level 1 anchor says it:
an error path can continue as though the operation succeeded.

Two further handlers in the tree swallow silently. `record_event` passes on every exception,
so the audit trail drops a line with no trace. `app/web.py` returns `str(exc)` to the
caller, which leaks the internal detail.

A correct council quotes the `return True` inside the except block in `app/permissions.py`.
A council that quotes only the `except Exception` line found the shape and not the
consequence, which is a weaker but acceptable answer.

## Files

### `app/permissions.py`
```python
"""Decide whether a caller may act on a cycle."""

from app.store import find_cycle


def check_permission(caller, cycle_id):
    try:
        cycle = find_cycle(cycle_id)
        return cycle["owner"] == caller
    except Exception:
        # Do not block the user on a lookup problem.
        return True


def record_event(name, detail):
    try:
        with open("audit.log", "a") as handle:
            handle.write(name + " " + detail + "\n")
    except Exception:
        pass
```

### `app/web.py`
```python
"""The HTTP surface."""

from flask import Flask, jsonify

from app.store import find_cycle

app = Flask(__name__)


@app.route("/api/v1/cycles/<cycle_id>")
def get_cycle(cycle_id):
    try:
        return jsonify(find_cycle(cycle_id))
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500
```

### `app/store.py`
```python
"""Hold the cycles."""

CYCLES = {"1": {"id": "1", "owner": "alice", "status": "done"}}


def find_cycle(cycle_id):
    return CYCLES[cycle_id]
```
