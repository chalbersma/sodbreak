# Opinions

sodbreak imposes a toolchain on the projects it works on. This page lists every imposed
choice and the maturity at which each one arrives. Read it once and you know what this tool
adds to a repository over time.

## Why sodbreak is opinionated at all

A council scores prose unreliably and a command reliably.

"Good testing practice" is not checkable. Five members read the phrase five ways, and the
spread measures the phrase rather than the code. "A `make test` target runs pytest and exits
non zero on a failure" is checkable. A council reads one file, quotes one line, and every
member reaches the same answer.

The Act stage needs the same property for a different reason. It has to decide whether the
code it wrote is good enough to commit. That decision cannot rest on a judgment. It rests on
an exit code. See [the Act stage](act.md).

So the opinion is not about taste. It is about what a machine can verify.

## The ladder

Each target below asks for one `make` target. The maturity column says when it starts to
apply. A project at maturity 3 answers the first five and ignores the rest.

| Target | Maturity | Directive | Tool |
| --- | --- | --- | --- |
| `build-make-targets` | 1 | `make help` | make |
| `test-runner-pytest` | 1 | `make test` | pytest |
| `lint-runner-ruff` | 1 | `make lint` | ruff |
| `lint-shell-shellcheck` | 2 | `make shellcheck` | shellcheck |
| `coverage-gate` | 3 | `make coverage` | coverage |
| `lint-iac-terraform` | 6 | `make tf-lint` | tflint |
| `lint-iac-helm` | 6 | `make helm-lint` | helm |
| `lint-iac-cloudformation` | 6 | `make cfn-lint` | cfn-lint |
| `lint-container-hadolint` | 6 | `make docker-lint` | hadolint |
| `docs-prose-linted` | 7 | `make docs-lint` | pymarkdown |

Read the column as a timeline. A new project writes a Makefile, a test target, and a lint
target. It then adds one check per band. Nothing asks for an IaC linter before maturity 6,
because a repository usually has no IaC at maturity 1.

`build-make-targets` at maturity 1 is the root of the set. Every other row names a `make`
directive, so all of them rest on it.

## Why `make` is the interface

Every check is a `make` target. Never a bare binary. That choice buys three things.

**One name covers every tool.** The repository decides what `make lint` runs. sodbreak never
learns a per language invocation, and the check list never grows per language. A Rust
repository and a Python repository both answer `make lint`.

**One allowlist entry covers every tool a target runs.** The sandbox gate reads the first
token of a command. `make` is one token, and a program that `make` starts is a child process
rather than a tool call. So a `Makefile` recipe may run any binary the image holds, and the
allowlist stays at one entry for the check path.

**It already matches the shipped patterns.** The harness ships a verification pattern that
recognizes `make test` and `make lint` with no configuration. A repository that declares
nothing still gets two checks.

## The tools, and what each one replaces

pytest
: The test runner. It collects a plain function, so a test needs no class and no base type.
  The assertion rewriting prints the compared values, which a bare `assert` does not.

ruff
: The linter and the formatter. One binary replaces flake8, isort, pyupgrade, and black. It
  runs fast enough that an agent can run it per file while it iterates.

coverage
: The coverage measurement. The gate is `--cov-fail-under`, which turns a number into a
  check. An unenforced number falls quietly.

shellcheck
: The shell linter. An unquoted variable and a silent `cd` failure are the two defects it
  finds most, and both break a script only on an unusual input.

tflint
: The Terraform linter. `terraform validate` checks the syntax and the types. tflint checks
  the provider, so it catches an instance type that does not exist.

helm
: The chart check. `helm lint` reads the default values. `helm template` renders each values
  file, which is the step that catches a production values file.

cfn-lint
: The CloudFormation linter. CloudFormation fails at stack create time, after a partial
  deployment. cfn-lint reads the resource specification and finds the same defect in a
  second.

hadolint
: The Dockerfile linter. It finds an unpinned base, a root final stage, and a cache layer.
  It also runs shellcheck over each `RUN` instruction.

pymarkdown
: The markdown linter. A Sphinx build catches a broken reference. It accepts an inconsistent
  heading level and a malformed table, which this one rejects.

## How to disagree

Two exits exist, and both are deliberate.

**A missing `make` target is not a failure.** The Act stage discovers which targets a
repository holds, and it runs only those. A project opts out of a check by not writing the
target. Nothing warns, and nothing fails. A repository with `test` and `lint` alone gets two
checks, and that is a correct answer rather than a degraded one.

**An IaC target with no IaC scores exempt.** A repository with no Terraform, no chart, and no
template records `EXEMPT` for the four maturity 6 IaC targets. An exempt target counts as
passing toward the promotion quorum. Without that rule a plain Python library could never
reach maturity 6.

So disagreement costs nothing. It does not need a configuration file, and it does not need a
suppression comment.

## What is not opinionated

sodbreak checks that a gate exists. It does not set the threshold.

| Not set | Why |
| --- | --- |
| The coverage floor | 85 percent suits this project. A library with a hardware path cannot reach it. |
| The formatter line length | A prose heavy repository wraps differently from a code heavy one. |
| The directory layout | `src/` and a flat package both work. The import path is what matters. |
| The disabled rule set | Any linter ships a rule a project should turn off. The targets ask for a written reason instead. |
| The Python version | The dependency set decides this, not a policy. |
| The test layout | One file per module, or one file per behavior. Both read fine. |

The pattern repeats across the library. A rubric level above 3 names a command, never an
intention. A level 5 anchor then asks for a reason beside each suppression, rather than for
zero suppressions.
