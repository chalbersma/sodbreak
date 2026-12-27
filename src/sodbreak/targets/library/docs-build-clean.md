---
id: docs-build-clean
title: The documentation builds clean
status: Enforced
description: Sphinx builds the site with warnings as errors. Every public class and method
  carries a docstring, and the build runs in CI.
maturity: 3
tags: [quality, documentation]
references:
  - https://www.sphinx-doc.org/
  - https://myst-parser.readthedocs.io/
evidence:
  globs: ["docs/**/*.md", "docs/**/*.rst", "docs/conf.py", "Makefile",
    ".github/workflows/*.yml", "src/**/*.py"]
  greps: ["sphinx-build", "-W", "keep-going", "autodoc", "automodule", "docstring",
    "\"\"\"", "myst", "toctree", "nitpicky"]
  commands: ["uv run sphinx-build -W --keep-going -b html docs docs/_build/html"]
rubric:
  1: No documentation build exists. A reader has the README and the source.
  2: A documentation build exists and it emits warnings. A broken reference or an orphan page
    goes unnoticed.
  3: The build succeeds and warnings are not errors. Most public API carries a docstring.
  4: The build runs with warnings as errors, every public class and method is documented,
    and the build runs in CI on every change.
  5: Level 4 holds, and the documentation explains the system rather than listing it.
    Diagrams render from tracked sources, the command line help is generated, and every
    guide page is reachable from the index.
---

## Intent

A documentation build with warnings is a build with no signal. One new warning hides in the
noise of forty old ones, so the useful configuration is `-W`, which turns a warning into an
error.

Four properties matter.

1. **Warnings are errors.** `sphinx-build -W --keep-going` fails the build and still reports
   every problem in one pass.
2. **Coverage of the API.** Every public class and method carries a docstring, and autodoc
   renders it. A private helper does not need one.
3. **It runs in CI.** A local-only build goes stale within a week.
4. **It explains something.** Generated API pages are a reference, not an explanation. A
   guide page says why the design is the way it is.

The fourth property is the one a reader notices. It is also the hardest to score, which is
why it sits at level 5 rather than in the passing band.

This target asks whether the site builds. [[docs-prose-linted]] at maturity 7 asks whether
the markdown itself lints. Read the two together rather than as a duplicate. Sphinx catches
a broken reference and an orphan page. It accepts an inconsistent heading level and a
malformed table, which a markdown linter rejects.

## Evidence a council should look for

- The build command, and whether it carries `-W`.
- The build output, from running the command.
- Public classes and methods with no docstring.
- Whether the docs build runs in CI.
- Diagram sources in a tracked directory, referenced from a page rather than inlined.
- Orphan pages, which a reader cannot reach from the index.
- Generated command line help, rather than hand copied help text that drifts.

## How to pick a level

Run the build. The exit code and the warning count decide levels 2 through 4 directly.

A passing build with a long suppression list needs a closer read. A suppression with a
written reason is acceptable. A blanket suppression is a warning count hidden rather than
fixed, so say which it is.

Level 5 needs a guide page that states a design reason. Quote one sentence from it.
