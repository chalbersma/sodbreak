---
id: lint-shell-shellcheck
title: Make shellcheck lints every tracked script
status: Enforced
description: A make shellcheck target runs shellcheck over every tracked shell script. The
  target fails on a finding, and no script escapes the list.
maturity: 2
tags: [quality, lint, shell, build]
references:
  - https://www.shellcheck.net/wiki/
  - https://github.com/koalaman/shellcheck
evidence:
  globs: ["Makefile", "**/*.sh", "**/*.bash", "scripts/**", ".shellcheckrc",
    ".github/workflows/*.yml", "docker/**"]
  greps: ["shellcheck:", "shellcheck", "#!/bin/sh", "#!/usr/bin/env bash", "set -e",
    "set -euo pipefail", "disable=SC", "git ls-files"]
  commands: []
rubric:
  1: Shell scripts exist and no linter reads them. A typo in a variable name reaches
    production.
  2: Shellcheck runs on some scripts, by hand or through a pre-commit hook. No make target
    calls it, so the coverage is whatever a contributor remembers.
  3: A make shellcheck target exists and it names the scripts by path. A new script does not
    join the list until somebody edits the target.
  4: The make shellcheck target finds every tracked script, such as through git ls-files. It
    fails on a finding, and the pipeline calls it.
  5: Level 4 holds, every script declares a shell with a shebang, every script sets a strict
    mode, and each disable directive names the rule with a reason.
---

## Intent

A shell script fails quietly. An unquoted variable splits on a space, an unset variable
expands to nothing, and a failing command in the middle of a script does not stop it. Each
of those reads as ordinary shell and each one is a defect.

Shellcheck finds that class of defect. It is the shell equivalent of what ruff does for
Python, and [[lint-runner-ruff]] makes the same argument for the other language.

Two properties decide whether the check is real.

1. **It finds every script.** A target that names scripts by path misses the next one
   somebody writes. `git ls-files` with a shell glob, or a `find` over the tree, keeps the
   list current with no edit.
2. **It fails on a finding.** Shellcheck exits non-zero on a finding. A recipe that pipes
   the output, or that ends in `|| true`, throws that away.

A project with no shell script scores `EXEMPT` rather than low. A Python project that shells
out to nothing has nothing to lint, and that is a correct answer. See
[[build-make-targets]] for why the check is a `make` target at all.

## Evidence a council should look for

- Every tracked file with a shell extension, and every file with a shell shebang and no
  extension.
- A `shellcheck` target in the `Makefile`, and how it builds its file list.
- Whether the list comes from a path literal or from a command such as `git ls-files`.
- `|| true`, a leading `-`, or a pipe in the recipe.
- A `.shellcheckrc`, and the rules it disables globally.
- A `# shellcheck disable=SC####` directive, and whether a reason sits beside it.
- `set -euo pipefail`, or `set -e` at minimum, at the head of each script.

## How to pick a level

Count the tracked scripts first. A repository with no script scores `EXEMPT`, and the
rationale says so. Do not score it low.

Then compare the script count against what the target reads. A path literal list caps the
level at 3, and the rationale names the script the list misses.

Level 5 reads each script's head. A missing shebang or a missing strict mode is evidence
against it. Quote the first line of one script that lacks either.
