---
id: lint-iac-helm
title: Make helm-lint renders and lints the chart
status: Enforced
description: A make helm-lint target runs helm lint and helm template over every chart and
  every values file. A render failure fails the target.
maturity: 6
tags: [quality, lint, iac, kubernetes, build]
references:
  - https://helm.sh/docs/helm/helm_lint/
  - https://helm.sh/docs/chart_best_practices/
evidence:
  globs: ["Makefile", "**/Chart.yaml", "**/values*.yaml", "**/templates/*.yaml",
    "deploy/**", "charts/**", ".github/workflows/*.yml"]
  greps: ["helm-lint:", "helm lint", "helm template", "apiVersion: v2", "{{",
    ".Values", "required ", "|| true"]
  commands: []
rubric:
  1: A chart exists and no check reads it. A template error appears at install time.
  2: Helm lint runs by hand. No make target calls it, and nothing renders the templates.
  3: A make helm-lint target runs helm lint alone. Lint reads the chart metadata and the
    default values, so a values file that breaks a template passes it.
  4: The make helm-lint target runs helm lint and helm template over every chart and every
    tracked values file. It fails on an error, and the pipeline calls it.
  5: Level 4 holds, the rendered output passes a manifest validator, a required helper
    guards every value a template needs, and the chart carries a test hook.
---

## Intent

`helm lint` and `helm template` catch different failures, and the second one catches more.

Lint reads the chart metadata and renders the templates against the default values. It
passes a chart whose production values file breaks a template, because it never reads that
file. A real check renders each tracked values file.

That is the common failure. A chart installs fine locally and fails in the cluster, because
the local values file sets a key the production file leaves out.

Three properties decide the score.

1. **Every values file renders.** One `helm template` run per tracked values file. A chart
   with three values files needs three runs.
2. **A missing value fails rather than renders empty.** The `required` function turns an
   absent key into a render error. Without it a template renders an empty string, and the
   cluster accepts a resource with no image.
3. **The rendered output is valid.** Helm renders text. A template can produce well formed
   YAML that no Kubernetes API accepts. A manifest validator reads the output and answers
   that question.

A project with no `Chart.yaml` scores `EXEMPT`, which counts as passing toward the promotion
quorum. See [[build-make-targets]] for the interface.

## Evidence a council should look for

- Every `Chart.yaml`, and every tracked `values*.yaml` beside it.
- A `helm-lint` target in the `Makefile`, and the exact recipe.
- Whether the recipe runs `helm template`, and against how many values files.
- A `required` call in the templates, and which values it guards.
- A `--strict` flag on the lint, which turns a warning into an error.
- A manifest validator, such as kubeconform, reading the rendered output.
- A `templates/tests/` directory, which holds the chart test hook.

## How to pick a level

Count the charts and the values files first. A repository with no chart scores `EXEMPT`, and
the rationale says so.

Then read the recipe. `helm lint` with no `helm template` caps the level at 3. Name the
values file that never renders.

Level 4 needs one render per values file. Compare the counts and say which file the recipe
misses.

Level 5 needs the validator and the `required` guards. Name one value a template reads with
no guard, and say what the cluster would accept if that value were absent.
