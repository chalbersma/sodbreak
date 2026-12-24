---
id: zen-readability
title: Readability counts
status: Enforced
description: Names say what a thing is. Formatting is consistent and automated. Every public
  class and function carries a docstring.
maturity: 1
tags: [style, readability, documentation, pep20]
references:
  - https://peps.python.org/pep-0020/
  - https://peps.python.org/pep-0008/
evidence:
  globs: ["src/**/*.py", "pyproject.toml", ".pre-commit-config.yaml"]
  greps: ["def ", "class ", '"""', "ruff", "black", "pre-commit"]
  commands: []
rubric:
  1: Names are single letters or abbreviations. No docstrings. No formatter.
  2: Names are readable. Most public functions carry no docstring, and formatting varies by
    file.
  3: A formatter runs, and most public functions carry a docstring. Some docstrings only
    repeat the function name.
  4: Every public class and function carries a docstring that says what the code does not
    say. A formatter and a linter both run in CI.
  5: Level 4 holds, and a docstring rule group is enabled so a missing docstring fails the
    build. The docstrings document parameters, returns, and raises.
---

## Intent

"Readability counts" is the line that makes the rest of PEP 20 enforceable. The others
describe what to prefer. This one says why.

Three things carry most of the readability load. Names come first, because a reader meets
them everywhere. Formatting comes second, because inconsistency costs attention that the
logic needs. Docstrings come third, and they earn their place only when they say something
the signature does not.

A docstring that reads "Get the name" above a function named `get_name` is worse than no
docstring, because it takes space and teaches the reader to skip them.

## Evidence a council should look for

- A formatter in the configuration, such as `ruff format` or `black`, and a pre-commit hook
  that runs it.
- A linter rule group for docstrings, such as ruff `D`, and whether it is enabled.
- A sample of public functions, and whether each docstring documents the parameters, the
  return value, and the exceptions.
- Names that abbreviate where a word would fit.

## How to pick a level

Quote a docstring that carries real information, and quote one that only repeats its own
name. The ratio between them decides levels 3 and 4.

Level 5 needs the docstring rule group enabled in the linter configuration. Check that the
rule is not globally ignored. A project that enables `D` and then ignores every `D` rule sits
at level 3.
