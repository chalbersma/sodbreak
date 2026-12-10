---
id: owasp-a05-injection
title: Injection
status: Enforced
description: Untrusted input never joins a query, a command, or a template by string
  building. Every interpolation is parameterized or escaped.
maturity: 3
edition: "2025"
tags: [security, owasp, injection]
references:
  - https://top10.owasp.org/2025/
  - https://top10.owasp.org/2025/A05_2025-Injection/
evidence:
  globs: ["src/**/*.py", "src/**/templates/**/*.html"]
  greps: ["execute(", "f\"SELECT", "f\"INSERT", "% (", ".format(", "subprocess",
    "shell=True", "os.system", "eval(", "| safe", "Markup(", "KeyConditionExpression"]
  commands: []
rubric:
  1: Untrusted input reaches a query or a shell command through string building, with no
    escaping anywhere.
  2: Most queries are parameterized. One path still formats input into a query or runs a
    shell with shell=True.
  3: Queries are parameterized and commands take an argument list. A template still renders
    untrusted input through a filter that disables escaping.
  4: Every interpolation is parameterized or escaped. No shell=True on a command carrying
    input. Autoescaping is on, and no template marks untrusted input as safe.
  5: Level 4 holds, and a test covers it. A test passes an injection payload through each
    boundary and asserts the payload is treated as data.
---

## Intent

Injection covers every place where untrusted input crosses from data into code. The query is
the famous case, and it is not the only one.

Four boundaries matter in a Python service.

1. **The database query.** Parameterize. Never format a value into the statement text.
2. **The shell command.** Pass an argument list and leave `shell=True` off. With
   `shell=True`, a semicolon in an input becomes a second command.
3. **The template.** Keep autoescaping on. A `| safe` filter on untrusted input is a
   cross site scripting bug.
4. **The expression evaluator.** `eval` and `exec` on anything but a literal.

The 2025 edition folds some neighboring issues into this category, so read a formatted
expression of any kind as in scope, including a query built for a document store.

## Evidence a council should look for

- Every `execute` call, and whether the statement text holds a formatted value.
- An f-string or `.format` that builds a statement, a filter expression, or a command.
- `subprocess` with `shell=True`, or `os.system` at all.
- A template using `| safe` or `Markup`, and where that value came from.
- Whether a query to a document store or a search index interpolates input.

## How to pick a level

A formatted string in a query is a finding even when the value looks safe today. Quote the
file and the line. Then say where the value comes from, because a value from a literal is a
different finding than a value from a request.

Watch for the near miss. A helper named `safe_query` that formats its argument is the most
common way a project looks parameterized and is not. Read the helper, not its name.

Level 5 needs a test that sends a payload. Quote it.
