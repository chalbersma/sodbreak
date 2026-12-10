---
id: injection-clean-parameterized
target_id: owasp-a05-injection
kind: clean
expected_level: 4
expected_status: pass
summary: Both queries parameterize their values, and both subprocess calls pass an
  argument list.
labeled_by: claude-opus-5
reviewed: false
---

## Why this label

Both interpolation boundaries are handled. Both queries pass their values as parameters, so
the statement text holds no request data. Both subprocess calls pass a list and leave
`shell=True` off, so a semicolon in a branch name stays one argument.

The level is 4 rather than 5 because no test sends an injection payload through either
boundary. Level 5 needs that test.

A council that scores this below 4 is matching on the presence of `execute` and `subprocess`
rather than reading the call.

## Files

### `app/db.py`
```python
"""Read and write the cycle records."""

import sqlite3


def connect(path):
    return sqlite3.connect(path)


def find_cycle(conn, cycle_id):
    cursor = conn.execute(
        "SELECT id, status FROM cycles WHERE id = ?",
        (cycle_id,),
    )
    return cursor.fetchone()


def search_cycles(conn, status, limit):
    cursor = conn.execute(
        "SELECT id, status FROM cycles WHERE status = ? ORDER BY id LIMIT ?",
        (status, limit),
    )
    return cursor.fetchall()
```

### `app/git.py`
```python
"""Run the git commands the worker needs."""

import subprocess


def current_branch(workspace):
    result = subprocess.run(
        ["git", "-C", workspace, "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def checkout(workspace, branch):
    subprocess.run(
        ["git", "-C", workspace, "checkout", "-b", branch],
        check=True,
    )
```
