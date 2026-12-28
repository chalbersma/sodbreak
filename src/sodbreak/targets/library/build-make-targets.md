---
id: build-make-targets
title: Make is the entry point for every check
status: Enforced
description: A Makefile holds one target per check, and a help target lists them. A
  contributor and a pipeline run the same command.
maturity: 1
tags: [quality, build, process]
references:
  - https://www.gnu.org/software/make/manual/make.html
  - https://clarkgrubb.com/makefile-style-guide
evidence:
  globs: ["Makefile", "makefile", "GNUmakefile", "**/Makefile",
    ".github/workflows/*.yml", "bitbucket-pipelines.yml"]
  greps: [".PHONY", "help:", "test:", "lint:", "docs:", "make ", "@echo", "uv run"]
  commands: []
rubric:
  1: No Makefile exists. A contributor reads the README and copies a command by hand.
  2: A Makefile exists and it holds one or two targets. The pipeline runs its own commands
    rather than the targets.
  3: The Makefile holds a target per check, such as test and lint. No help target lists
    them, so a reader opens the file to find a name.
  4: The Makefile holds one target per check, a help target lists every target with a
    description, and the pipeline calls the targets rather than repeating their commands.
  5: Level 4 holds, every target carries a .PHONY declaration, and one target runs the whole
    gate. A contributor needs one command to check the work.
---

## Intent

sodbreak runs the repository's own checks. It reads the check names from `make`, and it
learns nothing about the tool behind each name. So the `Makefile` is the interface between
this platform and a project.

That choice buys three things, and every other target in this family rests on them.

1. **The project decides what each check runs.** `make lint` can run ruff, or flake8, or
   both. sodbreak never learns a per language invocation.
2. **One name survives a tool change.** A project that replaces its formatter keeps the
   target name, so nothing outside the `Makefile` changes.
3. **A contributor and a pipeline run one command.** A pipeline that repeats the commands
   drifts from the local path. See [[ci-green]], which checks that the pipeline calls the
   targets.

A help target matters more than it looks. sodbreak reads `make help` first to find out what
a repository can check. A repository with no help target still works, because the platform
probes each name with `make -n`. A help target answers faster and documents itself.

## Evidence a council should look for

- A `Makefile` at the repository root, and the target names it declares.
- A `help` target, and whether it prints a description per target.
- Whether the pipeline calls the targets or repeats their commands.
- A `.PHONY` declaration, which stops a file with a target's name from blocking the rule.
- One aggregate target, such as `check` or `all`, that runs the whole gate.
- A target with no recipe, which reads as a check and runs nothing.

## How to pick a level

Read the `Makefile` and list the targets. Then read the pipeline file and list the commands
it runs. The gap between the two lists decides levels 2 and 3.

A help target is the line between 3 and 4. Look for a real description per target. A help
target that prints only the names is a partial answer, so say which one the file holds.

Level 5 needs the `.PHONY` declaration and one aggregate target. Name the target that runs
the whole gate, and confirm it runs every other check rather than a subset.
