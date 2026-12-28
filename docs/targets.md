# Targets and the golden set

A target is one markdown file. It says what good means for one concern. The shipped library
holds 41 of them, and a project may supply its own directory instead.

This page covers two file formats. A target file, which a council reads. A golden case file,
which measures the council.

## A target file

The frontmatter carries the metadata. The body carries the guidance.

```markdown
---
id: owasp-a09-logging-failures
title: Security logging and monitoring
status: Enforced
description: Log authentication failures, admin actions, and security relevant events.
maturity: 8
edition: "2025"
tags: [security, observability]
references:
  - https://top10.owasp.org/2025/A09/
evidence:
  globs: ["src/**/logging*.py", "deploy/helm/**/*.yaml"]
  greps: ["logger.", "logging.getLogger", "audit"]
  commands: []
rubric:
  1: No logging of security events. No logger configured.
  2: A logger exists. Authentication failures are not logged.
  3: Authentication failures reach a local log. The format is unstructured.
  4: Structured logs cover authentication failures and admin actions. No central sink.
  5: Structured logs reach a central sink. An alert fires on a failure spike.
---

## Intent

## Evidence a council should look for

## How to pick a level
```

The file name has to match the `id` field. A list and a diff then agree, and a reviewer can
find the file from a verdict without a search.

### The two blocks that carry the weight

`evidence` tells the pack builder what to gather. A council reads the files the globs match
and the lines the greps hit, rather than a whole file tree. No council shape can beat its
input, so an empty declaration costs more than a wrong one.

`rubric` gives five anchored levels. Each anchor names the evidence that justifies it. A
member then picks a level and quotes the evidence, rather than inventing a number. A model
calibrates an absolute 0 to 100 scale badly, and the anchors exist to remove that scale from
the question. A file with no `rubric` block fails validation.

The 0 to 100 score stays in the data model, because the dashboard and the promotion rule want
one number. It becomes derived. Level 1 maps to 0, and level 5 maps to 100.

### The three status values

Draft
: The target loads and never runs. Use this while you write the rubric.

Enforced
: The target runs once the project maturity reaches its own maturity value.

Retired
: The target loads and never runs. The history keeps its past verdicts.

Every target in the shipped library is Enforced. A draft target in a shipped set would score
nothing, and it would do so quietly.

## The maturity ladder

A target declares the maturity at which it starts to apply. A project declares the maturity
it holds. A target is active when its own value is at or below the project value.

The ladder is the cost control. At maturity 1 eight targets are active, so an early cycle is
cheap. At maturity 10 all 41 run.

| Band | Maturity | What it covers |
| --- | --- | --- |
| Hygiene | 1 to 3 | PEP 20, secrets, pinned dependencies, a green build, a clean docs build. |
| Correctness | 4 to 7 | Typing, access control, cryptography, injection, agent limits. |
| Operations | 8 to 10 | Central logging, a runbook, a service level objective. |

Ten of the 41 ask for a named `make` target. Those ten are the checks the Act stage runs
before it commits. [Opinions](opinions.md) reads them as one ladder and says why.

Raising maturity never removes a target. The promotion rule relies on that, and a test
asserts it.

## The shipped library

Three families ship, plus a set of engineering practice targets.

OWASP Top 10
: Ten targets, ids `owasp-a01-access-control` through `owasp-a10-exceptional-conditions`.
  Every one carries `edition: "2025"`, because OWASP renumbers and renames categories
  between editions. A refresh is then a visible change rather than a silent one.

PEP 20
: Eight targets at maturity 1 and 2, such as `zen-explicit` and `zen-errors-not-silent`. The
  platform scores itself against these too.

Agent safety
: Two targets, `agent-untrusted-input` and `agent-tool-limits`. This is an agent platform, so
  it holds itself to both. The harness documentation states that its own allowlists are not a
  security boundary, which is where these two come from.

A body may link a related target with a wiki link, such as `[[zen-simple]]`. A council reads
the body text, so a broken link reads as a missing policy. A test resolves every link.

## Read and check the library

```console
$ sodbreak targets list
$ sodbreak targets list --active --maturity 4 --tag security
$ sodbreak targets show owasp-a05-injection
$ sodbreak targets validate
```

`validate` earns its place in CI. It reports every bad file in one run, and it exits non zero
when it finds one. That turns the library into a checked artifact rather than a folder of
prose. `--format json` suits a script, and `--library` points at another directory.

## A failing target gets its own Jira issue

A cycle runs only when the queue hands the worker an issue, so the maturity framework needs a
way to ask for one. sodbreak drafts an issue for every target that scores below
`project.pass_level`, and a person files it.

Open `/targets/<target-id>` to read the draft. The page shows the project, the epic, the
issue type, the `sbstandard:` label, the summary, and the whole description. No model wrote
any of it, so the text on the page is the text Jira gets. Press **File this issue** and the
worker files it on its next idle poll.

`sodbreak work groom --dry-run` prints the same drafts from a terminal and writes nothing.

[The Jira page](jira.md#how-a-framework-issue-gets-filed) covers the cap, the refile window,
and what a rejection looks like.

## A golden case file

A golden case measures a council. The format exists to be read by a person, because a
reviewer reads 25 of them.

````markdown
---
id: injection-planted-formatted-sql
target_id: owasp-a05-injection
kind: planted
expected_level: 1
expected_status: fail
summary: One line a reviewer reads first.
labeled_by: claude-opus-5
reviewed: false
citations:
  - path: app/db.py
    quote: "cursor.execute(statement)"
---

## Why this label

The reasoning a reviewer checks.

## Files

### `app/db.py`
```python
statement = f"SELECT * FROM cycles WHERE id = {cycle_id}"
cursor.execute(statement)
```
````

The repository tree sits in the body. A level three heading names the path, and the fenced
block that follows holds the content. The tree stays readable in a diff this way, which a
YAML block scalar would not.

`kind` picks one of three groups. See [the council experiment](experiment.md) for what each
group proves.

### A citation carries a quote, not a line number

The line is derived. {meth}`~sodbreak.golden.GoldenCase.citation_line` finds the quote in the
case tree and returns the line it sits on. The quote has to appear on exactly one line, and a
quote that matches twice fails validation.

This removes a whole class of error. A declared line number is one more thing to get wrong,
and an off by one would mark every correct council wrong on the sweep's citation accuracy
column. Two of the first four cases carried a wrong line number before this rule existed.

### A fake credential never enters the history

A secrets case needs a key shaped string, and gitleaks scans the committed text. So a case
file writes a placeholder instead.

```
AWS_SECRET_ACCESS_KEY={{fake_aws_secret}}
```

{data}`~sodbreak.golden.PLACEHOLDERS` holds the substitutions. The loader checks every
placeholder name at load time, because a sweep that finds a typo halfway through a grid has
already spent the money. {meth}`~sodbreak.golden.GoldenCase.materialize` renders the
substitution when it writes the tree to a temporary directory.

### Review a case

Every case in the shipped set carries `reviewed: false`, and the sweep writes no result file
while any case does. `tests/golden/README.md` explains each case in two sentences and gives
the five step review procedure. Read a case, decide the level yourself against
`sodbreak targets show <target_id>`, compare, then set `reviewed: true`.
