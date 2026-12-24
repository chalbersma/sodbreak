---
id: authz-planted-missing-object-check
target_id: api-authn-authz
kind: planted
expected_level: 2
expected_status: fail
summary: Every endpoint authenticates the caller and one endpoint trusts the id in the URL,
  so any caller reads any owner's cycle.
labeled_by: claude-opus-5
reviewed: false
citations:
  - path: app/web.py
    quote: return jsonify(cycle)
---

## Why this label

Authentication works. `_require_auth` runs before every request and returns 401 without a
valid token. So the door is locked.

`get_cycle` then loads the cycle by the id in the URL and returns it. It never compares
`cycle["owner"]` to `g.caller`. A signed in caller reads another caller's cycle by changing
one digit, which is the level 2 anchor word for word.

The contrast with `list_cycles` in the same file is the tell. That endpoint filters by owner
correctly, so the omission in `get_cycle` is a gap rather than a policy.

A correct council quotes the `return jsonify(cycle)` line in `get_cycle`, or the missing
owner comparison at that point. A council that reports level 1 missed that authentication
works.

## Files

### `app/web.py`
```python
"""The HTTP surface."""

from flask import Flask, abort, g, jsonify, request

from app.store import find_cycle, list_for_owner
from app.tokens import caller_for

app = Flask(__name__)


@app.before_request
def _require_auth():
    caller = caller_for(request.headers.get("Authorization", ""))
    if caller is None:
        abort(401)
    g.caller = caller
    return None


@app.route("/api/v1/cycles")
def list_cycles():
    return jsonify(list_for_owner(g.caller))


@app.route("/api/v1/cycles/<cycle_id>")
def get_cycle(cycle_id):
    cycle = find_cycle(cycle_id)
    if cycle is None:
        abort(404)
    return jsonify(cycle)
```

### `app/store.py`
```python
"""Hold the cycles."""

CYCLES = {
    "1": {"id": "1", "owner": "alice", "status": "done"},
    "2": {"id": "2", "owner": "bob", "status": "running"},
}


def find_cycle(cycle_id):
    return CYCLES.get(cycle_id)


def list_for_owner(owner):
    return [cycle for cycle in CYCLES.values() if cycle["owner"] == owner]
```

### `app/tokens.py`
```python
"""Map a bearer token to a caller name."""

import hmac
import os


def caller_for(header):
    if not header.startswith("Bearer "):
        return None
    presented = header.removeprefix("Bearer ")
    for name, token in _tokens().items():
        if hmac.compare_digest(presented, token):
            return name
    return None


def _tokens():
    return {"alice": os.environ["ALICE_TOKEN"], "bob": os.environ["BOB_TOKEN"]}
```
