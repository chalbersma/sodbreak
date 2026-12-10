---
id: owasp-a08-integrity-failures
title: Software or data integrity failures
status: Enforced
description: Code and data are verified before use. Deserialization refuses arbitrary types,
  and an update arrives through a signed and reviewed path.
maturity: 7
edition: "2025"
tags: [security, owasp, integrity, supply-chain]
references:
  - https://top10.owasp.org/2025/
  - https://top10.owasp.org/2025/A08_2025-Software_or_Data_Integrity_Failures/
evidence:
  globs: ["src/**/*.py", ".github/workflows/*.yml", "docker/**", "deploy/**"]
  greps: ["pickle", "yaml.load", "marshal", "shelve", "eval(", "exec(", "jsonpickle",
    "__reduce__", "safe_load", "model_validate", "sha256", "cosign", "sigstore"]
  commands: []
rubric:
  1: Untrusted data reaches pickle, marshal, or an unsafe YAML load. No integrity check
    exists anywhere.
  2: Deserialization is unsafe in one path. The CI pipeline runs an unpinned third party
    action or script.
  3: Deserialization is safe. No artifact or image carries a digest or a signature, so a
    deployment trusts a mutable tag.
  4: Every deserialization validates against a schema. Images and actions pin to a digest.
    A change reaches production through a reviewed pipeline only.
  5: Level 4 holds, and artifacts are signed and verified. The build records provenance, and
    the deployment refuses an unsigned artifact.
---

## Intent

This category covers two integrity questions that share one shape: "did this come from where
I think it did".

**Data integrity.** Deserializing untrusted data into arbitrary objects is remote code
execution. `pickle` is the Python example, and `yaml.load` without `SafeLoader` is the one
that looks innocent. The fix is to parse into a schema rather than to reconstruct a type.
pydantic's `model_validate` is the right shape, because the schema decides the type instead
of the payload.

**Software integrity.** A deployment that pulls a mutable tag trusts whoever last pushed that
tag. A CI job that runs `uses: some/action@main` trusts that branch forever. Pin to a
digest, and verify a signature where one exists.

This target overlaps [[owasp-a03-supply-chain]]. Keep the split clean. A03 covers which
dependencies you chose and whether they are known vulnerable. A08 covers whether the artifact
you received is the artifact that was published.

## Evidence a council should look for

- Any `pickle`, `marshal`, `shelve`, or `jsonpickle` use, and where its input comes from.
- `yaml.load` without `SafeLoader`, or `yaml.safe_load` as the positive case.
- Whether an external payload goes through a schema validator before use.
- Image references, and whether each one pins a digest or a mutable tag.
- CI action references, and whether each one pins a commit SHA.
- Artifact signing and verification, if any.

## How to pick a level

A deserialization finding decides levels 1 and 2 on its own. State where the input comes
from, because `pickle` on a local cache file the process wrote itself is a different risk
than `pickle` on a request body.

Levels 3 and 4 separate on pinning. Quote one image reference and one action reference.

Level 5 needs signing with verification. Signing alone, with nothing that checks, is level 4.
