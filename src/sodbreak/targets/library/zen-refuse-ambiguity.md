---
id: zen-refuse-ambiguity
title: Refuse the temptation to guess
status: Enforced
description: Code validates its input and refuses what it cannot interpret. It never guesses
  a default for a value that changes the outcome.
maturity: 2
tags: [style, correctness, pep20]
references:
  - https://peps.python.org/pep-0020/
evidence:
  globs: ["src/**/*.py", "src/**/config*.py", "src/**/cli/*.py"]
  greps: ["or ", ".get(", "try:", "default", "validate", "raise ValueError", "pydantic"]
  commands: []
rubric:
  1: Input reaches the logic unchecked. A bad value produces a wrong answer rather than an
    error.
  2: Some input is checked. A missing value silently becomes an empty string or a zero,
    which the logic then treats as real.
  3: Input is validated at most boundaries. A few paths still fall back to a guessed
    default.
  4: Every boundary validates its input and raises on a value it cannot interpret. A default
    exists only where any value is as correct as another.
  5: Level 4 holds, and a validation library enforces it at the type level. The error message
    names the field and says what a valid value looks like.
---

## Intent

"In the face of ambiguity, refuse the temptation to guess" is the line that separates a clear
failure from a wrong answer. A guess produces a result, and a result gets used.

The usual guesses are small and look harmless.

- `value = config.get("timeout") or 30`, which turns an explicit zero into thirty.
- `int(text) if text else 0`, which treats a missing value as a real zero.
- A `try`/`except` around a parse that falls back to a default.

Each one converts "I do not know" into a number the rest of the code trusts.

A default is fine when every value is equally correct, such as a page size. A default is a
guess when the value changes the outcome, such as a budget ceiling or a project id.

## Evidence a council should look for

- A boundary that reads external input: a configuration file, an environment variable, an
  HTTP request, or a command line argument.
- `or` used to supply a fallback where zero or an empty string is a meaningful value.
- A validation library, such as pydantic, and whether the boundary uses it.
- An error message that names the bad field and says what a valid value looks like.

## How to pick a level

Quote the boundary and the line that validates it, or the line that guesses. Judge the
boundaries, not the inner functions. An inner function may trust its caller.

Level 5 needs the validation in the type, such as a pydantic model with a constrained field,
rather than a hand written `if` at the top of a function.
