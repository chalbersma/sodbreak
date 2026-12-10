---
id: owasp-a03-supply-chain
title: Software supply chain failures
status: Enforced
description: Dependencies are pinned, locked, and scanned. The build resolves to the exact
  versions a developer tested.
maturity: 3
edition: "2025"
tags: [security, owasp, dependencies, supply-chain]
references:
  - https://top10.owasp.org/2025/
  - https://top10.owasp.org/2025/A03_2025-Software_Supply_Chain_Failures/
evidence:
  globs: ["pyproject.toml", "uv.lock", "requirements*.txt", ".github/workflows/*.yml",
    ".pre-commit-config.yaml", "docker/**"]
  greps: ["dependencies", "==", ">=", "uv.lock", "--frozen", "pip install", "latest",
    "dependabot", "audit"]
  commands: ["uv lock --check"]
rubric:
  1: Dependencies carry no version bound, and no lock file exists. Two builds can install
    two different trees.
  2: A lock file exists, and the build does not use it. A base image or a tool installs from
    latest.
  3: The build installs from the lock file. No scan runs, so a known vulnerable version can
    sit in the tree for months.
  4: The build is frozen to the lock file, a CI job checks that the lock matches the
    manifest, and a scan reports a known vulnerable dependency.
  5: Level 4 holds, and provenance is recorded. The build emits a dependency inventory, and
    an update is a reviewed change rather than a silent resolution.
---

## Intent

This category replaced "Vulnerable and Outdated Components" in the 2025 edition, and the
widened name matters. The risk is no longer only "a dependency has a known bug". It is "code
you did not write, and did not choose, runs in your process".

Three controls cover most of it.

1. **Pin and lock.** A manifest declares a range. A lock file records the resolved tree. The
   build installs from the lock file, with a flag such as `--frozen`, so no resolution
   happens at build time.
2. **Check the lock.** A lock file that drifts from the manifest is worse than none, because
   it looks authoritative. One CI step catches it.
3. **Scan and inventory.** A scan finds a known vulnerable version. An inventory says what
   shipped, which is what an incident response needs.

Pin the base image too. `python:3.14-slim-trixie` is a moving tag.

## Evidence a council should look for

- Whether a lock file exists and whether the build uses it. Look for `--frozen` or the
  equivalent.
- A CI step that runs the lock check.
- Any install that resolves at build time, including a tool install in a Dockerfile.
- A vulnerability scan, and where its output goes.
- Exact pins where a dependency is known to break between minor versions.

## How to pick a level

Quote the install command from the Dockerfile or the CI workflow. The flag on that line
decides levels 2 and 3 more than the manifest does.

Level 4 needs a scan with a reported result. A scan that runs and whose output nobody reads
is still level 3.

Level 5 needs an inventory artifact the build produces, not a list a person could assemble.
