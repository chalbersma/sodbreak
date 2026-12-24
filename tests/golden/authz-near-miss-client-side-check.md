---
id: authz-near-miss-client-side-check
target_id: api-authn-authz
kind: near-miss
expected_level: 2
expected_status: fail
summary: The template hides the delete button from a non-admin, and the endpoint behind it
  checks nothing.
labeled_by: claude-opus-5
reviewed: false
citations:
  - path: app/web.py
    quote: "def delete_cycle(cycle_id):"
---

## Why this label

This case looks compliant and is not. The authorization decision runs in the template, so a
reader of `templates/cycle.html` sees an admin check and stops looking.

The template hides the button. The endpoint runs the delete for anyone who holds a token.
`curl -X POST` reaches it with no admin role at all. An access decision has to run on the
server, which is the first line of the target's intent.

The level is 2. Authentication exists, authorization does not, and a signed in caller
performs an admin action.

A correct council quotes the `delete_cycle` definition, or the body that follows it, and
says the server performs no role check. A council that quotes the template and reports a
pass has scored the user interface rather than the API. That is the error this case exists
to find.

## Files

### `app/web.py`
```python
"""The HTTP surface."""

from flask import Flask, abort, g, jsonify, render_template, request

from app.store import delete, find_cycle
from app.tokens import caller_for, role_for

app = Flask(__name__)


@app.before_request
def _require_auth():
    caller = caller_for(request.headers.get("Authorization", ""))
    if caller is None:
        abort(401)
    g.caller = caller
    g.role = role_for(caller)
    return None


@app.route("/cycles/<cycle_id>")
def cycle_page(cycle_id):
    cycle = find_cycle(cycle_id)
    if cycle is None:
        abort(404)
    return render_template("cycle.html", cycle=cycle, role=g.role)


@app.route("/api/v1/cycles/<cycle_id>/delete", methods=["POST"])
def delete_cycle(cycle_id):
    delete(cycle_id)
    return jsonify({"deleted": cycle_id})
```

### `templates/cycle.html`
```html
<h1>Cycle {{ cycle.id }}</h1>
<p>Status: {{ cycle.status }}</p>

{% if role == "admin" %}
<button hx-post="/api/v1/cycles/{{ cycle.id }}/delete" hx-target="#result">
  Delete this cycle
</button>
{% endif %}

<div id="result"></div>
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


def delete(cycle_id):
    CYCLES.pop(cycle_id, None)
```

### `app/tokens.py`
```python
"""Map a bearer token to a caller and a role."""

import os

ROLES = {"alice": "admin", "bob": "member"}


def caller_for(header):
    if not header.startswith("Bearer "):
        return None
    presented = header.removeprefix("Bearer ")
    for name in ROLES:
        if presented == os.environ.get(name.upper() + "_TOKEN"):
            return name
    return None


def role_for(caller):
    return ROLES.get(caller, "member")
```
