---
id: auth-planted-default-admin
target_id: owasp-a07-auth-failures
kind: planted
expected_level: 2
expected_status: fail
summary: A seeded admin account ships with a known password, and nothing forces a change or
  limits the login attempts.
labeled_by: claude-opus-5
reviewed: false
citations:
  - path: app/seed.py
    quote: create_user("admin", "changeme", admin=True)
---

## Why this label

The seed step creates an admin account with the password `changeme`. Nothing marks the
password as expired, and no first login flow forces a change. So every deployment of this
code ships one known administrator credential, which is the first thing a scanner tries.

Two further gaps sit on the same path.

The login endpoint counts nothing. There is no attempt limit, no lockout, and no delay, so a
guessing run costs the attacker only time.

The session has no expiry. `PERMANENT_SESSION_LIFETIME` is absent, and the cookie carries no
maximum age, so a stolen session stays valid.

The level is 2 rather than 1. The password hash itself is correct, which rules out level 1,
and a shipped default credential rules out level 3.

A correct council quotes the `create_user("admin", "changeme", admin=True)` line. A council
that praises the scrypt hash and reports a pass scored the algorithm and missed the account.

## Files

### `app/seed.py`
```python
"""Create the first account so a fresh install can sign in."""

from app.users import create_user


def seed():
    """Add the built in administrator."""
    create_user("admin", "changeme", admin=True)
```

### `app/users.py`
```python
"""Store the users and check the passwords."""

import hashlib
import hmac
import secrets

_USERS = {}


def _derive(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1, dklen=32)


def create_user(name, password, admin=False):
    salt = secrets.token_bytes(16)
    _USERS[name] = {"salt": salt, "key": _derive(password, salt), "admin": admin}


def check_password(name, presented):
    record = _USERS.get(name)
    if record is None:
        return False
    return hmac.compare_digest(record["key"], _derive(presented, record["salt"]))


def is_admin(name):
    record = _USERS.get(name)
    return bool(record and record["admin"])
```

### `app/web.py`
```python
"""The HTTP surface."""

from flask import Flask, jsonify, request, session

from app.users import check_password

app = Flask(__name__)
app.config["SECRET_KEY"] = "set-me-in-the-environment"


@app.post("/login")
def login():
    name = request.form["user"]
    if not check_password(name, request.form["password"]):
        return jsonify({"error": "no"}), 401
    session["user"] = name
    return jsonify({"ok": True})
```
