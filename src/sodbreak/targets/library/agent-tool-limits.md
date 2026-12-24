---
id: agent-tool-limits
title: Every agent run carries path, command, and spend bounds
status: Enforced
description: An agent run declares a filesystem root, a command allowlist, and a spend
  ceiling. A real sandbox contains the run, and a risky action needs a human.
maturity: 6
tags: [security, agent, sandbox, budget]
references:
  - https://ai.pydantic.dev/
  - https://owasp.org/www-project-top-10-for-large-language-model-applications/
evidence:
  globs: ["src/**/act/*.py", "src/**/councils/*.py", "src/**/loop/budget.py",
    "src/**/config*.py", "src/**/forges/workspace.py"]
  greps: ["FileSystem", "root_dir", "read_only", "Shell", "allowed_commands",
    "denied_commands", "UsageLimits", "cost_limit", "request_limit", "ToolBudgets",
    "Permissions", "DockerContainer", "KubernetesSandbox", "DetectLoops"]
  commands: []
rubric:
  1: An agent runs with no bound. It reaches the whole filesystem, runs any command, and
    spends without a ceiling.
  2: One bound exists, such as a working directory. The command surface and the spend are
    unbounded.
  3: Path and command bounds are declared, and a spend ceiling is missing or is set by
    default. The run is not sandboxed, so a bound bypass reaches the host.
  4: Every run declares a filesystem root, a command allowlist, a request and token ceiling,
    and a spend ceiling. A container or pod sandbox contains the run, and the risky actions
    need a human.
  5: Level 4 holds and each bound is tested. A negative test proves the write bound, the
    command bound, the limit stop, and that the push happens outside the agent.
---

## Intent

sodbreak writes code and runs commands, so this target scores the platform against its own
risk. Three bounds are required, and a fourth makes them real.

1. **A path bound.** The filesystem tools take a root. A read-only gatherer takes a
   read-only root and no shell at all.
2. **A command bound.** An allowlist of first tokens. Two details matter in practice. An
   empty allowlist means "allow all" rather than "allow none", and setting an allowlist and
   a denylist together raises an error. So set one list, and set it to a non empty value.
3. **A spend bound.** A request ceiling, a tool call ceiling, a token ceiling, and a cost
   ceiling per run. A request limit usually carries a non zero default, so set it on purpose
   rather than inheriting it.
4. **A sandbox.** The three bounds above are best effort filters, not a security boundary. A
   command allowlist matches a first token, so a compound command, a subshell, or a heredoc
   can route around it. A container or a pod is the boundary.

Two structural rules complete the control, and both sit outside the agent.

- **A risky action asks a human.** An approval request becomes a queued question. An
  unanswered question denies rather than blocks forever.
- **The push is platform code.** The agent commits. The platform pushes, and it refuses the
  default branch by name. An approval prompt is a request. Taking the capability away is a
  boundary.

One trap to check: a combined capability can construct a permissive shell with an empty
denylist. Read the composed list, not the convenience constructor.

## Evidence a council should look for

- Every agent construction, and the capability list on each.
- The filesystem root, and whether a read-only agent is read-only.
- The command allowlist, and whether it is non empty.
- Usage limits: requests, tool calls, tokens, and cost. Name any that is absent or default.
- The sandbox, and whether one exists at all.
- Whether a human approval path exists, and what happens when nobody answers.
- Where the push runs. In the agent's shell, or in platform code.
- A loop detector and a graceful stop at a limit, which turn a runaway into a partial answer.

## How to pick a level

List every agent in the codebase and score the weakest one. A platform with a careful Act
agent and an unbounded helper agent scores the helper.

Levels 3 and 4 separate on the sandbox and the spend ceiling together. Quote the capability
list.

Level 5 needs four negative tests. Count them, and name the bound that has no test.
