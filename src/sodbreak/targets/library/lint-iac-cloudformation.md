---
id: lint-iac-cloudformation
title: Make cfn-lint checks the CloudFormation
status: Enforced
description: A make cfn-lint target runs cfn-lint over every template. It fails on a
  finding, and the rule set covers the deployed regions.
maturity: 6
tags: [quality, lint, iac, aws, build]
references:
  - https://github.com/aws-cloudformation/cfn-lint
  - https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/template-anatomy.html
evidence:
  globs: ["Makefile", "**/*.yaml", "**/*.yml", "**/*.template", "deploy/**",
    "cloudformation/**", ".cfnlintrc", ".cfnlintrc.yaml", ".github/workflows/*.yml"]
  greps: ["cfn-lint:", "cfn-lint", "AWSTemplateFormatVersion", "Resources:",
    "!Ref", "!GetAtt", "Fn::", "ignore_checks", "|| true"]
  commands: []
rubric:
  1: A template exists and no linter reads it. A bad resource property appears at stack
    create time, after a partial deployment.
  2: Cfn-lint runs by hand. No make target calls it, so a template reaches the pipeline
    unchecked.
  3: A make cfn-lint target exists and it names the templates by path. A new template does
    not join the list until somebody edits the target.
  4: The make cfn-lint target covers every tracked template through a glob, it fails on a
    finding, and the pipeline calls it.
  5: Level 4 holds, the rule set names every deployed region, each ignored check carries a
    reason, and a template passes with no ignore for a resource it actually uses.
---

## Intent

CloudFormation fails late and fails expensively. A bad property passes the service's own
validation and then fails at create time, after the stack has built part of itself. The
rollback is slow, and a resource that cannot roll back leaves the stack wedged.

cfn-lint reads the resource specification and finds that class of defect before any API
call. It is the single highest value check an AWS project owns, and it costs a second.

Two properties decide whether the check is real.

1. **It covers every template.** A path literal list misses the next template. A glob over
   the template directory keeps the list current.
2. **The rule set names the regions.** A resource property valid in one region fails in
   another, and a resource type exists in some regions and not in others. cfn-lint reads a
   region list and checks against each one. The default is a single region, so a multi
   region deployment needs the list.

A YAML glob is not enough on its own, because a repository holds pipeline files and chart
files with the same extension. A template carries `AWSTemplateFormatVersion` or a
`Resources` block, so the recipe scopes the glob to the template directory.

A project with no template scores `EXEMPT`, which counts as passing toward the promotion
quorum. See [[build-make-targets]] for the interface, and [[owasp-a02-misconfiguration]] for
the control this check supports.

## Evidence a council should look for

- Every tracked file holding `AWSTemplateFormatVersion` or a top level `Resources` block.
- A `cfn-lint` target in the `Makefile`, and the exact recipe.
- Whether the recipe names paths or uses a glob.
- A `.cfnlintrc`, and the `regions` list it declares.
- An `ignore_checks` list, in the file or on the command line.
- A `# cfn-lint` inline suppression inside a template.
- Whether the pipeline calls the target.

## How to pick a level

Count the templates first. A repository with no template scores `EXEMPT`, and the rationale
says so rather than reporting a low level.

Then read the recipe. A path literal list caps the level at 3, and the rationale names the
template the list misses.

Level 5 reads the region list against where the stacks deploy. A single region entry for a
multi region deployment is evidence against it. Then read every ignored check and name one
with no reason beside it.
