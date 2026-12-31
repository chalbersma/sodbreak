# The prompt library

Every instruction a council member reads lives here. One directory is one **prompt type**,
and the directory name **is** the prompt type.

```
prompt_library/
└── <prompt_type>/
    └── prompt.md      # the instruction text, with {placeholders}
```

`sodbreak.councils.prompts` reads this directory. `load_prompt(name)` returns the raw text.
`render(name, **values)` fills the placeholders. Both cache, so an edit needs a process
restart to take effect.

## Why the text sits in a file

1. A person can reword a persona without touching Python. The council wording is the thing
   the experiment varies most, and a diff of one markdown file reads better than a diff of a
   string literal.
2. The text gets a content hash. `library_digest()` covers every file, and the verdict cache
   key folds it in. So a persona edit invalidates a cached verdict rather than carrying a
   stale judgment forward. See `sodbreak.councils.cache`.
3. The prompt and the output model stay apart. pydantic-ai validates each reply against a
   pydantic model in code, so no schema file sits beside the prompt and nothing can drift.
   The reviewinator library this follows pairs each `prompt.md` with a
   `schema.jsonschema`, because it validates JSON by hand.

## What does not live here

A one line item renderer stays in code, beside the model that supplies its fields. The line
``- `m1` picked level 3, citing src/app.py:9`` is coupled to the ballot field names, so a
file would only move the coupling somewhere a reader cannot see it. The rule is: this library
holds the instruction prose a person would reword.

Two data renderers in `sodbreak.councils.meta` still carry a sentence of instruction each,
such as "These targets already pass. Do not break them." Those sentences are candidates to
move later. `possible_todo.md` records that.

## Adding a prompt type

1. Create `prompt_library/<new_type>/prompt.md`.
2. Call `render("<new_type>", ...)` from the code that asks the question.

No registration happens anywhere. `prompt_names()` discovers a type by its directory.

## Placeholders

A placeholder uses `str.format` syntax, so `{title}` takes the value the call site passes.
Two rules keep the files safe to edit.

- Write no format spec. The code formats a number before it passes one, so a file never
  carries `{confidence:.2f}`.
- Write no bare brace. A literal `{` would start a placeholder. A code fence holding JSON
  needs doubled braces, so avoid one here.

A missing value raises `PromptError` naming the prompt type and the placeholder, rather than
reaching a model as the literal text.

## The prompt types

A dotted name belongs to the type before the dot. `brief.previous` is one block inside
`brief`, and the code picks between `brief.previous` and `brief.no-previous`.

| Type | Read by | Produces |
| --- | --- | --- |
| `persona` | every assessment member | the shared persona, and the default |
| `persona.fast` | a `*.fast` role | the quick reader |
| `persona.deep` | a `*.deep` role | the one that traces a call path |
| `persona.contrarian` | a `*.contrarian` role | the one that argues the other case |
| `persona.planner` | a `planner.*` role | the plan writer |
| `brief` | round one of an assessment council | one ballot |
| `brief.previous` | `brief`, when a verdict exists | the direction ask |
| `brief.no-previous` | `brief`, on a first cycle | the direction ask |
| `discussion` | a later round | a revised ballot |
| `discussion.no-others` | `discussion`, when every other member failed | the empty case |
| `nomination` | the election | one vote for president |
| `verdict` | the elected president | the reasoning and the recommendations |
| `verdict.previous` | `verdict`, when a verdict exists | the direction ask |
| `plan.scope.framework` | `plan.draft` and `plan.merge`, with no issue | what the cycle is for |
| `plan.scope.ticket` | `plan.draft` and `plan.merge`, with an issue | what the cycle is for |
| `plan.scope.ticket.no-targets` | `plan.scope.ticket`, with no `sbstandard:` label | the empty targets rule |
| `plan.draft` | round one of the meta council | one plan draft |
| `plan.revision` | a later meta round | a revised draft |
| `plan.revision.no-others` | `plan.revision`, when no other draft arrived | the empty case |
| `plan.nomination` | the meta election | one vote for president |
| `plan.merge` | the elected meta president | the merged plan |
| `plan.rejection` | `plan.draft` and `plan.merge`, when a person rejected an earlier cycle | the rejection notes |
| `plan.branch` | `plan.draft` and `plan.merge`, when the branch already holds work | what the branch holds and what earlier runs reported |
| `pr.ask` | the worker, for a `pr` ask | the framing around the person's words |
| `summary.day` | the weekly Jira summary, once per day of rows | the issue, the day, and every row of that day, for one paragraph |

## Editing a persona changes the measurement

A persona edit changes what the council is. It invalidates the cached verdicts, and it makes
a sweep result from before the edit a different experiment. Record the edit, and rerun the
sweep before you compare its numbers to an older table.
