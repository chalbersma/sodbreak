---
id: build-reproducible
title: The build is reproducible
status: Enforced
description: One commit produces one artifact. The build takes its inputs from tracked
  files, and an image tag names a commit rather than a moment.
maturity: 6
tags: [quality, reproducibility, deployment]
references:
  - https://reproducible-builds.org/
  - https://docs.astral.sh/uv/guides/integration/docker/
evidence:
  globs: ["docker/**", "Dockerfile*", ".github/workflows/*.yml", "Makefile",
    "pyproject.toml", "mise.toml"]
  greps: ["FROM", "sha256:", "latest", "--frozen", "ARG", "LABEL", "SOURCE_DATE_EPOCH",
    "git rev-parse", "uv sync", "COPY"]
  commands: []
rubric:
  1: No build definition exists, or the build depends on a developer machine to run.
  2: A build definition exists and it is not deterministic. It installs from a mutable tag
    or resolves dependencies at build time.
  3: The build is scripted and installs from the lock file. The base image is a mutable tag,
    so two builds of one commit can differ.
  4: The build installs frozen from the lock file, the base images pin a digest, the
    artifact tag names the commit, and the whole build runs in CI from a clean checkout.
  5: Level 4 holds, and reproducibility is verified rather than claimed. Two builds of one
    commit produce the same artifact, and the build records its own inputs as provenance.
---

## Intent

Reproducibility answers one question during an incident: what is actually running. A
deployment tagged `latest` cannot answer it.

Four properties get a project to the passing band.

1. **Frozen dependencies.** The build installs the lock file and resolves nothing. This
   depends on [[deps-pinned]].
2. **Pinned base images.** A tag such as `python:3.14-slim-trixie` moves. A digest does not.
3. **A commit shaped tag.** The artifact tag carries the commit SHA. A label records the
   commit, the build time, and the source URL.
4. **A clean checkout.** The build runs in CI from a fresh clone. A build that works only on
   one machine has an undocumented input.

Level 5 asks for the hard version: build the same commit twice and compare. Most projects
cannot, because a timestamp, a file order, or a compiled cache file differs. That is why it
sits at the top rather than in the passing band.

## Evidence a council should look for

- Every `FROM` line, and whether it pins a digest.
- The install step, and whether it is frozen.
- How the artifact tag is computed. A git SHA counts, a date does not.
- Image labels recording the commit and the source.
- Any build input that is not a tracked file, such as a network fetch or a local path.
- Whether the build runs in CI, and whether the CI runner image is pinned.
- A layer cache keyed on the lock file, which is good practice and is not reproducibility.

## How to pick a level

Read the build definition line by line and list the inputs. An input that is not a tracked
file or a pinned digest is the finding.

The step from level 3 to level 4 is usually the base image digest. Quote the `FROM` line.

Level 5 needs a comparison, not an argument. Only accept it with evidence of two builds that
matched.
