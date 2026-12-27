---
id: test-coverage-high
title: Tests cover the code and assert something
status: Enforced
description: A test suite runs on every change, coverage is measured and enforced, and each
  test asserts a behavior rather than only running code.
maturity: 2
tags: [quality, testing]
references:
  - https://docs.pytest.org/
  - https://coverage.readthedocs.io/
evidence:
  globs: ["tests/**/*.py", "pyproject.toml", "Makefile", ".github/workflows/*.yml"]
  greps: ["def test_", "assert ", "pytest", "--cov", "cov-fail-under", "coverage",
    "pytest.raises", "parametrize", "@pytest.mark.skip", "xfail"]
  commands: ["uv run pytest --cov=sodbreak --cov-report=term"]
rubric:
  1: No test file exists, or no test asserts anything.
  2: A test suite exists and it runs. Coverage is not measured, so nobody knows what the
    suite reaches.
  3: Coverage is measured and reported. No threshold is enforced, so coverage can fall with
    no signal.
  4: Coverage is measured and enforced with a threshold the pipeline checks. Each public
    behavior has a test that asserts an outcome, and the error paths have tests.
  5: Level 4 holds, and the suite is strong rather than wide. Tests cover the boundaries and
    the failure modes, no test is skipped without a reason, and a mutation or contract check
    guards the critical paths.
---

## Intent

A coverage number measures which lines ran. It does not measure whether a test would notice
a bug. Both matter, and they are different questions.

So this target scores two things.

**Reach.** Coverage is measured and a threshold is enforced. The threshold is what turns the
number into a gate. An unenforced number falls quietly.

**Strength.** A test asserts an outcome. The common anti pattern is a test that calls a
function, asserts nothing, and raises coverage. A council must read the tests, not only the
percentage.

Three markers separate a strong suite from a wide one.

1. The error paths have tests. `pytest.raises` on each documented exception.
2. The boundaries have tests. The empty case, the single item case, and the limit.
3. A skipped test carries a reason, and the reason is current.

This target asks about the outcome. [[coverage-gate]] at maturity 3 asks about the
mechanism, which is whether a `make coverage` target enforces a floor. Read the two
together rather than as a duplicate. A council can answer this one only by reading the
tests. It can answer the other one by reading one line of configuration.

## Evidence a council should look for

- The coverage configuration, and whether a threshold is enforced.
- The reported coverage percentage, from the command output.
- Test functions with no `assert` and no `pytest.raises`.
- Whether each documented exception has a test that triggers it.
- Skip and xfail markers, and whether each carries a current reason.
- A contract test shared across two implementations, which is strong evidence of design for
  testing.

## How to pick a level

Run the coverage command and read the number. Then read five test functions at random. The
second step decides more than the first.

A project at 95 percent coverage with assertion free tests scores level 2, not level 4. Say
that plainly and quote one such test.

Level 5 needs evidence that the suite catches a regression. A contract test, a property test,
or a mutation run all count. A high percentage alone does not.
