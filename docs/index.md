# sodbreak

A Python focused AI powered synthetic development team.

sodbreak runs a governed agent loop. Jira supplies the work. A library of markdown policy
files, called targets, says what good means. Councils of language models score the project
against those targets. The scores steer the next cycle. Agents write code on a branch and
open a pull request. A human reviews every pull request, and nothing merges without one.

:::{admonition} This project builds a framework, and the framework runs an experiment
:class: note

The central question is the council shape. The right member count, the right model mix, and
the right discussion depth are all unknown. So the shape is configuration, never code, and
every ballot and every discussion turn goes to a log for later comparison.

A labeled golden set gives that comparison a ground truth. Without one, a sweep measures
agreement rather than accuracy, and five members agreeing wrongly looks the same as five
agreeing rightly. See [the council experiment](experiment.md).
:::

## Architecture

```{mermaid} diags/architecture.mmd
```

## One cycle

Each cycle runs four stages in order.

Improve
: Score the project against every active target. A target becomes active when its maturity
  value is at or below the project maturity. Each active target gets its own council.
  Councils run in parallel. The stage writes a scorecard.

Plan
: One meta council reads the scorecard and the Jira issue. It writes one ordered plan. Each
  step names the targets it advances and states its own acceptance criteria.

Act
: An executor runs the plan inside a sandboxed workspace. It commits to a work branch. It
  opens a pull request. It never writes to the default branch.

Observe
: The assessment councils score the project again. The engine compares the two scorecards
  and decides whether to propose a maturity change.

```{mermaid} diags/cycle-loop.mmd
```

[The cycle loop](loop.md) says how the engine runs those four stages. [The Act
stage](act.md) says how a model gets tools, and what the gate around them is.

## Start here

```{toctree}
:maxdepth: 2
:caption: Guides

concepts
configuration
storage
targets
opinions
councils
experiment
loop
act
jira
web
auth
projects
asks
cli
running-locally
deploying
dispatch
development
```

```{toctree}
:maxdepth: 2
:caption: Reference

api/sodbreak
```

## Documentation conventions

Prose here follows ASD-STE100 Simplified Technical English. Sentences stay at or under 25
words. Verbs stay active. One word means one thing, so the glossary in
[concepts](concepts.md) is binding rather than advisory.

Docstrings use standard reStructuredText for the widest tool support. Pages use MyST
flavored markdown.
