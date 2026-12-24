---
id: typing-clean-models-and-protocol
target_id: typed-public-api
kind: clean
expected_level: 4
expected_status: pass
summary: Every public function carries a full annotation, the seam is a Protocol, and the
  Makefile runs a type checker in strict mode.
labeled_by: claude-opus-5
reviewed: false
---

## Why this label

The target asks three questions of a public API, and the tree answers all three.

Every public callable carries a parameter annotation and a return annotation. No signature
falls back to an implicit `Any`. The two functions that can fail return a union with `None`
rather than raising an undeclared type.

The seam is a `Protocol` with annotated methods, so a caller sees the contract rather than a
concrete class. `runtime_checkable` is absent on purpose, because nothing performs an
`isinstance` check against it.

A type checker runs as part of the build. `make check` calls mypy with `--strict`, and the
configuration names the package rather than a loose path.

The level is 4 rather than 5 because the annotations stop at the public surface. The private
helper `_row` is annotated too, and the target's level 5 anchor asks for a checker in CI on
every push. The Makefile has the target, and no workflow file calls it.

## Files

### `app/store.py`
```python
"""Read and write cycle records."""

from __future__ import annotations

from typing import Protocol

from pydantic import BaseModel


class Cycle(BaseModel):
    """One pass of the loop."""

    id: str
    status: str
    score: int


class CycleStore(Protocol):
    """The seam every backend implements."""

    def get(self, cycle_id: str) -> Cycle | None:
        """Return one cycle, or ``None`` when no cycle carries the id."""
        ...

    def put(self, cycle: Cycle) -> None:
        """Write one cycle."""
        ...

    def list_by_status(self, status: str, limit: int = 50) -> list[Cycle]:
        """Return the cycles in one status, newest first."""
        ...


class MemoryCycleStore:
    """Hold the cycles in a dictionary."""

    def __init__(self) -> None:
        self._rows: dict[str, Cycle] = {}

    def get(self, cycle_id: str) -> Cycle | None:
        return self._rows.get(cycle_id)

    def put(self, cycle: Cycle) -> None:
        self._rows[cycle.id] = cycle

    def list_by_status(self, status: str, limit: int = 50) -> list[Cycle]:
        found = [row for row in self._rows.values() if row.status == status]
        return found[:limit]

    def _row(self, cycle_id: str) -> dict[str, object]:
        cycle = self._rows[cycle_id]
        return cycle.model_dump()
```

### `pyproject.toml`
```toml
[project]
name = "app"
version = "0.1.0"
requires-python = ">=3.12"

[tool.mypy]
strict = true
packages = ["app"]
```

### `Makefile`
```make
.PHONY: check test

check:
	uv run mypy --strict -p app

test:
	uv run pytest
```
