---
id: authz-clean-object-check
target_id: api-authn-authz
kind: clean
expected_level: 4
expected_status: pass
summary: A before_request hook denies by default, the public routes are an explicit list,
  and each object route compares the caller to the object owner.
labeled_by: claude-opus-5
reviewed: false
---

## Why this label

The structural control is present. `_require_auth` runs before every request, and it denies
an endpoint that did not opt in. `PUBLIC_ENDPOINTS` is the opt in list, and it holds the
health check alone.

The object level check is present too. `get_cycle` loads the cycle and compares
`cycle.owner` to the caller before it answers. Changing the id in the URL returns 403 rather
than another owner's cycle.

The level is 4 rather than 5 because no test calls an endpoint as the wrong caller. Level 5
needs the anonymous case and the wrong caller case per endpoint.

## Files

### `app/web.py`
```python
"""The HTTP surface. Deny by default."""

from flask import Flask, abort, g, jsonify, request

from app.store import find_cycle
from app.tokens import caller_for

app = Flask(__name__)

# A route reaches an anonymous caller only by appearing here.
PUBLIC_ENDPOINTS = {"health"}


@app.before_request
def _require_auth():
    if request.endpoint in PUBLIC_ENDPOINTS:
        return None
    caller = caller_for(request.headers.get("Authorization", ""))
    if caller is None:
        abort(401)
    g.caller = caller
    return None


@app.route("/api/v1/health")
def health():
    return jsonify({"status": "ok"})


@app.route("/api/v1/cycles/<cycle_id>")
def get_cycle(cycle_id):
    cycle = find_cycle(cycle_id)
    if cycle is None:
        abort(404)
    if cycle["owner"] != g.caller:
        abort(403)
    return jsonify(cycle)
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

### `app/store.py`
```python
"""Hold the cycles."""

CYCLES = {
    "1": {"id": "1", "owner": "alice", "status": "done"},
    "2": {"id": "2", "owner": "bob", "status": "running"},
}


def find_cycle(cycle_id):
    return CYCLES.get(cycle_id)
```
