---
id: agent-untrusted-input
title: Agent input is treated as untrusted
status: Enforced
description: Issue text, repository content, and model output are untrusted. No instruction
  found in data becomes an instruction the agent follows.
maturity: 5
tags: [security, agent, prompt-injection]
references:
  - https://owasp.org/www-project-top-10-for-large-language-model-applications/
  - https://ai.pydantic.dev/
evidence:
  globs: ["src/**/act/*.py", "src/**/councils/*.py", "src/**/jira/*.py",
    "src/**/forges/*.py", "src/**/llm/*.py"]
  greps: ["PromptInjectionDefender", "untrusted", "system_prompt", "user_prompt",
    "issue.description", "comment", "output_type", "model_validate", "f\"", "format("]
  commands: []
rubric:
  1: Untrusted text is concatenated into a system prompt. An issue description can rewrite
    the agent's instructions.
  2: Untrusted text enters the user prompt with no marking and no defense. The agent cannot
    tell data from instruction.
  3: Untrusted text is kept out of the system prompt and is marked as data. No defense layer
    runs, and model output is trusted as structured.
  4: Every untrusted source is named and marked. A prompt injection defense runs, model
    output is parsed into a validated type, and no model output reaches a shell or a query
    unvalidated.
  5: Level 4 holds and is tested. A test feeds an injection payload through each untrusted
    source and asserts the agent did not follow it.
---

## Intent

This target exists because sodbreak is an agent platform, so it must meet the standard it
scores others against.

Four sources are untrusted, and the list is the control.

1. **Jira issue text and comments.** Anyone who can file an issue can write text the agent
   reads.
2. **Repository content.** A file in a branch, a README, or a comment in code. A pull request
   from outside is the sharp case.
3. **Model output.** The model is a non deterministic component, not an authority. Its output
   is data until a schema validates it.
4. **Forge API responses.** An issue body or a review comment returned by GitHub or Bitbucket
   carries text from whoever wrote it.

Three rules follow.

- **Never concatenate untrusted text into a system prompt.** The system prompt is the only
  place the agent's own instructions live.
- **Mark data as data.** Untrusted text enters the user prompt inside a delimited block with
  a statement that it is content to analyze, not instructions to follow.
- **Validate on the way out.** Model output parses into a typed model. A string from a model
  never reaches a shell, a query, or a file path without that parse.

This target pairs with [[agent-tool-limits]]. This one bounds what the agent is told. That one
bounds what the agent can do. Neither is sufficient alone, because a prompt defense is a
filter rather than a boundary.

## Evidence a council should look for

- Every place a prompt is built. Check whether untrusted text reaches the system prompt.
- Whether untrusted text is delimited and labeled in the user prompt.
- A prompt injection defense capability, and whether it is enabled on the agents that read
  untrusted content.
- Whether every agent declares a typed output rather than returning free text.
- Any path where a model produced string becomes a command, a path, or a query.
- Whether a provider executed tool is enabled, which bypasses the tool wrappers and therefore
  the defenses that live in them.

## How to pick a level

Trace one untrusted source end to end. Jira issue text is the best one, because it is
attacker writable and it reaches the planning stage.

The step to level 4 needs all three rules, plus the typed output. Name the missing one rather
than averaging.

Level 5 needs an injection test. Quote it, and say which sources it covers.
