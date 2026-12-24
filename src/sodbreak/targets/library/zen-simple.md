---
id: zen-simple
title: Simple over complex
status: Enforced
description: A function does one thing at a readable size. Branching and nesting stay low
  enough that a reader holds the whole function in mind.
maturity: 1
tags: [style, readability, pep20]
references:
  - https://peps.python.org/pep-0020/
evidence:
  globs: ["src/**/*.py", "pyproject.toml"]
  greps: ["def ", "class ", "if ", "elif "]
  commands: []
rubric:
  1: Several functions run past two hundred lines, or a single function carries more than
    fifteen branches.
  2: Most functions are long. A reader has to scroll to see one function.
  3: Functions are mostly short. A few carry deep nesting or a long chain of conditions.
  4: Every function fits on one screen and stays under four levels of nesting. One
    responsibility per function is the visible pattern.
  5: Level 4 holds, and a linter enforces a complexity ceiling. The configuration names the
    limit, and the build fails above it.
---

## Intent

"Simple is better than complex" names a cost, not a taste. A long function with deep nesting
forces a reader to hold several conditions at once, and a reader who loses track introduces
the next bug.

Two measures track this well enough to score. The first is function length. The second is
nesting depth, which matters more, because each level multiplies the paths a reader has to
consider.

A long function is not automatically complex. A flat sequence of twenty assignments reads
easily. A twelve line function with five nested conditions does not.

## Evidence a council should look for

- The longest function in the package, and its nesting depth.
- A function carrying many `if` or `elif` branches in one body.
- A class holding many methods with no clear grouping.
- A ruff or flake8 configuration naming a complexity limit, such as `mccabe` or `C901`.

## How to pick a level

Quote the longest function and its line count. Then quote its deepest nesting. Judge the
nesting first, because it predicts the reading cost better than the length does.

Level 5 needs a configured ceiling in the repository. A clean codebase with no ceiling sits
at level 4. Do not reward a comment that promises to refactor later.
