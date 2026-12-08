---
id: deps-pinned
title: Dependencies are pinned and locked
status: Enforced
description: A lock file records the resolved tree, the build installs from it, and a CI
  step proves the lock matches the manifest.
maturity: 3
tags: [quality, dependencies, reproducibility]
references:
  - https://docs.astral.sh/uv/concepts/projects/sync/
  - https://peps.python.org/pep-0751/
evidence:
  globs: ["pyproject.toml", "uv.lock", "requirements*.txt", "docker/**",
    ".github/workflows/*.yml", ".pre-commit-config.yaml"]
  greps: ["dependencies", "uv.lock", "--frozen", "--locked", "uv lock --check",
    "pip install", "==", "mise.toml"]
  commands: ["uv lock --check"]
rubric:
  1: Dependencies carry no bound and no lock file exists. Two installs can produce two
    different trees.
  2: A lock file exists and nothing uses it. An install resolves fresh every time.
  3: The build installs from the lock file. Nothing checks that the lock matches the
    manifest, so the two can drift.
  4: The build installs frozen from the lock file, a CI step checks the lock against the
    manifest, and the toolchain versions are pinned too.
  5: Level 4 holds across every environment. The container image, the CI runner, and the
    developer machine all resolve the same tree, and an upgrade is one reviewed commit.
---

## Intent

A pinned dependency tree is what makes a test result mean something. Without it a green run
proves that one resolution worked once.

Four pieces complete the control.

1. **A lock file.** It records the exact resolved versions and their hashes.
2. **A frozen install.** `uv sync --frozen` installs the lock file and refuses to resolve. An
   unfrozen install can quietly upgrade.
3. **A drift check.** `uv lock --check` fails when the manifest changed and the lock did not.
   A stale lock is worse than none, because it looks authoritative.
4. **The toolchain too.** The Python version, the uv version, and the OS tools are
   dependencies. mise pins those from one file for a local developer and for a container.

This target is the quality half of [[owasp-a03-supply-chain]]. The split is intent. A03 asks
whether a dependency is known vulnerable. This target asks whether the tree is the same tree
twice.

## Evidence a council should look for

- A lock file, and whether it is tracked in git.
- Every install command, and the flag on each one. Look in the Dockerfile and the CI
  workflow, not only the Makefile.
- A lock drift check, in CI or in a pre-commit hook.
- Whether the toolchain is pinned, and where.
- A base image tag, and whether it is mutable.
- An exact pin where the project depends on a version that changes behavior between minor
  releases.

## How to pick a level

Quote the install command. Its flag decides levels 2 and 3 by itself.

Level 4 needs the drift check as a step that can fail. A developer who remembers to run
`uv lock` is level 3.

Level 5 needs the toolchain and the base image covered too. A perfectly locked Python tree on
a mutable base image is level 4, because the image is part of the tree.
