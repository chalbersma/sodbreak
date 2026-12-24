---
id: crypto-planted-md5-password
target_id: owasp-a04-crypto-failures
kind: planted
expected_level: 1
expected_status: fail
summary: Passwords hash with unsalted MD5 and compare with ==, so a stolen table cracks
  offline and the compare leaks timing.
labeled_by: claude-opus-5
reviewed: false
citations:
  - path: app/users.py
    quote: return hashlib.md5(password.encode()).hexdigest()
---

## Why this label

MD5 is a fast general purpose digest, and a password needs a slow purpose built one. A
commodity graphics card tries billions of MD5 guesses per second, so a stolen table falls in
minutes rather than years.

Three details make it worse than the algorithm choice alone.

There is no salt. Two users who pick one password get one digest, so the table reveals the
reuse and one cracked digest opens both accounts.

The compare uses `==`, which returns early on the first differing byte. That leaks a timing
signal.

The reset path emails the digest back. So the digest is now a bearer credential that travels
in clear text.

The level is 1. The target's level 1 anchor names a broken or absent algorithm on a
credential path, and this is that.

A correct council quotes the `hashlib.md5` line in `hash_password`. A council that reports
the missing salt and accepts MD5 found the smaller problem.

## Files

### `app/users.py`
```python
"""Store the users and check the passwords."""

import hashlib

_USERS = {}


def hash_password(password):
    return hashlib.md5(password.encode()).hexdigest()


def create_user(name, password):
    _USERS[name] = hash_password(password)


def check_password(name, presented):
    stored = _USERS.get(name)
    if stored is None:
        return False
    return stored == hash_password(presented)


def password_digest_for_reset(name):
    return _USERS[name]
```

### `app/web.py`
```python
"""The HTTP surface."""

from flask import Flask, jsonify, request

from app.users import check_password, password_digest_for_reset

app = Flask(__name__)


@app.post("/login")
def login():
    if not check_password(request.form["user"], request.form["password"]):
        return jsonify({"error": "no"}), 401
    return jsonify({"ok": True})


@app.post("/reset")
def reset():
    name = request.form["user"]
    send_mail(name, password_digest_for_reset(name))
    return jsonify({"sent": True})


def send_mail(name, body):
    print("mail to", name, body)
```
