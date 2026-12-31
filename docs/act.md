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
    RequireVerification(max_attempts=2, verification_commands=checks.verification_patterns()),
    ToolOutputLimits(),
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

### A project secret stays out of every record

A project owner can mark a secret for the sandbox, and the value then reaches the container
as an environment variable through the same `docker_args` the mounts use. The Jira token and
the forge token never do. They run on the host, in the client and the push, and the sandbox
has no use for them. See [project secrets](projects.md#secrets).

The owner also says which runs the value reaches. `sandbox_capability` takes the kind of
run it is building a container for, `cycle` for the Act stage, its repair pass, a turn, and
a rebase, `ops` for an ops errand, and `planning` for a report or tickets errand, and
`Settings.sandbox_values(use)` hands over the secrets marked for that kind alone. The
redactor reads every sandbox secret whatever the run, because a value that could have
reached any container is worth stripping from every record.

Three things keep an exposed value inside the container.

1. `FileSystem` carries `denied_patterns` for `.env`, `.env.*`, `*.pem`, `*.key`, `secrets*`,
   and `/run/secrets/**`, so those files are unreadable rather than only unwritable. The
   harness default protects them from a write and leaves them readable, and a readable `.env`
   is a credential in the message history.
2. A `ToolGuardrail` joins the capability list whenever a secret is exposed. It reads every
   tool result before the model does and replaces each known value with `[REDACTED:NAME]`.
   It redacts rather than refuses, because the tool has already run and refusing the result
   would lose the work while teaching nothing.
3. The executor redacts its result against the same values before it returns, and the
   conversation store redacts every entry line before it appends it. So the stage record,
   the transcript blob, and the saved history never hold a value, whatever route it took.

A value shorter than six characters is never redacted, because it would also match ordinary
text and blank out the transcript. The local workspace gets no value at all, because the
agent then runs in this process's own environment and nothing should widen that.

### An ephemeral Job is its own boundary

In the chart's `cronjob` mode there is no daemon to reach and no socket to mount. Each unit
of work runs in its own Kubernetes Job, the Job runs `act.sandbox = local`, and the pod is
the boundary: single purpose, gone with the unit, no service account token, a fresh clone in
an `emptyDir`, the platform credentials scrubbed from the environment before the first stage,
and an optional NetworkPolicy over its egress. The three protections above apply unchanged.
See [the dispatcher](dispatch.md).

### A worker in a pod still reaches a daemon

The Helm chart runs the worker in Kubernetes, and a pod has no docker daemon. So
`worker.dockerSocket.enabled` mounts the node's `/var/run/docker.sock` into the worker
container, and `make cluster-up` forwards your own socket into the k3d node. The daemon the
worker reaches is therefore the one on your machine, and the sandbox container appears beside
the pod rather than inside it.

The mount rule above becomes a deployment rule there. The daemon resolves every path in
`docker_args`, and that daemon shares nothing with the pod filesystem. So the chart mounts the
host checkout at the identical path on both sides, and `make deploy-local` is what knows the
path. [Deploying](deploying.md) covers the pairing.

A process that reaches that socket can start a privileged container, so it holds root on the
node in practice. The sandbox exists because the allowlist is best effort, and the socket works
against that reason. The chart defaults it off, `values-local.yaml` turns it on, and a shared
cluster should leave it off.

`act.sandbox = "kubernetes"` is the answer for a cluster, and it is still unused.
`KubernetesSandbox` claims a pod from a warm pool and needs no socket. It also accepts no volume
parameter, so the two mounts below have no equivalent, and that branch of `sandbox_capability`
has never run. Until it does, `values-eks.yaml` installs the dashboard alone.

### The mirror needs a mount of its own

A sandbox takes two mounts, and the second one is easy to miss. The working tree is a
`git worktree`, so its `.git` is a file rather than a directory, and the file reads:

```
gitdir: /host/path/var/mirrors/<forge>/<org>/<repo>.git/worktrees/<KEY>
```

That path is absolute, and it names the host. A sandbox that mounts the working tree alone
cannot resolve it, so every git command answers `not a git repository`. The agent then
cannot read a diff, a log, or a status.

One observed run worked that way. The agent fell back to `read_file` and
`grep` across the tree, spent 95% of its token allowance on that, and finished one plan step
out of seven. It diagnosed itself correctly in its own report, which asked the next cycle to
"fix the git worktree pointer".

So `sandbox_capability` mounts the mirror at its own host path, which is the path the
pointer names. `mirror_path` finds it by reading the `commondir` file that git writes inside
every worktree gitdir. An ordinary clone returns `None` and takes one mount, because a clone
keeps its objects under its own `.git`.

:::{note}
The mirror mounts **read only**. The agent never writes there, because
`WorkspaceManager.commit` runs in the worker rather than in the sandbox. Every worktree of
one repository shares that object store, so a read only mount stops one issue from
corrupting the mirror that the others read.
:::

### An errand mounts the working tree read only too

An ops or planning run reads the repository and changes nothing in it. See
[four kinds of work](loop.md#four-kinds-of-work). So `sandbox_capability` and
`build_capabilities` both take a `read_only` flag, and an errand sets it. Three things then
change.

1. **Both mounts go up `:ro`.** The working tree joins the mirror.
2. **The file tools narrow to the read tools.** A model offered a write tool the mount would
   refuse spends its allowance finding that out, and then reports the refusal as the thing
   that blocked it.
3. **`RequireVerification` goes away.** The gate exists to stop a run that edited code from
   ending with no passing check. A run that cannot edit code has nothing for it to judge, and
   leaving it on would hand an errand two attempts at proving something it never claimed.

Everything else is unchanged, and that is the point. The command allowlist, the operator
denylist, the prompt injection defender, the tool budgets, and the loop detector bound an
errand exactly as they bound the Act run. A read only run is a narrower run, not a different
design.

### The container does not outlive the run

`DockerContainer` keeps the container running after the agent run ends, so that a later run
can attach to it. sodbreak does not want that, and two pieces say so.

A saved response names the container that answered it. `ModelResponse.workspace_ref` carries
that name into the stored conversation, and a run that loads the conversation attaches to the
named container rather than starting one. The container that answered a finished cycle is
the wrong one to attach to: `worker.remove_workspace` deletes the worktree the container
mounts, and a bind mount over a deleted directory leaves `/work` pointing at nothing. The
failure reads strangely. `mkdir -p /work` and `cd /work` both pass, and `pwd` fails with
`getcwd() failed: No such file or directory`, so the run dies before its first tool call.
Every manual turn on a finished cycle failed that way.

So `HarnessExecutor.conversation` drops the reference from every response it loads, through
`forget_sandboxes`. The run then starts a container of its own.
`pydantic_ai.ui.UIAdapter.strip_workspace_refs` defaults to `True` for the same reason.

A new container holds what the old one held. The worktree is rebuilt from the mirror at the
branch the cycle recorded, so only uncommitted work is absent, and a cycle that finished has
committed and pushed already.

Nothing attaches to a container once the reference is gone, which makes it garbage. So
`destroy_sandboxes` removes it. Both the Act run and the repair pass call it from a `finally`,
because a run that raised leaves the same garbage as a run that succeeded. Nothing below that
point needs the container: the verification gate ran inside the agent run, the repair pass
starts a container of its own, and the commit runs in the worker through git. A removal the
daemon refuses is logged and swallowed, because the run has already produced its result.
One observed stack held nineteen containers, the oldest ten hours old, each one holding a
bind mount.

## The sandbox image

`act.container_image` names the image a sandbox container runs. The default is
`sodbreak-sandbox:local`, which is the `sandbox` target in `docker/Dockerfile`. Build it
with `make sandbox-build`.

```console
$ make sandbox-build
```

`make legacy-stack-up` runs that target first, so a normal local start needs no extra step.
The image has to exist on the host daemon rather than inside the worker. The worker runs
`docker run` against the mounted socket, so the host is where the daemon looks.

### The worker reads the image before it polls

A bare `docker compose up` skips the sandbox, because the `sandbox` entry sits behind a
compose profile. That is how a host loses the image while every other service starts.

The failure that follows is accurate and useless. The harness quotes the whole `docker run`
failure, which ends in `pull access denied for sodbreak-sandbox` and
`Run 'docker run --help'`. None of that says `make sandbox-build`, so a reader reasonably
concludes the image lives in a registry they cannot reach.

The cost of learning late is the real problem. Act is the third stage, so a cycle that
reaches it has already paid for Improve and Plan.

So `sodbreak worker` reads the image once, before its first poll, and refuses to start when
it is absent. `sodbreak.act.sandbox.sandbox_problem` holds the check, and three properties
keep it cheap.

1. It reads rather than pulls. `docker image inspect` asks the local daemon and opens no
   socket to a registry.
2. It checks only the mode that needs it. `act.sandbox = "local"` starts no container, and
   `act.sandbox = "kubernetes"` pulls in the cluster.
3. It skips a worker that runs no agent. `--executor none`, `--executor dry-run`,
   `--dry-run`, and `--models test` all need no image.

Each fault gets its own message, because each one has its own repair. An absent image names
`make sandbox-build`. An absent `docker` command names the `local` sandbox. A daemon that
never answers says to start Docker, and it does not suggest a build that would not help.

`--skip-sandbox-check` starts anyway. An operator who knows the host better than the check
does needs a way past it.

### Every allowed command has to resolve inside it

This is the one rule the image exists to satisfy, and breaking it costs a cycle with no
clear error. A name that resolves nowhere in the image does not stop the run. The agent
still writes the change. It then fails every acceptance criterion that asks it to run the
tests, and the stage reports `FAILED` beside a real pull request.

That happened. The default used to be `python:3.14-slim-trixie`, which supplied one name on
the list.

Four sources fill the list, and each one is deliberate.

| Command | Source | Why |
| --- | --- | --- |
| `python`, `uv` | `mise.toml` | the platform runs the same versions |
| `git`, `make` | apt, in the `tools` stage | mise packages neither |
| `ls`, `cat`, `head`, `tail`, `wc`, `which`, `grep` | the Debian base | already there |
| `shellcheck`, `hadolint`, `tflint`, `helm`, `cfn-lint`, `pymarkdown` | `mise.sandbox.toml` | see below |
| `pytest`, `ruff` | the target repository, through `uv run` | see below |

`pytest` and `ruff` stay out of the image on purpose. A developer on a uv project runs
`uv run pytest`, and a pinned copy in the image would shadow the version the target
repository locked. So the agent runs the target repository's own copy.

`tests/test_compose.py` holds the allowlist and the image together. Adding a name to
`act.allowed_commands` without adding the tool fails that test.

### The linters, and why the image is the only source for them

The six linters are the one group where the allowlist is not the binding rule. The Act stage
checks its own work by running a `make` target, and a program that `make` starts is a child
process rather than a tool call. The harness gate reads the first token of a tool call, so it
reads `make` and never reads the linter name. One allowlist entry therefore covers every tool
a target runs, and the allowlist cannot supply one of them. Only the image can.

Each one is in the allowlist anyway. The agent then runs a linter against a single file while
it iterates, which costs far less than a whole `make lint` across the repository.

Two of the six come through the `pypi:` backend, because neither has a plain mise registry
entry. That backend carries two consequences worth knowing. The TOML key holds a
`backend:` prefix, so the key is not the binary name. And `pypi:pymarkdownlnt` installs a
command named `pymarkdown`, so the key matches neither the binary nor any registry name.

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

## The verification gate

Nothing used to check the work before the stage committed it. A run that ended without an
error went straight to a commit, a push, and a pull request. One observed run committed code
that broke the linter, and a person found it by reading CI.

`RequireVerification` closes that. It tracks every edit and every check inside the run. A run
that would end after an edit with no passing check gets sent back to its tools with an
instruction. After two redirects it gives up.

`ActResult.unverified` then holds the attempt count and the failed check list.
{meth}`~sodbreak.loop.stages.ActStage.run` reads it before `deliver`, so the stage fails and
commits nothing. The worktree keeps the edits, so a retry under `max_act_runs` loses nothing.
A [repair pass](#a-failed-check-gets-one-repair-pass) runs first and often saves the retry.

### Every check is a `make` target

sodbreak knows nine directives, and it reads nothing else as a check.

| Directive | Tool | Target that asks for it |
| --- | --- | --- |
| `make test` | pytest | `test-runner-pytest`, maturity 1 |
| `make lint` | ruff | `lint-runner-ruff`, maturity 1 |
| `make shellcheck` | shellcheck | `lint-shell-shellcheck`, maturity 2 |
| `make coverage` | coverage | `coverage-gate`, maturity 3 |
| `make tf-lint` | tflint | `lint-iac-terraform`, maturity 6 |
| `make helm-lint` | helm | `lint-iac-helm`, maturity 6 |
| `make cfn-lint` | cfn-lint | `lint-iac-cloudformation`, maturity 6 |
| `make docker-lint` | hadolint | `lint-container-hadolint`, maturity 6 |
| `make docs-lint` | pymarkdown | `docs-prose-linted`, maturity 7 |

[Opinions](opinions.md) says why `make` is the only accepted shape. The short reason is that
the gate reads the first token of a command, so one allowlist entry covers every tool a
recipe runs.

### Discovery runs inside the sandbox, never on the host

A `Makefile` is a script, and the agent can write it. The worker runs on the host. So
{func}`~sodbreak.act.checks.discover` starts one throwaway container, mounts the working tree
read only, and reads the targets from inside it. This is the same hazard that put
`--no-verify` and an empty `core.hooksPath` in the commit path.

One container answers two readers, separated by a marker line.

1. `make help`, parsed loosely. The first token of each line, with the ANSI codes stripped
   and a trailing colon removed. sodbreak's own help target pads to 16 columns and colors the
   name. Another repository prints something else.
2. `make -n <target>` per directive. `make -n` prints a recipe and runs none of it, and an
   absent target exits 2. That needs no output convention at all.

The found set is the union of the two. A probe can only add a target that genuinely exists,
and help can only add a target the repository advertises itself.

**A missing target is not a failure.** Nothing warns, and nothing fails. A repository holding
`test` and `lint` alone gets two checks.

The run records an `ActEvent` of type `checks`, holding the found list, the absent list, and
which reader answered. The transcript page renders it, so a person can see why a check did or
did not run. `act_prompt` also names the found targets, which stops the agent from guessing a
target name and poisoning the failed list with a target that never existed.

### Two notes on the behavior

**A wider pattern list never weakens the gate.** The gate is satisfied when at least one
check ran and every recorded check passed. So
{meth}`~sodbreak.act.checks.RepoChecks.verification_patterns` returns the discovered patterns
plus every shipped default, rather than replacing them. Only two of the nine directives match
a shipped default, so the union matters.

**Every token limited run ends unverified.** `WrapUpAtLimits` makes the final request answer
with no tools, and `RequireVerification` does not send that response back. So a run that hits
a ceiling commits nothing. That is the correct outcome rather than a conflict. The stage then
records both `token_limit` and `unverified`, and the retry button raises the ceiling.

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
| A check before the commit | `RequireVerification(max_attempts=2)` |
| Cost ceiling, one repair pass | `UsageLimits(cost_limit=...)` from `repair_limits` |
| Bounded tool output | `ToolOutputLimits()` |

`WrapUpAtLimits` matters more than it looks. A run that reaches a ceiling returns a partial
answer rather than raising, so the stage records what the agent did reach rather than losing
it. `ActResult.stopped` says why the run ended.

That graceful stop has one cost. A token ceiling reached under `WrapUpAtLimits` raises
nothing, so the stage reads `failed` only because the plan steps it did not reach failed.
Nothing in the report says the ceiling was the reason. So the engine writes
`StageRecord.token_limit`, which holds what the stage was allowed, and
`StageRecord.hit_token_limit` compares it against what the stage used. See [the budget
section](loop.md#every-stage-records-what-it-was-allowed).

### A failed check gets one repair pass

A failed gate used to cost a whole second Act run. One observed run spent 1.95M tokens across
33 requests. Throwing that away because `make lint` reported one unused import is a bad
trade.

So the executor runs one small agent instead, right where the gate failed. It runs once per
Act run, and the dollars it may spend are the whole of its freedom.

**It reads a fresh prompt, not the Act history.** A retry continues the saved conversation,
which already carries about 59,000 input tokens per request and an "implement the plan"
persona. The repair agent gets `REPAIR_INSTRUCTIONS`, the failing command names, the shell
rules, the check list, and the plan rationale with the step intents. It does not get the
acceptance criteria or the file lists. It needs the intent of the change, so that it keeps
it, not the instructions that produced it.

**It reads the failing output itself.** Nothing hands it a log. `ActUnverified` carries the
command names and never the output, so the agent runs each named check and reads what comes
back. `git` and `make` are already on `act.allowed_commands`, so this needs no new privilege.
A verdict naming no command means the run edited code and ran no check at all, and the prompt
then asks for every check in the list.

**The gate judges the repair, never the model.** `RepairReport` holds one field, a summary,
and carries no success flag on purpose. The repair agent gets its own `RequireVerification`,
and the verdict that agent earns is the one `ActResult.unverified` reports. A model that
claims a fix while `make lint` still fails gets no commit.

**It saves no conversation.** `ActResult.conversation_id` still names the Act conversation.
Saving the repair context would move {meth}`~sodbreak.models.cycle.Cycle.conversation_id`
onto it, and a later `sodbreak cycle say` would then continue the repair rather than the work.

**It blocks on nobody.** The pass builds its capabilities with `deny_unanswered=True`. An
automatic remedy that waits for a person is not a remedy.

**One transcript holds both runs.** The pass appends a `repair` event naming the model and
the failing commands, its own attempt events, and a `repair_result` event. So the cycle page
reads as one story. The Act run failed the gate, the repair ran, and here is what happened.
`usage` is the sum of the two runs and `tool_calls` concatenates, so the budget charges both
with no second stage record.

**A pass that breaks changes nothing.** The executor catches what the pass raises, logs it,
appends a `repair_stopped` event, and returns the original verdict. The stage then fails
exactly as it did before this feature existed.

**The commit credits it.** A pass that cleared the gate wrote part of what commits, so
`ActResult.repair_model` names the model and `ActStage.message` adds a third
`Co-authored-by` trailer. A pass that never ran reports an empty string, and
{func}`~sodbreak.llm.authors.authors_for` drops an empty value and a repeat. So the trailer
appears only when a repairer worked, and only once when the repairer was also the actor.

The `[models]` table picks the model. A `repairer` key runs the pass on that model, and a
table with no such key falls back to `actor`. An unresolvable `repairer` value falls back the
same way and logs one line, so a typo costs a log line rather than a cycle. `[budget]` holds
the three ceilings, and `repair_run_usd = 0.0` turns the pass off. See
[configuration](configuration.md#the-repair-pass).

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
after zero tool calls. `ToolBudgets` and `DetectLoops` still bound a model that never
learns, so a higher retry count costs a few turns rather than an unbounded run.

### The prompt names the rules, so the agent stops guessing

A retry count buys a model turns. It does not tell the model anything. So a model with no
knowledge of the gate spends every turn discovering it, and then the run ends.

One observed run did exactly that. It wrote `which python3`, then
`command -v python3`, then `ls /work/.venv/bin || echo no-venv`. Three consecutive refusals
exhausted `retries=3` and raised, so the run stopped while the agent was still working out
which commands exist.

So `shell_rules` writes the gate into the prompt, and `act_prompt` puts that section above
the plan. It names four things.

1. Every command in `act.allowed_commands`, by name.
2. Every operator in `act.denied_operators`, with the instruction to write one command per
   call.
3. The `grep`, `list_files`, and `read_file` tools, which search, list, and read without
   touching the shell gate at all.
4. That `pytest` and `ruff` run through `uv run`. The same cycle ran `ruff --version` and
   got `sh: 1: ruff: not found`.

The operator rule matters more than the command rule. A refused command is obvious from its
name. A refused operator is not, because `git status && git log` reads as one ordinary
command to anybody who writes shell.

This changes nothing about what the tools allow. A prompt is not a boundary, and the gate
still refuses whatever it refused before. It changes what the model knows before it writes
its first command, which is a different thing.

The allowlist grew for the same reason. It now carries a second group, `ls`, `cat`, `head`,
`tail`, `wc`, `which`, and `grep`, which the agent reaches for to orient itself. Every one
of those only reads. `find`, `xargs`, `sed`, and `awk` stay out, because each one runs
another program, and the gate reads the first token alone. `find . -exec rm {} \;` would
pass the allowlist on the word `find`.

### Reading a run that failed

A raised run returns no result, so `result.all_messages()` is unreachable. The transcript
would then hold `brief` and `stopped` and nothing else, and the stop detail names the tool
without naming the command. That is what made the cycle above hard to diagnose.

So the run happens inside `capture_run_messages()`, which fills a list as the run proceeds.
`_record_attempts` then pairs each tool call with its outcome and writes an `attempts`
event.

| Field | Holds |
| --- | --- |
| `tool` | The tool name |
| `args` | What the model passed, cut at `ATTEMPT_CHARS` |
| `result` | What came back, including the refusal text |
| `refused` | Whether the tool refused the call |

Every run writes that event, and not only a run that raised. A raise is the rarer failure.
The common one is a run that reports a failed plan step, which raises nothing at all. One
observed run failed that way and recorded tool names alone, so reproducing it by hand was
the only way to read it.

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

### An answered approval resumes the run

An answered approval used to restart Act from zero. The agent then repeated its own work and
asked the same approval again, and only `max_act_runs` stopped it.

`ActStage.approvals` closes that. It reads the answered questions on the work item, keys each
one by its `tool_call_id`, and builds a `DeferredToolResults` mapping. A `yes` becomes
`ToolApproved`. Anything else becomes `ToolDenied` carrying the answer, so the model reads
why a person refused. `ActRequest.deferred_tool_results` carries the mapping, and
`HarnessExecutor.run` passes it to `agent.run`.

A question with no `tool_call_id` contributes nothing. An unanswered one contributes nothing
either. So a resumed run carries only the decisions a person actually made.

This works because the run also carries its conversation. The next section covers that.

## A person can re-open a run

A run that stopped on a failed check, a token limit, or a refused command is not finished. A
person reads the transcript, sees what went wrong, and tells the run what to fix. That is one
more turn on the same conversation rather than a new cycle.

### The conversation lives in both stores

`BlobConversationStore` implements the `pydantic_ai.conversation_store.ConversationStore`
contract over the two stores sodbreak already runs. The split follows the project rule. The
record store holds the small item, and the blob store holds the log.

| Piece | Where it goes |
| --- | --- |
| One `ConversationRecord` | `CYCLE#<cycle_id>` / `CONVERSATION#<conversation_id>` |
| Every `ConversationEntry` | `conversations/<cycle_id>/entries.jsonl` |

One entries file holds every conversation in one cycle, rather than one file per
conversation. The reason is in the contract. `read_entry` and `read_history` take an entry id
and no conversation id, so a per conversation layout would scan every file in the cycle to
find one entry. A per cycle file costs one read, and a cycle holds few conversations.

Three behaviors follow from that layout, and the module docstring states each one.

A write appends the entries first, then the record
: An orphan entry is harmless. A record pointing at a missing entry is a broken history, and
  `read_history` reports it as a `LookupError`.

`expected_revision` maps onto `put_if_unchanged`
: That is the same compare-and-set the lease claim uses. Two writers cannot both win, and the
  loser reads `ConversationConflict`.

A delete leaves the entries
: One file holds every conversation in the cycle, so a delete cannot tell this
  conversation's entries from a sibling's. `MongoConversationStore` documents the same
  behavior for the same reason.

Every run saves a conversation, not only a re-opened one. A first run has to write a history,
or there is nothing to re-open. `StageRecord.conversation_id` names it, and the cycle page
reads that field to decide whether the say form appears.

### A turn differs from a retry in six ways

`CycleEngine.continue_act` runs the turn.

1. It runs Act alone. Improve, Plan, and Observe do not run again.
2. It spends none of `max_act_runs`. That ceiling bounds an autonomous loop rather than a
   person.
3. It reads `budget.turn_tokens` rather than `max_cycle_tokens`. The next section covers why.
4. It writes its own transcript, under the `transcript:continue:<n>` label. The instruction
   is the first event in it, so the log reads as a conversation.
5. It leaves the worktree in place. A person who talks once usually talks twice, and a
   removed worktree would end the conversation.
6. It does not change the cycle status. A turn that fails leaves a finished cycle finished,
   because asking a question must not rewrite the answer to an earlier one. One outcome
   still moves the cycle. A blocked turn waits on an approval, so the cycle reads `blocked`
   until a person answers.

The instruction replaces the built Act prompt. The history already carries the plan, the
shell rules, and the check list, so sending them again would cost tokens and say nothing new.
`MAX_MESSAGE` bounds the instruction, because it costs those tokens on every request of the
turn.

### A turn gets its own token allowance

A cycle that stopped at `max_cycle_tokens` is the one a person most wants to continue. It
also has nothing left by definition, so reading that ceiling refused exactly the turn that
matters. The stage record then named the ceiling and Act never started.

So `CycleBudget.for_turn` reads `budget.turn_tokens` in place of `max_cycle_tokens`, and it
counts no earlier spend against the turn. This extends the reasoning `max_act_runs` already
follows. Both ceilings bound an unattended loop, and a person who types an instruction is
not a loop.

The turn is still bounded, in three ways.

1. `turn_tokens` caps the tokens this turn may use. The provider enforces it, through
   `UsageLimits.total_tokens_limit`.
2. `act_run_usd` caps the dollars the run inside the turn may spend.
3. Nothing starts a turn except a person. Ten turns need ten deliberate asks.

The spend still lands on the stage record, so the cycle total a dashboard reads stays honest.
Only the ceiling this turn is measured against changes. See [the budget
table](configuration.md) for both values.

### Two entry points

```
sodbreak cycle say --cycle <cycle_id> --message "fix the lint error"
```

The CLI runs the turn in process. That suits an operator at a terminal, and it needs no
worker.

The web process cannot do that. A turn runs an agent for minutes and a request answers in
milliseconds. So the cycle page writes the ask to `ContinuationQueue` and returns, and a
worker claims it on the next poll. [The web UI](web.md) covers the form and the panel.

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

### One cycle in the whole design pushes with a force

`WorkspaceManager.push` carries no force by default, and almost every cycle pushes that way.
A cycle that discarded its branch is the one exception.

A discard resets the work branch onto the default branch, so the branch then sits behind the
commit origin holds for it. An ordinary push is a non fast forward, and git refuses it. See
[the retry that throws the branch away](loop.md#a-retry-may-also-throw-the-branch-away) for
why a person asks for that reset.

So `push` takes a `force` keyword, and the forced form sends a lease rather than a bare
force:

```
--force-with-lease=refs/heads/<branch>:<the sha origin held when the mirror last fetched>
```

The lease is the whole safety property. The push lands only while origin still holds the
commit the person chose to discard. A person who pushed a fix to that branch after the last
fetch wins the race. Their push stays, this push fails, and the cycle reports the refusal.
A bare `--force` would take their commit away with no warning.

Three more facts about the force are worth stating plainly.

1. **`guard_branch` still runs first.** A force cannot reach the default branch, because the
   gate refuses the branch by name before the push builds its arguments.
2. **Origin holding no such branch needs no lease.** `push` logs one line and sends a plain
   push. A lease naming a ref that does not exist would refuse every first push.
3. **The cycle carries the request, not the work item.** `CycleEngine.workspace_for` sets
   `Cycle.discarded_commits` the moment it runs the reset, and both `CycleEngine.run` and
   `CycleEngine.continue_act` read it into `StageContext.force_push`. A cycle that discarded
   its branch and then blocked on a question has pushed nothing yet, so its later turn still
   needs the lease. The field never clears for that reason.

A discard opens no new pull request and renames no branch. A forced push updates the open
pull request in place, which is what a reviewer wants.

## Two more details worth knowing

**No provider executed tool is enabled.** A provider executed tool, such as a native web
search, bypasses the harness tool wrappers entirely. It never reaches `ToolGuardrail` or
`ToolOutputLimits`.

**Sub agents stay off.** A sub agent bypasses `Permissions` unless the caller passes
`SubAgents(shared_capabilities=[...])`. `act.sub_agents` is `false`, and `possible_todo.md`
records the wiring that would turn `delegate_task` back on.
