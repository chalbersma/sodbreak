---
id: docs-prose-linted
title: Make docs-lint checks the markdown
status: Enforced
description: A make docs-lint target lints every tracked markdown file with pymarkdown. It
  fails on a finding, and the rule set sits in a tracked configuration file.
maturity: 7
tags: [quality, lint, documentation, build]
references:
  - https://pymarkdown.readthedocs.io/
  - https://github.com/DavidAnson/markdownlint/blob/main/doc/Rules.md
evidence:
  globs: ["Makefile", "**/*.md", "docs/**", "README.md", ".pymarkdown.json",
    "pyproject.toml", ".github/workflows/*.yml"]
  greps: ["docs-lint:", "pymarkdown", "scan", "plugins", "line-length", "md013",
    "disable-rules", "|| true"]
  commands: []
rubric:
  1: No markdown linter exists. A broken link, an inconsistent heading level, and a long
    line all reach a reader.
  2: A markdown linter runs by hand or in an editor. No make target calls it, so the
    coverage is whatever a contributor remembers.
  3: A make docs-lint target exists and it reads the docs directory alone. The README and
    every other markdown file outside that directory go unchecked.
  4: The make docs-lint target reads every tracked markdown file, it fails on a finding, the
    rule set sits in a tracked file, and the pipeline calls it.
  5: Level 4 holds, each disabled rule carries a written reason, and the prose follows a
    named style guide that the repository documents.
---

## Intent

This target asks about the markdown itself. [[docs-build-clean]] asks whether Sphinx builds
the site with no warning. The two read together rather than as a duplicate.

A Sphinx build at maturity 3 catches a broken reference and an orphan page. It does not
catch an inconsistent heading level, a list that mixes markers, a table with a missing
delimiter row, or a line long enough to wrap badly in a diff. Those reach a reader, and a
reviewer spends attention on them instead of on the content.

So this target sits at maturity 7, after the build is clean and after the content exists. It
is the last layer of documentation quality rather than the first.

Three properties decide the score.

1. **It reads every markdown file.** The README is the most read file in a repository and it
   usually sits outside `docs/`. A target scoped to `docs/` misses it.
2. **The rule set is tracked.** A rule set on the command line cannot be read by an editor,
   so a contributor gets one answer locally and another from the target.
3. **Each suppression has a reason.** A disabled rule is a decision. A disabled rule with no
   reason is a finding somebody silenced.

The line length rule is the one most projects disable. That is a reasonable decision for a
repository whose prose wraps at a different column. Say the number rather than disabling the
rule, and the check keeps working.

## Evidence a council should look for

- Every tracked markdown file, inside and outside the docs directory.
- A `docs-lint` target in the `Makefile`, and the exact recipe.
- The path the recipe scans, and which markdown files sit outside it.
- A `.pymarkdown.json`, or a pymarkdown table in `pyproject.toml`.
- A disabled rule list, and whether a reason sits beside each entry.
- The configured line length, and whether it matches the project's own prose width.
- `|| true` or a leading `-` in the recipe.
- A named style guide in the contributing documentation.

## How to pick a level

Count the tracked markdown files, then read what the recipe scans. A target scoped to the
docs directory caps the level at 3, and the rationale names the README.

Level 4 needs the tracked rule set. Name the file.

Level 5 reads each disabled rule. A disabled rule with no reason is evidence against it, so
quote one. Then look for a named style guide. A repository that states its prose standard,
such as a plain English standard, meets the last requirement.
