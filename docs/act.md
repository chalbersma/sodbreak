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

## The sandbox image

`act.container_image` names the image a sandbox container runs. The default is
`sodbreak-sandbox:local`, which is the `sandbox` target in `docker/Dockerfile`. Build it
with `make sandbox-build`.

```console
$ make sandbox-build
```

`make stack-up` runs that target first, so a normal local start needs no extra step. The
image has to exist on the host daemon rather than inside the worker. The worker runs
`docker run` against the mounted socket, so the host is where the daemon looks.

### Every allowed command has to resolve inside it

This is the one rule the image exists to satisfy, and breaking it costs a cycle with no
clear error. `act.allowed_commands` names six commands. A name that resolves nowhere in the
image does not stop the run. The agent still writes the change. It then fails every
acceptance criterion that asks it to run the tests, and the stage reports `FAILED` beside a
real pull request.

That happened. The default used to be `python:3.14-slim-trixie`, which supplies one of the
six. Cycle `cy-20261226T115923-26d7c1` is that failure on the record.

Three sources fill the list, and each one is deliberate.

| Command | Source | Why |
| --- | --- | --- |
| `python`, `uv` | `mise.toml` | the platform runs the same versions |
| `git`, `make` | apt, in the `tools` stage | mise packages neither |
| `pytest`, `ruff` | the target repository, through `uv run` | see below |

`pytest` and `ruff` stay out of the image on purpose. A developer on a uv project runs
`uv run pytest`, and a pinned copy in the image would shadow the version the target
repository locked. So the agent runs the target repository's own copy.

`tests/test_compose.py` holds the allowlist and the image together. Adding a name to
`act.allowed_commands` without adding the tool fails that test.

### What else the image carries

The image installs `ripgrep` from `mise.sandbox.toml`. The harness runs `rg` inside the
workspace for its `grep` and `list_files` tools. Without it both fall back to a POSIX
command, which drops the ripgrep file type filter and some ignore file rules. The agent
reads code with those two tools, so the fallback costs it accuracy. `rg` needs no entry in
`allowed_commands`, because `FileSystem` runs it directly rather than through `Shell`.

It also sets `safe.directory` for every path. git refuses a repository owned by another
uid, and it reports `detected dubious ownership`. The mounted worktree belongs to the host
user whenever the worker runs on the host. The agent runs `git status` and
`git diff --check`, so the refusal would cost it a plan step.

The container runs as root. The worker mounts the worktree with `--volume <root>:/work`,
and that tree belongs to whichever user the worker runs as. A second uid inside the sandbox
could not write the files it was started to change. Root buys nothing extra here, because
the agent already owns the whole container, and the container is the boundary.

### Why it is not the worker image

Two reasons, and the second is the one that matters.

The worker image puts `/app/.venv/bin` first on PATH. So `uv run pytest` inside another
repository could resolve sodbreak's own pytest against that repository's code.

And the container is the boundary the harness documentation asks for. An image holding the
platform's code is the wrong thing to hand an agent that reads Jira text.

The sandbox image also lets the target repository pick its own interpreter, which the other
images must not do. A repository pinned to 3.12 would fail every `uv run` otherwise. So the
`sandbox` stage clears `UV_PYTHON` and sets `UV_PYTHON_DOWNLOADS=automatic`, and no other
stage does either.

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

## A refused command is not a failed run

`Shell` refuses a command for several ordinary reasons. A command outside
`act.allowed_commands` gets refused, and so does one holding an operator in
`act.denied_operators`, such as `&&` or `>`. A model that writes `cd src && pytest` gets
refused and has done nothing wrong yet. It needs a turn to read the refusal and write two
commands instead.

The retry count decides whether it gets that turn. `HarnessExecutor` sets `retries=3`. At 1
the second refusal raised `UnexpectedModelBehavior` and ended the cycle with no commit,
which cycle `cy-20261226T213824-454366` did after zero tool calls. `ToolBudgets` and
`DetectLoops` still bound a model that never learns, so a higher retry count costs a few
turns rather than an unbounded run.

### Reading a run that raised

A raised run returns no result, so `result.all_messages()` is unreachable. The transcript
would then hold `brief` and `stopped` and nothing else, and the stop detail names the tool
without naming the command. That is what made the cycle above hard to diagnose.

So the run happens inside `capture_run_messages()`, which fills a list as the run proceeds.
The failure path pairs each tool call with its outcome and writes an `attempts` event.

| Field | Holds |
| --- | --- |
| `tool` | The tool name |
| `args` | What the model passed, cut at `ATTEMPT_CHARS` |
| `result` | What came back, including the refusal text |
| `refused` | Whether the tool refused the call |

The `stopped` event also carries `tool_calls`, so a reader can tell a model that never
started from one that tried and got refused every time.

:::{note}
Reading `refused` takes care. In pydantic-ai 2.79.0 a `ModelRetry` from a tool arrives as an
ordinary `ToolReturnPart` holding a `retry` value, and not as a `RetryPromptPart`. A check on
the part type alone reports every refused `shell` call as a plain result.
:::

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
