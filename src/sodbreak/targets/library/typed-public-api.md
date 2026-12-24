---
id: typed-public-api
title: The public API carries type hints
status: Enforced
description: Every public function and method annotates its parameters and its return.
  Domain data lives in validated models rather than in bare dictionaries.
maturity: 4
tags: [quality, typing, correctness]
references:
  - https://peps.python.org/pep-0484/
  - https://docs.pydantic.dev/
evidence:
  globs: ["src/**/*.py", "pyproject.toml"]
  greps: ["def ", "-> ", "Any", "Protocol", "BaseModel", "TYPE_CHECKING",
    "from __future__ import annotations", "type: ignore", "dict[str, Any]"]
  commands: []
rubric:
  1: No type hints exist. A caller reads the body to learn what a function takes.
  2: Some functions carry hints. The annotations are partial, so a tool cannot check a call.
  3: Most public functions annotate their parameters and returns. Domain data moves as bare
    dictionaries, so a typo in a key fails at use rather than at parse.
  4: Every public function and method annotates its parameters and its return. Domain data
    lives in validated models, and a seam between components is a Protocol.
  5: Level 4 holds, and a type checker enforces it in CI. An escape hatch such as Any or a
    type ignore carries a written reason, and the count does not grow.
---

## Intent

Type hints do two different jobs, and the second is the one that pays.

The first job is documentation. An annotated signature says what a function takes without a
read of the body.

The second job is validation at a boundary. A bare `dict[str, Any]` crossing between
components defers every error to the point of use, which is usually far from the cause. A
validated model fails at the parse, with the field name in the message. That is why this
target names models rather than only annotations.

Two patterns earn specific credit.

1. **A Protocol at a seam.** A seam declared as a Protocol can take a second implementation
   and a test double with no inheritance. It also makes a contract test possible, which is
   what [[test-coverage-high]] rewards at its top level.
2. **`TYPE_CHECKING` imports.** A type only import costs nothing at runtime, so a rich
   annotation does not slow the start.

## Evidence a council should look for

- Public functions and methods with a missing parameter or return annotation.
- `dict[str, Any]` or a bare `dict` used as a domain type across a component boundary.
- Validated models at the input boundaries, such as a file parse or an HTTP body.
- A Protocol at each pluggable seam, such as a storage backend or an executor.
- `Any` and `type: ignore`, and whether each one carries a reason.
- A type checker in the configuration and in CI.

## How to pick a level

Count the public callables and count the complete annotations. That ratio decides levels 2
and 3.

The step to level 4 needs models, not only annotations. A fully annotated codebase that
passes `dict[str, Any]` between modules is level 3. Quote one such signature.

Level 5 needs a checker that can fail the build. Annotations nobody checks drift, so an
unchecked codebase caps at level 4.
