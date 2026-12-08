# The Act stage

Act is the one place sodbreak gives a model tools. So it is the one place where a mistake
writes to a disk, runs a command, or reaches a network.

This page says what the gate around those tools is, and why each layer exists. [The cycle
loop](loop.md) says where Act sits in a cycle.

## The contract is the blast wall

`pydantic-ai-harness` is Alpha. Its own documentation says the API may move between minor
releases. So the cycle engine imports `ActExecutor` and never the harness.

```python
class ActExecutor(Protocol):
    name: str

    async def run(self, request: ActRequest) -> ActResult: ...
```

Three properties of that contract carry the design.

The request names the work, not the tools
: `ActRequest` holds the cycle id, the working tree, the plan, the branch, the target
  guidance, and the per run ceiling. It names no capability and no model. An executor picks
  those, so a dry run needs no container.

The result reports what the executor saw, and nothing else
: An executor knows what the model said, what it spent, and which tools it called. It does
  not know what the diff looks like, because git is not its job. The engine asks
  `WorkspaceManager` for the changed files, the diff, and the commits. So `sodbreak.act`
  imports nothing from `sodbreak.forges`.

An approval request is data, not a prompt
: The harness raises `ApprovalRequired` for a command on its ask list. Unhandled, that
  request lands in `DeferredToolRequests`. The executor turns each one into an `ActQuestion`,
  and the engine writes it to the question queue. Nothing waits on a terminal.

Two implementations sit behind the contract. `executor_for` picks one.

`HarnessExecutor`
: Runs a `pydantic-ai` agent with the harness capability list, inside a sandbox.

`DryRunExecutor`
: Walks the same path and calls no model. It writes one note file under `.sodbreak/` that
  lists each plan step with its intent, its targets, and its acceptance criteria.

The dry run is the safe default for an unfamiliar repository. An operator runs a dry cycle,
reads the note in the branch, and then runs for real.

## The capability list

The whole list follows from one line in the harness documentation: the allowlists are best
effort, and they are not a security boundary. So the list layers a sandbox, a path bound, a
command allowlist, a tool budget, a loop detector, and an injection defense. It trusts none
of them alone.

```python
capabilities = [
    DockerContainer(image=..., working_dir="/work", docker_args=["--volume", f"{root}:/work"]),
    FileSystem(root_dir="/work", tools=FILE_TOOLS),
    Shell(
        allowed_commands=act.allowed_commands,
        denied_operators=act.denied_operators,
        default_timeout=act.shell_timeout,
        tools=SHELL_TOOLS,
    ),
    Permissions(mode=act.permissions_mode),
    PromptInjectionDefender(),
    ToolBudgets(total=budget.act_tool_calls_limit),
    DetectLoops(action="error"),
    WrapUpAtLimits(),
]
```

`DenyUnanswered` joins the list for an unattended run, and `StepPersistence` joins it when a
step store directory is configured.

## Five findings that shaped the list

Each one came from reading the installed package rather than the documentation, and each one
changed the design.

**`Coder` is absent on purpose.** `Coder` builds its shell as
`Shell(denied_commands=[], allow_interactive=True)`, which empties the destructive command
denylist by design. A second, restricted `Shell` beside it does not fix that. Both
construct, and the model then holds two shell tools: Coder's unrestricted `shell` and the
restricted one. So this module composes the tools itself and never calls `Coder`.

**An allowlist replaces the shipped denylist rather than joining it.**
`Shell.__post_init__` empties `denied_commands` as soon as `allowed_commands` holds a value,
and the toolset raises `ValueError` when both hold values. So the shipped `rm` and `dd`
denylist is gone, and the allowlist is the only command gate.

**The gate reads one word, so the operator denylist carries the rest.** The harness compares
`shlex.split(command)[0]` against the allowlist and stops there. It does not split a
compound command, so `git status; curl http://elsewhere` passes the allowlist on the word
`git`. `act.denied_operators` is a plain substring test, and it is the only thing that
closes chaining, command substitution, and redirection.

**An empty allowlist means allow everything.** `ActSettings` rejects an empty
`allowed_commands` for that reason. The failure would otherwise be silent and total.

**`KubernetesSandbox` needs an extra.** Importing it without the `kubernetes` extra raises
`ImportError` from deep inside the harness. `sandbox_capability` imports it late and reports
the command that fixes it.

Two layers stay porous even so. `python` and `make` run whatever a file tells them to, and
the agent can write that file. So the allowlist stops an accident, and the sandbox stops the
rest.

## The sandbox

The harness documentation recommends a real sandbox workspace for untrusted work. Act reads
Jira text and repository files, then runs commands. Both are untrusted input. So Act gets a
sandbox, and `act.sandbox` picks which one.

| Value | Capability | Where |
| --- | --- | --- |
| `docker` | `DockerContainer` | the default, and the local path |
| `kubernetes` | `KubernetesSandbox` | in a cluster, with the `cluster` extra |
| `local` | `LocalWorkspace` | no isolation. The module logs a warning. |

A container sees the working tree at `act.working_dir`, and the host sees it at the root
path. The two paths differ, so `sandbox_capability` returns the one `FileSystem` binds to.
`Shell` needs no path, because a command starts in the workspace working directory.

`DockerContainer` exposes no mount parameter, so the bind mount goes through `docker_args`.
That is the documented route.

## The limits, with their option names

The harness answers most of this, so sodbreak writes almost no limit logic.

| Need | Option |
| --- | --- |
| Step ceiling | `UsageLimits(request_limit=..., tool_calls_limit=...)` |
| Token ceiling | `UsageLimits(total_tokens_limit=...)` |
| Cost ceiling, one run | `UsageLimits(cost_limit=...)` |
| Per tool call caps | `ToolBudgets(total=...)` |
| Human approval gate | `Permissions(mode="auto")` |
| Path containment | `FileSystem(root_dir=...)` |
| Command allowlist | `Shell(allowed_commands=[...])` |
| Runaway loop halt | `DetectLoops(action="error")` |
| Graceful stop at a limit | `WrapUpAtLimits()` |
| Untrusted input defense | `PromptInjectionDefender()` |

`WrapUpAtLimits` matters more than it looks. A run that reaches a ceiling returns a partial
answer rather than raising, so the stage records what the agent did reach rather than losing
it. `ActResult.stopped` says why the run ended.

See [configuration](configuration.md) for the `[act]` and `[budget]` tables, and [the cycle
loop](loop.md) for how `CycleBudget` narrows a per run ceiling to what the cycle has left.

## How an approval reaches a person

`Permissions(mode="auto")` asks before a command on its ask list. The shipped list already
covers `git push`, `git reset --hard`, `git clean`, `sudo`, `rm -rf`, `curl`, `wget`, `ssh`,
and a package install. That list fits this platform well.

An ask raises `ApprovalRequired`, and the request lands in `DeferredToolRequests`.
`questions_for` turns each one into an `ActQuestion` carrying the tool call id, because that
id is what makes an answer applicable later. The Act stage writes each question to the
question queue and posts one Jira comment. The cycle then parks with a `running` Act record,
and a resumed cycle returns to Act.

An unattended worker adds `DenyUnanswered`, so the run refuses the command rather than
waiting for a person who is asleep.

## The human gate

The gate sits outside the agent, so no prompt can talk its way past it.

1. The agent runs inside a container sandbox, and it writes only in the working directory.
2. The agent neither commits nor pushes. `WorkspaceManager.commit` writes the commit, so the
   three trailers are guaranteed rather than requested.
3. `WorkspaceManager.push` is platform code, and `guard_branch` refuses the default branch
   by name.
4. The forge layer opens the pull request. A person reviews it. Nothing merges without one.

Step three is the one that matters. `git push` sits on the harness ask list, and an ask is a
prompt rather than a boundary. Taking the push out of the agent's hands makes the gate real.

## Two more details worth knowing

**No provider executed tool is enabled.** A provider executed tool, such as a native web
search, bypasses the harness tool wrappers entirely. It never reaches `ToolGuardrail` or
`ToolOutputLimits`.

**Sub agents stay off.** A sub agent bypasses `Permissions` unless the caller passes
`SubAgents(shared_capabilities=[...])`. `act.sub_agents` is `false`, and `possible_todo.md`
records the wiring that would turn `delegate_task` back on.
