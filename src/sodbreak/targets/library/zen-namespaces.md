---
id: zen-namespaces
title: Namespaces are a good idea
status: Enforced
description: Each module has one subject. The public surface is declared, and a name says
  which module it belongs to.
maturity: 2
tags: [style, structure, pep20]
references:
  - https://peps.python.org/pep-0020/
evidence:
  globs: ["src/**/*.py", "src/**/__init__.py"]
  greps: ["__all__", "import *", "global ", "import"]
  commands: []
rubric:
  1: Wildcard imports and module level mutable state blur every boundary. A name could
    come from anywhere.
  2: No wildcard import remains. Modules hold unrelated subjects, and no module declares a
    public surface.
  3: Each module has one subject. A few modules declare __all__, and the rest leave the
    surface implicit.
  4: Every module has one subject and declares __all__. A package __init__ re-exports the
    names its callers need, and nothing else.
  5: Level 4 holds, and no module level mutable state exists. A dependency between two
    modules runs one way, so the import graph holds no cycle.
---

## Intent

"Namespaces are one honking great idea" is the last line of PEP 20, and it carries the most
practical weight. A namespace is how a reader answers "where does this name live" without a
search.

Three things make a namespace real.

1. One subject per module. A module named `storage` holds storage, not storage and logging.
2. A declared surface. `__all__` says which names a caller may use, so the rest can change.
3. No shared mutable state at module level. A module global that two modules write turns two
   namespaces into one.

A package `__init__` that re-exports the names its callers need is a namespace doing its job.
One that re-exports everything is a wildcard import with extra steps.

## Evidence a council should look for

- Whether each module under `src/` declares `__all__`.
- A module whose name covers two unrelated subjects.
- A module level mutable value, such as a list or a dict, that more than one module writes.
- An import cycle between two modules.

## How to pick a level

Quote one module that declares `__all__` and one that does not. Count both, because the share
decides levels 3 and 4.

Level 5 needs no module level mutable state. A module level constant is fine. A module level
cache is not, unless it carries a lock and a docstring explaining it.
