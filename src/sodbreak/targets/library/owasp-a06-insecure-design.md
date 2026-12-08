---
id: owasp-a06-insecure-design
title: Insecure design
status: Enforced
description: The design names its trust boundaries and its threats. A control exists because
  a threat motivated it, not because a scan flagged it.
maturity: 7
edition: "2025"
tags: [security, owasp, design, documentation]
references:
  - https://top10.owasp.org/2025/
  - https://top10.owasp.org/2025/A06_2025-Insecure_Design/
evidence:
  globs: ["docs/**/*.md", "docs/**/*.rst", "docs/diags/**", "README.md",
    "src/**/act/*.py", "src/**/forges/*.py"]
  greps: ["threat", "trust boundary", "untrusted", "rate limit", "quota", "sandbox",
    "abuse", "tenant", "idempot"]
  commands: []
rubric:
  1: No design document exists. No trust boundary is named anywhere.
  2: A design document describes the components and names no threat and no boundary.
  3: The design names its trust boundaries. Threats are discussed in prose and are not
    tied to controls.
  4: The design names each trust boundary, lists the threats per boundary, and links each
    threat to the control that answers it. Rate limits and quotas exist by design.
  5: Level 4 holds, and the design is reviewed and tested. A threat model update is part of
    a feature change, and an abuse case has a test.
---

## Intent

Insecure design is the category a scanner cannot find. The code is correct and the system is
still wrong, because the design allowed the behavior.

Three design flaws recur.

1. **An unnamed trust boundary.** Data crosses from untrusted to trusted and nothing marks
   the crossing. Nobody validates, because nobody knew they had to.
2. **No limit by design.** A password reset with no rate limit. A free endpoint that costs
   money per call. The individual request is valid, and a million of them are an attack.
3. **A control with no threat.** A control added because a tool flagged it carries no reason,
   so a later refactor removes it without a thought.

The control is a written threat model that links each threat to a named control. The link is
what makes the control survive a refactor.

For sodbreak itself the boundaries are explicit: Jira issue text is untrusted, repository
content is untrusted, model output is untrusted, and the forge push path sits outside the
agent on purpose.

## Evidence a council should look for

- A design or architecture document, and whether it names trust boundaries.
- A threat list, and whether each entry names the control that answers it.
- Rate limits, quotas, and spend ceilings, and whether they exist by design or by accident.
- Where untrusted input enters, and whether the code marks it as untrusted.
- An abuse case test, rather than only a happy path test.

## How to pick a level

Read the documents before the code. This target scores the design, and the design lives in
prose and in diagrams.

The step from level 3 to level 4 is the link. A threat list with no control mapping is level
3, whatever its length. Quote one threat and the control it names.

Level 5 needs the model to be live. A threat model dated two years before the current
features is level 3 at best, because it no longer describes the system.
