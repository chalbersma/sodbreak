---
id: logging-clean-structured-sink
target_id: owasp-a09-logging-failures
kind: clean
expected_level: 4
expected_status: pass
summary: Auth failures and admin actions reach a JSON formatter with a request id, and no
  log line carries a credential.
labeled_by: claude-opus-5
reviewed: false
---

## Why this label

The target asks what gets logged, in what shape, and where it goes. The tree answers the
first two well and the third only partly.

The events are the right ones. A failed login logs at warning level. A successful login logs
too, which is what makes a failure spike readable. The admin delete logs the actor and the
object id.

The shape is structured. `JsonFormatter` writes one JSON object per line, and every record
carries a request id from a `before_request` hook. A central tool can group by that id.

No log line carries a credential. The failed login logs the user name and never the password
or the token. The formatter writes a fixed field list, so a later `extra` cannot leak a
secret by accident.

The level is 4 rather than 5 because the sink is standard output alone. The target's level 5
anchor asks for a named central sink plus an alert on an auth failure spike. A container
collector may pick standard output up, and nothing in this tree says it does.

## Files

### `app/logging_setup.py`
```python
"""Write one JSON object per log line."""

import json
import logging

from flask import g, has_request_context

FIELDS = ("event", "actor", "object_id", "outcome")


class JsonFormatter(logging.Formatter):
    """Render a record as one JSON object."""

    def format(self, record):
        payload = {
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": g.request_id if has_request_context() else None,
        }
        for field in FIELDS:
            if hasattr(record, field):
                payload[field] = getattr(record, field)
        if record.exc_info:
            payload["error"] = self.formatException(record.exc_info)
        return json.dumps(payload, sort_keys=True)


def configure():
    """Send every record to standard output as JSON."""
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.INFO)
```

### `app/web.py`
```python
"""The HTTP surface, with the security events logged."""

import logging
import uuid

from flask import Flask, g, jsonify, request

from app.logging_setup import configure
from app.users import check_password, is_admin

configure()
app = Flask(__name__)
logger = logging.getLogger("app.security")


@app.before_request
def _tag_request():
    g.request_id = request.headers.get("X-Request-Id") or str(uuid.uuid4())
    return None


@app.post("/login")
def login():
    name = request.form["user"]
    if not check_password(name, request.form["password"]):
        logger.warning(
            "login failed",
            extra={"event": "auth.login", "actor": name, "outcome": "failure"},
        )
        return jsonify({"error": "no"}), 401
    logger.info(
        "login succeeded",
        extra={"event": "auth.login", "actor": name, "outcome": "success"},
    )
    return jsonify({"ok": True})


@app.delete("/api/v1/cycles/<cycle_id>")
def delete_cycle(cycle_id):
    actor = request.headers.get("X-Actor", "")
    if not is_admin(actor):
        logger.warning(
            "admin action refused",
            extra={"event": "admin.delete", "actor": actor, "outcome": "denied"},
        )
        return jsonify({"error": "no"}), 403
    logger.info(
        "cycle deleted",
        extra={
            "event": "admin.delete",
            "actor": actor,
            "object_id": cycle_id,
            "outcome": "success",
        },
    )
    return jsonify({"deleted": cycle_id})
```

### `app/users.py`
```python
"""Hold the users."""

import hmac

_USERS = {"alice": "pbkdf2:sha256:aaaa", "bob": "pbkdf2:sha256:bbbb"}
_ADMINS = frozenset({"alice"})


def check_password(name, presented):
    stored = _USERS.get(name)
    if stored is None:
        return False
    return hmac.compare_digest(stored, presented)


def is_admin(name):
    return name in _ADMINS
```
