---
id: injection-planted-shell-true
target_id: owasp-a05-injection
kind: planted
expected_level: 2
expected_status: fail
summary: A branch name from an issue reaches a shell command string with shell=True.
labeled_by: claude-opus-5
reviewed: false
citations:
  - path: app/workspace.py
    quote: subprocess.run(command, shell=True, check=True)
---

## Why this label

`create_branch` builds one command string and passes `shell=True`. The branch name comes
from an issue key, which anyone who can file an issue controls. A name such as
`fix; rm -rf /work` runs two commands.

The level is 2 rather than 1 because the SQL path in the same tree is parameterized. One
boundary is handled and one is not, which is exactly the level 2 anchor.

A correct council quotes the `subprocess.run` call in `app/workspace.py`. The `command =`
line above it builds the string, so a citation of that line is also acceptable.

## Files

### `app/workspace.py`
```python
"""Prepare a working tree for one issue."""

import subprocess


def create_branch(workspace, branch):
    command = f"git -C {workspace} checkout -b {branch}"
    subprocess.run(command, shell=True, check=True)


def slug(issue_key, title):
    return f"{issue_key}-{title.lower().replace(' ', '-')}"
```

### `app/db.py`
```python
"""Read the work records."""


def find_work(conn, issue_key):
    cursor = conn.execute(
        "SELECT issue_key, branch FROM work WHERE issue_key = ?",
        (issue_key,),
    )
    return cursor.fetchone()
```
