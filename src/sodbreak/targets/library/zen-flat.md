---
id: zen-flat
title: Flat over nested
status: Enforced
description: The package layout stays shallow, and control flow returns early rather than
  nesting deeper.
maturity: 1
tags: [style, structure, pep20]
references:
  - https://peps.python.org/pep-0020/
evidence:
  globs: ["src/**/*.py", "src/**/__init__.py"]
  greps: ["return", "continue", "raise", "else:"]
  commands: []
rubric:
  1: The package nests four or more levels deep, and control flow nests to match.
  2: The layout is deep, or several functions use a nested if-else chain where an early
    return would do.
  3: The layout is two or three levels deep. Some functions still nest where they could
    return early.
  4: The layout is shallow and purposeful. Functions return early, and the happy path reads
    as the last block rather than the innermost one.
  5: Level 4 holds, and each package level earns its place. The package docstring says what
    the level groups, so a reader knows where a new module belongs.
---

## Intent

"Flat is better than nested" applies twice over. It applies to the package tree, and it
applies to control flow inside a function.

A deep package tree makes a reader guess which level holds a given concern. A deep
conditional makes a reader track which branch they are in. Both costs are paid on every
read.

The usual fix for control flow is the guard clause. Check the failure case, return or raise,
and let the happy path run unindented at the end of the function.

## Evidence a council should look for

- The depth of the package tree under `src/`.
- Whether each package level carries a docstring that says what it groups.
- A function whose happy path sits in the innermost block of a nested if-else chain.
- A function that could replace a nested condition with an early return.

## How to pick a level

Quote the deepest path under `src/` and the deepest nested function you find. A package that
is shallow by accident still counts as shallow.

Level 5 asks for intent, which means a docstring on each package naming what belongs there.
An empty `__init__.py` at every level sits at level 4 at best.
