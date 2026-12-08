---
id: slo-defined
title: Service level objectives are defined and measured
status: Enforced
description: The service declares its objectives with numbers. Each objective has an
  indicator that is measured, and the error budget drives a decision.
maturity: 10
tags: [operations, reliability, observability]
references:
  - https://sre.google/workbook/implementing-slos/
  - https://sre.google/sre-book/service-level-objectives/
evidence:
  globs: ["docs/**/*.md", "deploy/**/*.yaml", "src/**/web/**/*.py", "src/**/logging*.py"]
  greps: ["SLO", "SLA", "SLI", "availability", "latency", "p95", "p99", "error budget",
    "/health", "readiness", "liveness", "metric", "histogram", "OTEL"]
  commands: []
rubric:
  1: No reliability target exists, stated or implied. Nobody knows what good looks like.
  2: Reliability is discussed in prose with no number. "Highly available" appears somewhere.
  3: Objectives carry numbers and nothing measures them. The target is an intention.
  4: Each objective names an indicator, a number, and a window. The indicators are measured
    and visible, and a breach raises an alert.
  5: Level 4 holds, and the error budget drives a decision. A spent budget changes what the
    team does next, and the objectives are reviewed against real user outcomes.
---

## Intent

This target sits at maturity 10 because it is the last thing that becomes true, and because
it is meaningless earlier. A service with no users has no reliability to measure.

An objective needs three parts, and a project usually has one.

1. **An indicator.** The thing measured. Successful request rate, or request latency at the
   95th percentile. It must be measurable from data the system already produces.
2. **A number and a window.** "99.5 percent of requests succeed over 30 days". Both halves
   are required. A number with no window cannot be evaluated.
3. **A consequence.** The error budget is the allowed failure, and spending it has to change
   a decision. An objective with no consequence is a number on a page.

The third part is the one that separates level 4 from level 5, and it is the whole point of
the practice. An objective exists to make a tradeoff explicit: ship the feature, or spend the
week on reliability. A budget nobody acts on answers nothing.

For an agent platform two unusual indicators belong here. Cost per cycle and the share of
pull requests a human accepted are both reliability measures for this system, and neither is
a standard web metric.

## Evidence a council should look for

- A stated objective, with a number and a window.
- The indicator behind each objective, and whether the system emits the data to compute it.
- Health, readiness, and liveness endpoints, which are the minimum measurement surface.
- Metrics instrumentation, and where the metrics go.
- An alert tied to an objective rather than to a raw threshold.
- Any written error budget policy, and whether it names a consequence.

## How to pick a level

Look for the number first. Prose about availability with no number is level 2, and that is
the most common finding.

The step from level 3 to level 4 is measurement. Quote the indicator and say where the data
comes from. An objective that no existing telemetry can compute is level 3.

Level 5 needs a written consequence. Quote the policy. A team that would act, without a
written policy, is level 4.
