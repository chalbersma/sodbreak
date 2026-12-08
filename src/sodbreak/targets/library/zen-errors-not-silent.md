---
id: zen-errors-not-silent
title: Errors never pass silently
status: Enforced
description: Code raises or logs on failure. It never swallows an exception, and it never
  returns a default that hides a real error.
maturity: 2
tags: [style, correctness, reliability, pep20]
references:
  - https://peps.python.org/pep-0020/
evidence:
  globs: ["src/**/*.py"]
  greps: ["except", "pass", "logger", "logging", "raise", "return None", "# noqa"]
  commands: []
rubric:
  1: Several except blocks hold only pass. A failure leaves no trace at all.
  2: Failures are caught and dropped with no log line. A caller cannot tell success from
    failure.
  3: Most failures reach a log. Some except blocks still return a default that a caller
    reads as success.
  4: Every caught exception is logged or re-raised, and it carries the original as its
    cause. A caught error never returns a value that looks like success.
  5: Level 4 holds, and the test suite covers the failure paths. A test asserts that the
    error surfaces rather than that the happy path works.
---

## Intent

"Errors should never pass silently" is the line with the clearest failure mode. A swallowed
exception turns a loud bug into a quiet wrong answer, and a quiet wrong answer costs far
more to find.

Two shapes cause the damage.

1. `except Exception: pass`, which drops the error with no record.
2. A handler that returns a default, so the caller reads a failure as an empty result.

The fix for both is the same. Raise, or log and re-raise, and chain the original with
`raise ... from exc` so the traceback keeps the cause.

PEP 20 adds "unless explicitly silenced", which is the escape hatch. A silenced error needs a
comment saying which error and why.

## Evidence a council should look for

- An `except` block whose body is only `pass` or `continue`.
- A handler that returns `None`, an empty list, or a zero where the caller cannot tell that
  from a real result.
- Whether `raise ... from` appears, so a wrapped error keeps its cause.
- Tests that assert an error surfaces, not only that the happy path works.

## How to pick a level

Quote each swallowed exception you find, with its file and line. One swallowed error in a
hot path matters more than three in a cleanup routine, so say which it is.

Level 5 needs a test that proves the error surfaces. Code review cannot show that a handler
behaves, and a test can.

This target overlaps `owasp-a10-exceptional-conditions`, which scores the same habit for its
security consequences at a higher maturity. Score this one on the code style alone.
