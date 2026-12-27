---
id: coverage-gate
title: Make coverage enforces a floor
status: Enforced
description: A make coverage target measures coverage and fails below a declared floor. The
  floor sits in configuration, and the pipeline reads the same number.
maturity: 3
tags: [quality, testing, coverage, build]
references:
  - https://coverage.readthedocs.io/
  - https://pytest-cov.readthedocs.io/
evidence:
  globs: ["Makefile", "pyproject.toml", ".coveragerc", "setup.cfg",
    ".github/workflows/*.yml"]
  greps: ["coverage:", "--cov", "cov-fail-under", "fail_under", "[tool.coverage",
    "omit", "exclude_lines", "pragma: no cover", "|| true"]
  commands: []
rubric:
  1: No coverage measurement exists. Nobody knows which lines the suite reaches.
  2: Coverage is measured on request and reported to a terminal. No make target runs it, and
    no number is recorded.
  3: A make coverage target measures coverage and prints a number. It enforces no floor, so
    the number can fall with no signal.
  4: The make coverage target enforces a declared floor and exits non-zero below it. The
    floor sits in configuration, and the pipeline calls the target.
  5: Level 4 holds, the omit list names only generated or vendored code, each pragma carries
    a reason, and a branch coverage measurement runs rather than a line measurement alone.
---

## Intent

This target asks about the mechanism. [[test-coverage-high]] asks about the outcome.

The split matters, and a reviewer should read both in one pass rather than treat them as a
duplicate. `test-coverage-high` at maturity 2 asks whether the suite reaches the code and
whether each test asserts something. `coverage-gate` at maturity 3 asks a narrower and more
objective question: does a `make coverage` target exist, and does it fail below a number?

The narrower question is the one a council can answer from the files alone. A floor is a
line in `pyproject.toml`. A council reads it, and two councils agree.

Three properties decide the score.

1. **A floor exists and the target enforces it.** `--cov-fail-under=85` is the whole
   mechanism. Without it the number is a report, and a report does not stop a regression.
2. **The floor lives in configuration.** A number in the recipe and a number in the pipeline
   drift apart. One place keeps them equal.
3. **The omit list is honest.** A project can reach any floor by omitting the untested code.
   So the omit list is part of the measurement, not a footnote to it.

sodbreak reads the exit status of this target. A recipe ending in `|| true` reports a pass
for a failing gate, which is worse than no gate.

## Evidence a council should look for

- A `coverage` target in the `Makefile`, and the exact recipe.
- `--cov-fail-under` or a `fail_under` key, and the number it holds.
- Whether the floor appears once or in several places.
- A `[tool.coverage.run]` table, and its `omit` list.
- `# pragma: no cover` comments, and whether a reason sits beside each one.
- `branch = true`, which turns on branch measurement.
- Whether the pipeline calls the target or repeats its command.

## How to pick a level

Find the floor. No floor caps the level at 3, whatever the measured percentage is. A high
number with no floor is still level 3, and the rationale says why.

Levels 4 and 5 differ on the omit list and the pragmas. Read the omit list entry by entry.
An entry naming a real source directory is evidence against level 5, so quote it and give
the floor the omission buys.

Branch coverage is the last requirement for level 5. Read the `[tool.coverage.run]` table
and say whether `branch` is set.
