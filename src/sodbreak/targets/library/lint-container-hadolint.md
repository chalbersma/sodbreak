---
id: lint-container-hadolint
title: Make docker-lint checks every Dockerfile
status: Enforced
description: A make docker-lint target runs hadolint over every Dockerfile. It fails on a
  finding, and every base image carries a pinned tag.
maturity: 6
tags: [quality, lint, container, docker, build]
references:
  - https://github.com/hadolint/hadolint
  - https://docs.docker.com/build/building/best-practices/
evidence:
  globs: ["Makefile", "**/Dockerfile", "**/Dockerfile.*", "docker/**",
    ".hadolint.yaml", ".github/workflows/*.yml"]
  greps: ["docker-lint:", "hadolint", "FROM ", "RUN ", "USER ", "apt-get",
    "--no-install-recommends", "latest", "ignored:", "|| true"]
  commands: []
rubric:
  1: A Dockerfile exists and no linter reads it. The image carries a cache layer, a root
    user, and an unpinned base.
  2: Hadolint runs by hand, or a reviewer reads the Dockerfile. No make target calls a
    linter.
  3: A make docker-lint target exists and it reads one Dockerfile. A second Dockerfile, such
    as a docs stage or a test image, goes unchecked.
  4: The make docker-lint target finds every tracked Dockerfile, it fails on a finding, and
    the pipeline calls it.
  5: Level 4 holds, every base image pins a tag rather than latest, the final stage runs as
    a non root user, and each ignored rule carries a reason.
---

## Intent

A Dockerfile is a shell script with a cache. The common defects are small, repeatable, and
exactly what a linter finds.

Four of them matter most.

1. **An unpinned base.** `FROM python:latest` builds a different image each week. A build
   that was reproducible yesterday is not today. See [[build-reproducible]].
2. **A root final stage.** With no `USER` instruction the container runs as root. A process
   that needs no privilege gets all of it.
3. **A cache layer.** `apt-get install` with no `rm -rf /var/lib/apt/lists/*` in the same
   `RUN` leaves the package index in the image.
4. **A separate update and install.** `apt-get update` in one layer and `apt-get install` in
   a later one serves a stale index from the cache.

hadolint finds all four. It also runs shellcheck over each `RUN` instruction, so this target
extends [[lint-shell-shellcheck]] into the image build.

This target covers every Dockerfile, not only the runtime one. A repository often holds a
docs stage and a test image, and those build with the same defects.

A project with no Dockerfile scores `EXEMPT`, which counts as passing toward the promotion
quorum. See [[build-make-targets]] for the interface.

## Evidence a council should look for

- Every tracked file named `Dockerfile` or `Dockerfile.*`, including a stage used for docs
  or tests.
- A `docker-lint` target in the `Makefile`, and the exact recipe.
- How the recipe builds its file list, and whether a second Dockerfile reaches it.
- Every `FROM` line, and whether the tag is a version or `latest`.
- A `USER` instruction in the final stage.
- A `.hadolint.yaml`, and the `ignored` list it declares.
- `|| true` or a leading `-` in the recipe.

## How to pick a level

Count the Dockerfiles first. A repository with none scores `EXEMPT`, and the rationale says
so rather than reporting a low level.

Then compare the count against what the recipe reads. One Dockerfile checked out of two caps
the level at 3, and the rationale names the unchecked file.

Level 5 reads the `FROM` lines and the final `USER` instruction. An unpinned base or a root
final stage is evidence against it. Quote the line. Then read the ignored list and name one
rule with no reason beside it.
