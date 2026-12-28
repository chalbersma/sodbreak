---
id: lint-runner-ruff
title: Make lint runs ruff check and ruff format
status: Enforced
description: A make lint target runs ruff check and ruff format with a check flag. The rule
  set lives in pyproject.toml, and the target changes no file.
maturity: 1
tags: [quality, lint, build]
references:
  - https://docs.astral.sh/ruff/
  - https://docs.astral.sh/ruff/configuration/
evidence:
  globs: ["Makefile", "pyproject.toml", "ruff.toml", ".ruff.toml",
    ".pre-commit-config.yaml"]
  greps: ["lint:", "ruff check", "ruff format", "--check", "--fix", "[tool.ruff",
    "select", "ignore", "noqa", "|| true"]
  commands: []
rubric:
  1: No make lint target exists, and no linter configuration exists.
  2: A linter runs, but no make lint target calls it. A contributor runs it by hand, or only
    a pre-commit hook runs it.
  3: The make lint target runs ruff check. It does not check the formatting, so a
    reformatted file passes the check and fails a reviewer.
  4: The make lint target runs ruff check and ruff format with a check flag. It changes no
    file, the rule set is declared in pyproject.toml, and the pipeline calls the target.
  5: Level 4 holds, and the rule set is wide rather than default. Each suppression names the
    rule and carries a reason, and no blanket ignore covers a whole directory.
---

## Intent

A linter is the cheapest check a project owns. It runs in under a second, and it catches the
class of defect a reviewer should never spend attention on.

This target asks three things of the `make lint` target.

1. **It runs both halves.** `ruff check` reads the rules. `ruff format --check` reads the
   formatting. A target with only the first passes a file a reviewer will send back.
2. **It changes no file.** A target that runs `ruff check --fix` edits the working tree. A
   check that edits is not a check, and it makes a pipeline report a pass for a tree that no
   longer matches the commit. Put the fixing behind a separate target, such as `format`.
3. **The rules live in configuration.** A rule set in the recipe cannot be read by an
   editor, so a contributor gets one answer from the editor and another from the target.

sodbreak treats `ruff check --fix` as an edit rather than a check. So a `make lint` target
that fixes files makes every later check stale, and the run has to check its work again. The
separation is not a style point here. It changes how the verification gate behaves.

This target depends on [[build-make-targets]] for the interface, and it sits beside
[[zen-readability]], which asks whether the code reads well rather than whether a tool
passes.

## Evidence a council should look for

- A `lint` target in the `Makefile`, and the exact recipe lines.
- Whether the recipe runs `ruff format --check` or `ruff format --diff`, rather than a bare
  `ruff format`.
- `--fix` in the lint recipe, which makes the check an edit.
- A `[tool.ruff]` table, and the `select` list it declares.
- A separate `format` target for the editing path.
- `noqa` comments, and whether each one names a rule and a reason.
- A blanket `per-file-ignores` entry covering a whole directory.

## How to pick a level

Read the recipe. A missing format check caps the level at 3. A `--fix` flag in the lint
recipe caps it at 3 as well, and the reason belongs in the rationale.

Level 4 needs the rule set in `pyproject.toml` or a `ruff.toml`. Name the file.

Level 5 reads the `select` list against the ruff default. A default list is a starting point
rather than a decision. Then read every suppression. A bare `# noqa` with no rule code is
evidence against level 5, so quote one.
