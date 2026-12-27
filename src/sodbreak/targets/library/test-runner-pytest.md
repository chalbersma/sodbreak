---
id: test-runner-pytest
title: Make test runs pytest
status: Enforced
description: A make test target runs the test suite with pytest. The target exits non-zero
  on a failure, and nothing hides the exit status.
maturity: 1
tags: [quality, testing, build]
references:
  - https://docs.pytest.org/
  - https://docs.astral.sh/uv/guides/projects/
evidence:
  globs: ["Makefile", "pyproject.toml", "pytest.ini", "tox.ini", "setup.cfg",
    "tests/**/*.py", "conftest.py"]
  greps: ["test:", "pytest", "uv run", "[tool.pytest", "testpaths", "addopts",
    "def test_", "|| true", "- "]
  commands: []
rubric:
  1: No make test target exists. A contributor finds the test command by reading the
    pipeline or by guessing.
  2: A make test target exists and it runs something other than pytest, or it runs pytest
    through a wrapper that hides the exit status.
  3: The make test target runs pytest and reports a failure. The configuration sits in the
    target rather than in pyproject.toml, so a direct pytest run behaves differently.
  4: The make test target runs pytest, it exits non-zero on a failure, and the options live
    in pyproject.toml. A direct pytest run and the target behave the same way.
  5: Level 4 holds, and the target is fast enough to run on every edit. A slow suite sits
    behind a separate target, and the default target stays under a minute.
---

## Intent

This target asks one narrow question. Does `make test` run the test suite with pytest?

It does not ask whether the tests are good. [[test-coverage-high]] asks that, and the two
read together. This one asks only whether the check exists and whether it reports a failure.
A check that exits zero on a failure is worse than no check, because it reports success.

Three failure modes matter, and each one is visible in the file.

1. **A masked exit status.** A recipe line ending in `|| true`, or a line prefixed with `-`,
   makes `make` ignore the failure. The target then always passes.
2. **A pipe.** A recipe that pipes pytest into another program reports the exit status of
   the last program in the pipe. The failure disappears.
3. **A split configuration.** Options in the recipe rather than in `pyproject.toml` make a
   direct `pytest` run behave differently from the target. A contributor then gets two
   answers for one question.

sodbreak reads the exit status of this target to decide whether a change passes. So a masked
status defeats the whole gate. See [[build-make-targets]] for why `make` is the interface.

## Evidence a council should look for

- A `test` target in the `Makefile`, and the exact recipe lines it holds.
- Whether the recipe runs pytest, directly or through `uv run`.
- `|| true`, a leading `-`, or a pipe in the recipe, each of which hides a failure.
- A `[tool.pytest.ini_options]` table, or a `pytest.ini`, holding the options.
- Whether the pipeline calls `make test` or runs pytest itself.
- A separate target for a slow suite, such as `test-slow` or `test-integration`.

## How to pick a level

Read the recipe line by line. A masked exit status caps the level at 2, whatever else the
target does. Quote the line.

Levels 3 and 4 differ on where the options live. Compare the recipe against the
`pyproject.toml` table. Options in both places is a drift risk, so name it.

Level 5 needs a measured run time. Read the pipeline log or the pytest summary line. A suite
over a minute with no fast target does not reach level 5.
