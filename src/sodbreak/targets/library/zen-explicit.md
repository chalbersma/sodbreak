---
id: zen-explicit
title: Explicit over implicit
status: Enforced
description: Code states what it does. A reader does not infer behavior from a default, a
  wildcard import, or a name that hides its source.
maturity: 1
tags: [style, readability, pep20]
references:
  - https://peps.python.org/pep-0020/
evidence:
  globs: ["src/**/*.py", "pyproject.toml"]
  greps: ["import *", "except:", "except Exception", "getattr(", "**kwargs", "eval(", "exec("]
  commands: []
rubric:
  1: Wildcard imports, bare excepts, or dynamic attribute access hide what the code does.
  2: No wildcard import remains. A bare except or a broad except Exception still swallows a
    real error.
  3: Imports and exception handling are explicit. Some public functions take **kwargs and
    pass them on untouched.
  4: Every public function names its parameters. A broad except carries a comment naming
    what it catches and why.
  5: Explicit everywhere, and a linter enforces it. The ruff configuration enables the rule
    groups that catch an implicit construct, and the build fails on a violation.
---

## Intent

"Explicit is better than implicit" is the second line of PEP 20. It is a claim about the
reader, not about the writer. A wildcard import saves one line now and costs a search later,
because no reader can tell where a name came from.

Three constructs cause most of the harm.

1. A wildcard import, which hides the source of every name it brings in.
2. A bare `except:` or a broad `except Exception:`, which hides which error occurred.
3. Dynamic attribute access on a name a reader cannot follow, such as `getattr(obj, key)`
   where `key` arrives from configuration.

None of these is always wrong. Each one needs a reason in a comment when it appears.

## Evidence a council should look for

- A wildcard import in any module under `src/`.
- A bare `except:` clause, or `except Exception:` with no comment and no re-raise.
- `**kwargs` on a public function that passes it straight to another call.
- `eval` or `exec` on a value that is not a literal.
- A ruff configuration that enables the rule groups covering these constructs.

## How to pick a level

Quote the file and the line that justifies the level. Level 5 needs a linter configuration
in the repository, not an intention in prose. A project that is clean today and enforces
nothing sits at level 4, because the next commit can undo it.

Count a `except Exception` inside a command line entry point as explicit when it logs the
error and exits with a code. That is a deliberate boundary, not a swallowed error.
