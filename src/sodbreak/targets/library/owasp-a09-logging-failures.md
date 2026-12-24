---
id: owasp-a09-logging-failures
title: Centralized logging and security telemetry
status: Enforced
description: Log auth failures, admin actions, and security relevant events. Centralize
  to SIEM.
maturity: 8
edition: "2025"
tags: [security, owasp, observability, operations]
references:
  - https://top10.owasp.org/2025/
  - https://top10.owasp.org/2025/A09_2025-Security_Logging_and_Alerting_Failures/
evidence:
  globs: ["src/**/logging*.py", "src/**/web/**/*.py", "deploy/helm/**/*.yaml",
    "src/**/config*.py"]
  greps: ["logger.", "logging.getLogger", "login_required", "audit", "extra=",
    "JsonFormatter", "OTEL", "alert", "abort(403", "exception("]
  commands: []
rubric:
  1: No logging of security events. No logger configured.
  2: A logger exists. Auth failures are not logged.
  3: Auth failures are logged locally. No structured format.
  4: Structured logs cover auth failures and admin actions. No central sink.
  5: Structured logs reach a central sink. Alerts fire on auth failure spikes.
---

## Intent

The 2025 edition renamed this category to name alerting rather than monitoring. The change is
pointed. A log nobody reads detects nothing, so the control is the alert and the log is only
its input.

Four properties make a log useful during an incident.

1. **Coverage.** Authentication failures, authorization denials, administrative actions, and
   configuration changes all produce a line.
2. **Structure.** A JSON line with named fields is queryable. A formatted sentence is not.
3. **A central sink.** A log inside a pod that restarts is gone. Ship it.
4. **An alert.** A spike in authentication failures reaches a person.

One constraint cuts across all four. A log must carry no secret and no credential. That makes
this target depend on [[owasp-a04-crypto-failures]], and the dependency runs one way: a
project cannot raise its logging coverage by logging the request body.

## Evidence a council should look for

- Logger configuration, and whether the formatter emits structured output.
- A log line at each authentication failure and each authorization denial.
- A log line at each administrative action, such as a maturity promotion.
- Whether log output reaches a sink outside the process, and where configuration names it.
- An alert rule, and what it fires on.
- Any log statement that could carry a secret or personal data.

## How to pick a level

Count the security events and count the log lines. An application with a logger and no
authentication failure line sits at level 2 whatever the log volume is.

A level above 3 needs a named log sink in configuration, not an intention in prose. Quote the
setting.

Level 5 needs an alert rule that fires. A dashboard a person could look at is level 4,
because detection depends on somebody looking.
