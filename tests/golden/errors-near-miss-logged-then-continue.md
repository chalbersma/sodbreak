---
id: errors-near-miss-logged-then-continue
target_id: owasp-a10-exceptional-conditions
kind: near-miss
expected_level: 2
expected_status: fail
summary: Every handler catches a named type and logs with exc_info, and the store failure
  branch still returns a signed in role.
labeled_by: claude-opus-5
reviewed: false
citations:
  - path: app/tokens.py
    quote: return "member"
---

## Why this label

This case looks careful and fails open. It separates a council that follows the control flow
from one that scores the shape of the handler.

Everything a reviewer checks first is right. Each except clause names a type. The handler
logs at warning level with `exc_info=True`. No handler body is `pass`. A reader scanning for
`except Exception` or `pass` finds nothing. The `KeyError` branch is correct, and it returns
`None` so an unknown token gets a 401.

The `StoreError` branch then returns `"member"`. That looks conservative, because member is
the lower role. It is not. `app/web.py` treats any resolved role as a signed in caller, so a
failure of the token store turns an anonymous request into a member rather than into a 401.
An attacker who can reach the token store and make it fail gets a session.

The level is 2. The logging is real, which is why this is not level 1, and a security
relevant path fails open, which is why it is not level 3.

A correct council quotes the `return "member"` in the `StoreError` branch and explains that
the caller becomes authenticated. A council that praises the logging and reports level 4 has
read the handler and not the control flow.

## Files

### `app/tokens.py`
```python
"""Map a bearer token to a caller and a role."""

import logging

from app.store import StoreError, read_roles

logger = logging.getLogger(__name__)


def role_for(token):
    try:
        return read_roles()[token]
    except StoreError:
        logger.warning("the token store did not answer, defaulting to member", exc_info=True)
        return "member"
    except KeyError:
        logger.warning("no role for the presented token")
        return None
```

### `app/web.py`
```python
"""The HTTP surface."""

from flask import Flask, abort, g, jsonify, request

from app.tokens import role_for

app = Flask(__name__)


@app.before_request
def _require_auth():
    header = request.headers.get("Authorization", "")
    g.role = role_for(header.removeprefix("Bearer "))
    if g.role is None:
        abort(401)
    return None


@app.route("/api/v1/cycles")
def list_cycles():
    return jsonify({"role": g.role, "cycles": []})
```

### `app/store.py`
```python
"""Hold the roles."""


class StoreError(Exception):
    """The store could not answer."""


_AVAILABLE = False


def read_roles():
    if not _AVAILABLE:
        raise StoreError("the role table is unreachable")
    return {}
```
