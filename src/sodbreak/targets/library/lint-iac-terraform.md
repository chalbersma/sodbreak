---
id: lint-iac-terraform
title: Make tf-lint checks the Terraform
status: Enforced
description: A make tf-lint target runs tflint over every Terraform directory. It fails on a
  finding, and a formatting check runs beside it.
maturity: 6
tags: [quality, lint, iac, terraform, build]
references:
  - https://github.com/terraform-linters/tflint
  - https://developer.hashicorp.com/terraform/cli/commands/validate
evidence:
  globs: ["Makefile", "**/*.tf", "**/*.tfvars", ".tflint.hcl", "terraform/**",
    "infra/**", ".github/workflows/*.yml"]
  greps: ["tf-lint:", "tflint", "terraform fmt", "terraform validate", "plugin \"",
    "required_version", "backend \"", "|| true"]
  commands: []
rubric:
  1: Terraform exists and no linter reads it. A deprecated argument reaches a plan.
  2: Terraform fmt or terraform validate runs by hand. No make target calls either, and
    tflint does not run.
  3: A make tf-lint target exists and it runs terraform validate alone. Validate reads the
    syntax and the types, so a provider specific mistake passes it.
  4: The make tf-lint target runs tflint with the provider plugin, it covers every Terraform
    directory, it fails on a finding, and the pipeline calls it.
  5: Level 4 holds, a formatting check runs beside the lint, the rule set sits in a tracked
    .tflint.hcl, and each disabled rule carries a reason.
---

## Intent

`terraform validate` and `tflint` answer different questions, and a project needs both.

Validate reads the configuration against the schema. It catches a misspelled argument and a
type error. It does not know that an instance type is retired, that a security group opens
the world, or that a name breaks the provider's own constraint.

tflint knows those, through a provider plugin. The plugin is the part a project forgets. A
tflint run with no plugin checks the generic rules alone, which is a fraction of the value.

Two properties decide whether the check is real.

1. **It covers every directory.** Terraform is per directory. A target that runs in the
   repository root checks the root module and nothing under it. A loop over the directories,
   or `--recursive`, covers the rest.
2. **It fails on a finding.** tflint exits non-zero on a finding and on an error. A recipe
   that masks the status reports a pass.

A project with no `.tf` file scores `EXEMPT`. An exempt target counts as passing toward the
promotion quorum, so a plain Python library still reaches maturity 6. See
[[build-make-targets]] for the interface, and [[owasp-a02-misconfiguration]] for the control
this check supports.

## Evidence a council should look for

- Every tracked `.tf` file, and the directories they sit in.
- A `tf-lint` target in the `Makefile`, and the exact recipe.
- Whether the recipe runs tflint, `terraform validate`, or both.
- A `.tflint.hcl`, and whether it declares a provider plugin block.
- `--recursive`, or a shell loop over the directories.
- A `terraform fmt -check` run, which reads the formatting without editing.
- `|| true` or a leading `-` in the recipe.

## How to pick a level

Count the Terraform directories first. A repository with no `.tf` file scores `EXEMPT`, and
the rationale says so rather than reporting a low level.

Then read the recipe. `terraform validate` alone caps the level at 3. Say that plainly,
because a project often believes validate is the lint.

Level 4 needs the directory coverage. Compare the directory count against what the recipe
reads, and name a directory the recipe misses.

Level 5 needs the tracked rule set and the formatting check. Quote the plugin block, and
name any rule the file disables with no reason.
