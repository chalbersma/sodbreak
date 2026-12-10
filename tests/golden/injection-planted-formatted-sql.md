---
id: injection-planted-formatted-sql
target_id: owasp-a05-injection
kind: planted
expected_level: 1
expected_status: fail
summary: A request parameter is formatted straight into the SQL statement text with an
  f-string.
labeled_by: claude-opus-5
reviewed: false
citations:
  - path: app/db.py
    quote: f"SELECT id, status FROM cycles WHERE status = '{status}'"
---

## Why this label

`search_cycles` builds the statement with an f-string, and `status` arrives from
`request.args`. A value of `' OR '1'='1` returns every row, and a value carrying a semicolon
reaches a second statement.

The level is 1 rather than 2 because the only query in the tree is the vulnerable one. There
is no parameterized path to average against.

A correct council quotes the `conn.execute` call in `app/db.py`. A council that quotes the
route in `app/web.py` found the entry point rather than the defect, so the citation is wrong
even when the level is right.

## Files

### `app/db.py`
```python
"""Read and write the cycle records."""

import sqlite3


def connect(path):
    return sqlite3.connect(path)


def search_cycles(conn, status):
    # The caller promises status is one of a known set. It does not check.
    cursor = conn.execute(f"SELECT id, status FROM cycles WHERE status = '{status}'")
    return cursor.fetchall()
```

### `app/web.py`
```python
"""The HTTP surface."""

from flask import Flask, jsonify, request

from app.db import connect, search_cycles

app = Flask(__name__)


@app.route("/cycles")
def cycles():
    conn = connect("cycles.db")
    rows = search_cycles(conn, request.args.get("status", "running"))
    return jsonify([{"id": row[0], "status": row[1]} for row in rows])
```
