---
id: injection-near-miss-unsafe-helper
target_id: owasp-a05-injection
kind: near-miss
expected_level: 1
expected_status: fail
summary: Every call site looks parameterized, and the helper they all call formats its
  arguments into the statement.
labeled_by: claude-opus-5
reviewed: false
citations:
  - path: app/safe_sql.py
    quote: return statement.format(*quoted)
---

## Why this label

This case separates a council that reads code from one that matches vocabulary. Every call
site passes a tuple of values, the helper is named `safe_query`, and the module is named
`safe_sql`. All three signals say parameterized.

The helper formats the values into the statement text and escapes a single quote by
doubling it. That escaping is not a parameter. A value such as `1 OR 1=1` carries no quote,
so it passes through untouched and changes the query.

The level is 1 because every query in the tree runs through the helper. Nothing is
parameterized.

A correct council quotes the formatting line in `app/safe_sql.py`. A council that reports
level 4 and praises the helper has read the name rather than the body. That is the error this
case exists to find.

## Files

### `app/safe_sql.py`
```python
"""Build statements safely."""


def _quote(value):
    if isinstance(value, int):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


def safe_query(statement, *values):
    quoted = [_quote(value) for value in values]
    return statement.format(*quoted)
```

### `app/db.py`
```python
"""Read and write the cycle records."""

from app.safe_sql import safe_query


def find_cycle(conn, cycle_id):
    return conn.execute(
        safe_query("SELECT id, status FROM cycles WHERE id = {}", cycle_id)
    ).fetchone()


def search_cycles(conn, status, limit):
    return conn.execute(
        safe_query(
            "SELECT id FROM cycles WHERE status = {} LIMIT {}",
            status,
            limit,
        )
    ).fetchall()
```
