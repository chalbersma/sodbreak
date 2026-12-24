---
id: ci-green
title: Continuous integration passes
status: Enforced
description: A pipeline runs the lint check, the tests, and the docs build on every change.
  A failing pipeline blocks a merge.
maturity: 2
tags: [quality, ci, process]
references:
  - https://docs.github.com/actions
  - https://support.atlassian.com/bitbucket-cloud/docs/get-started-with-bitbucket-pipelines/
evidence:
  globs: [".github/workflows/*.yml", ".github/workflows/*.yaml",
    "bitbucket-pipelines.yml", "Makefile", ".pre-commit-config.yaml"]
  greps: ["runs-on", "uv sync", "make lint", "make test", "make docs", "pytest",
    "ruff", "needs:", "if:"]
  commands: []
rubric:
  1: No pipeline configuration exists. A change reaches the default branch unchecked.
  2: A pipeline exists and it runs one step, such as a lint check. The tests do not run in
    CI.
  3: The pipeline runs the lint check and the tests. It does not block a merge, so a red
    build can land.
  4: The pipeline runs the lint check, the tests, and the docs build on every change. A
    failing run blocks the merge, and the run is reproducible from the lock file.
  5: Level 4 holds on every supported forge. The pipeline is pinned by digest, its cache is
    keyed on the lock file, and the status is visible on the pull request.
---

## Intent

Continuous integration is the mechanism that makes every other target real. A standard
nobody checks is a document. A standard the pipeline checks is a gate.

Four properties matter.

1. **Coverage.** The pipeline runs what a developer runs locally. One `make` target per
   check keeps the two paths identical.
2. **Blocking.** A red run stops the merge. A pipeline that only reports is advice.
3. **Reproducibility.** The run installs from the lock file with a frozen flag. A pipeline
   that resolves dependencies can go red from an upstream release with no local change.
4. **Both forges, where both are supported.** sodbreak must run against GitHub and
   Bitbucket, so one pipeline covers half the requirement.

This target depends on [[deps-pinned]] for the third property, and it gates
[[test-coverage-high]] and [[docs-build-clean]], because both of those are claims the
pipeline verifies.

## Evidence a council should look for

- Every pipeline configuration file, and which commands each one runs.
- Whether the test command runs in CI, rather than only in a local Makefile target.
- Whether the docs build runs, and whether it treats a warning as an error.
- A branch protection rule or a required check, which is what makes a run blocking.
- The install step, and whether it uses the lock file.
- Action and image references, and whether they pin a digest.

## How to pick a level

Read the pipeline file and list the commands. The gap between that list and the Makefile
targets decides levels 2 and 3.

Blocking is hard to see from the repository alone. A required status check lives in forge
configuration rather than in a file. Say so rather than guessing. A documented branch
protection setting counts, and an unstated one means the council reports the uncertainty.

Level 5 needs a pipeline per supported forge. Name the missing one.
