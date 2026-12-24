---
id: runbook-exists
title: An operational runbook exists
status: Enforced
description: A written runbook covers deployment, rollback, the known failure modes, and the
  on-call first steps. Each procedure names its command.
maturity: 9
tags: [operations, documentation, reliability]
references:
  - https://sre.google/sre-book/table-of-contents/
  - https://sre.google/workbook/table-of-contents/
evidence:
  globs: ["docs/**/*.md", "docs/runbook*", "docs/operations*", "README.md",
    "scripts/**", "Makefile"]
  greps: ["runbook", "rollback", "on-call", "oncall", "incident", "restore", "backup",
    "escalat", "helm rollback", "kubectl", "troubleshoot"]
  commands: []
rubric:
  1: No operational documentation exists. The deployment lives in one person's memory.
  2: The README explains how to start the service. Nothing covers a failure.
  3: A deployment procedure is written. Rollback, restore, and the failure modes are not.
  4: A runbook covers deployment, rollback, data restore, the known failure modes, and the
    first on-call steps. Each procedure names the command to run.
  5: Level 4 holds, and the procedures are rehearsed. A rollback and a restore were tested,
    each entry carries a last verified date, and an incident updates the runbook.
---

## Intent

This target sits at maturity 9 because it only matters once the system runs for someone.
Before that it is premature. After that it is the difference between a ten minute incident
and a four hour one.

A runbook is not a design document. It answers the questions a tired person asks at three in
the morning.

1. **How do I deploy, and how do I undo it?** Rollback is the entry people skip and need
   most.
2. **How do I restore the data?** A backup nobody restored is a hope.
3. **What breaks, and what does it look like?** One entry per known failure mode, with the
   symptom and the first command.
4. **What do I do first?** The on-call entry point. Where the logs are, where the dashboard
   is, and who to escalate to.

The property that separates a real runbook from a written one is the command. "Restore the
database from the latest snapshot" is a wish. The exact command, with the parameters named,
is a procedure.

This target depends on [[slo-defined]] in one direction only. A runbook can exist with no
service level objective. An objective with no runbook has nothing to do when it breaks.

## Evidence a council should look for

- A runbook or operations page, and which of the four questions it answers.
- Whether each procedure names a runnable command rather than a description.
- A rollback procedure specifically, and whether anyone ran it.
- A data restore procedure, and whether a restore was tested.
- One entry per known failure mode, with a symptom a person can match.
- A last verified date on each procedure.
- Escalation contacts, by role rather than by person, so the entry survives a departure.

## How to pick a level

Read the runbook as if an incident is live. Pick one failure mode and follow the entry. If a
step needs knowledge the page does not carry, the runbook is level 3.

Quote one procedure in full to show whether it names commands.

Level 5 needs evidence of a rehearsal. A date, a ticket, or a note from a game day all count.
A claim that rollback works does not.
