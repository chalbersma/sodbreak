# The cycle loop

One cycle runs four stages in order. Improve scores the project. Plan writes the work. Act
does the work. Observe scores the project again.

This page says how the loop runs one cycle. [Councils](councils.md) says how a stage reaches
a score. [The Act stage](act.md) says how a model gets tools, and why the gate around them
is built the way it is.

```{mermaid} diags/cycle-loop.mmd
```

## The module map

Read the modules in this order.

`loop.engine`
: Walks the stages and owns every record. One state machine, in one place.

`loop.stages`
: Holds what each stage does. A stage reads a context and returns an outcome.

`loop.budget`
: Holds the ceilings. A loop with no spend limit is not a loop a person can leave alone.

`loop.continuations`
: The queue of Act turns a person asked for. The web process writes one, and the worker
  claims it.

`loop.scoring_requests`
: The queue of council runs a person asked for from the targets page. Same shape, same
  claim path.

`loop.errands`
: The two reduced runners. An ops or planning issue runs one phase here rather than four
  stages in the engine.

`forges.workspace`
: Owns every git operation. One bare mirror per repository, one worktree per issue.

`forges.base`
: The pull request contract, plus the branch guard that makes the human gate real.

`jira.queue`
: One epic in front, a lease behind.

`jira.feedback`
: Carries a question to a person, and reads the answer back.

`worker.runner`
: The polling loop. It claims one issue, runs one cycle, and reports the outcome.

## The engine owns the order, and the stages own the work

`CycleEngine` holds no stage logic. A stage holds no ordering and writes no cycle record.
The seam between them is two small types.

`StageContext`
: What a stage reads. The cycle, the settings, the targets, the stores, the workspace, and
  the shared `CycleState` that carries the scorecard and the plan between stages.

`StageOutcome`
: What a stage reports. A status, a summary, the usage, the blob keys, and an error.

So a test runs one stage alone, and the engine holds one state machine rather than four.
`runner_for` maps a stage name onto its runner, and a test replaces that one callable.

## Five rules the engine follows

Each rule answers a question a reader will have.

1. **The engine stops at the first failure.** A plan written from a scorecard that never
   arrived is worse than no plan.
2. **A blocked stage parks the cycle rather than failing it.** The Act record stays
   `running`, and `Cycle.next_stage` counts only `done` and `skipped` as finished. So a
   resumed cycle returns to Act.
3. **A stage record appends, and never replaces.** `CycleBudget.from_cycle` counts the Act
   attempts by counting the Act records. A replaced record would reset that count, and the
   cycle could retry Act forever.
4. **The engine charges the budget, and the stages do not.** One place charges, so nothing
   is counted twice. A stage that runs alone in a test spends nothing.
5. **The workspace survives a failed cycle.** The working tree is the only evidence of what
   the agent did. The engine removes a worktree only when `remove_workspace` is set and the
   cycle finished.

## Improve and Observe share one class

Both stages score the project against the active targets. `ScoringStage` holds the work, and
the two subclasses hold the difference. Improve writes the target state records. Observe
compares the two scorecards and settles the maturity proposal.

One detail matters for the records. A council id is built from the cycle id and the target
id, so Improve and Observe would collide on both. Observe therefore scores under
`<cycle id>-observe`, and the two runs keep separate records and separate blobs.

```python
scoring_cycle_id("cy-20261208", Stage.IMPROVE)  # "cy-20261208"
scoring_cycle_id("cy-20261208", Stage.OBSERVE)  # "cy-20261208-observe"
```

The verdict cache turns off for one case. A cached verdict rests on no fresh judgment, so it
cannot support a promotion. `needs_fresh_scoring` reads the project state, and the engine
drops the cache for the Observe stage of a cycle that could complete a promotion streak.

## The Plan stage serves one source

A cycle has one reason to exist. A person filed a Jira issue, or the maturity framework says
a target fails. `WorkSource` names which, and the work item decides it. A cycle that carries
a work item is a ticket cycle. A cycle that carries none is a framework cycle.

The two stay apart on purpose. A ticket cycle that also planned framework work delivered a
step the repository could not take, and the whole cycle was recorded as failed.

`PlanningInput.allowed` is the gate. It returns every target id a plan step may name.

| The cycle | What a step may name |
| --- | --- |
| No work item | Every failing active target |
| A work item with `sbstandard:` labels | The labelled targets this project holds |
| A work item with no such label | Nothing |

Three rules follow from the table.

1. **A ticket cycle reads the scorecard as a guardrail, not as a backlog.** The prompt says
   so, and the heading reads "The scorecard, for context only".
2. **An untagged ticket cycle writes steps with an empty targets field.** That is correct.
   The step still states its intent and how a reviewer confirms it.
3. **A label opts one ticket into one target.** Write `sbstandard:<target id>` on the issue,
   and a step may then advance that target. See [Jira](jira.md).

`to_plan` enforces the gate. It drops a target outside the allowed set and records a note.
The note names the cause, because the two causes read differently to a reviewer. On a
framework cycle the model invented a target. On a ticket cycle the target exists and the
issue does not cover it.

A label naming a target this project holds no entry for drops, and the stage logs one line.
A person who misspells a label gets a ticket cycle rather than a crash.

**Only a framework cycle may skip.** A framework cycle with every target passing has nothing
to plan, so the stage skips rather than asking a council to invent work. A ticket cycle never
skips, because an issue is work by definition.

Improve and Observe run the same way on both paths. The promotion rule compares a scorecard
before to a scorecard after, so a ticket cycle still needs both.

### Every plan reads what the branch already holds

A cycle that keeps its branch inherits every commit an earlier cycle made. The Act agent
sees them, because it works in the worktree. For a long time the planner did not. It read
the issue, the scorecard, and the targets, so a rerun on an unreset branch planned the whole
feature again from the Jira text. The Act agent then landed on a branch that already held
the feature, found a plan that did not match the code, and marked the steps failed. Six
cycles on one issue did exactly that before anybody noticed.

`PlanStage.inputs` now calls `brief_for` on every cycle, and the result renders into the
planning prompt under `## What the branch already holds`, after the issue and after any
rejection note. The brief carries four things.

- The subjects of the commits the branch holds beyond the default branch.
- The paths the branch changes against the default branch. This list is always complete.
- The diff against the default branch, cut at `BRIEF_DIFF_CHARS`. A branch six cycles deep
  held a quarter of a megabyte, and a council reads the prompt once per member.
- What each earlier Act run on the issue reported: the stage's status and summary, the
  outcome it recorded for every plan step, and the `unfinished` note the agent wrote for
  whoever ran next. The newest `BRIEF_RUNS` are kept.

The prompt tells the council to plan the remaining work from here, to plan nothing the branch
already delivers, and to read the reports as a colleague's notes on the code rather than as
instructions. A first cycle on a fresh branch has no commits and no earlier run, so the
section does not render and the common case costs nothing. A git failure logs one line and
the brief goes on with the earlier runs alone. A discarded branch reports no commits, and
the earlier runs still say what went wrong before the discard.

## Platform code commits, so the trailers are guaranteed

The agent leaves its change uncommitted. `commit_subject` builds the subject from the plan,
`commit_message` adds the trailers, and `WorkspaceManager.commit` writes them.

```
feat(api): require authentication on the cycle endpoints

Advances: api-authn-authz, owasp-a01-access-control
Plan-Step: step-3, step-4
Jira: SOD-412
Co-authored-by: Claude Opus 5.5 <noreply@anthropic.com>
Co-authored-by: deepseek-v3 <noreply@fireworks.ai>
```

A model that wrote its own message would get the format right most of the time. Most of the
time is not an audit trail. A reviewer reading a diff finds the plan step that asked for it,
the target it advances, the issue that paid for it, and the models that wrote it, on every
commit.

### The commit names the models that wrote it

Up to three models shape one change. The meta council president merges the plan, the Act
model carries it out, and a [repair pass](act.md#a-failed-check-gets-one-repair-pass) may get
it past the checks. So the commit credits each of them, and `sodbreak.llm.authors` builds
the lines.

The Plan credit goes to the president alone. Every member voted, and one member merged the
drafts into the plan the run followed. Crediting all five would name four models whose text
no commit carries.

The repair credit appears only when a repair pass ran. `ActResult.repair_model` is an empty
string otherwise, and `authors_for` drops an empty value. A commit that credits a repairer is
a commit a repairer worked on.

One model that ran two of the three stages earns one line rather than two. `authors_for`
drops a repeat, so a cycle with one model in the mix says so once. The repair pass falls back
to the actor model, so that is the common case rather than the rare one.

The display name comes from `genai-prices`, which this project already reads for the dollar
figure. So `anthropic:claude-opus-5-5` becomes `Claude Opus 5.5` with no table of this
project's own. A model the price table does not hold keeps its raw reference, such as
`deepseek-v3`. A raw reference is plain rather than pretty, and it is never wrong.

The address comes from a short provider table in the same module. A provider sits in that
table only when the domain is certain. Everything else gets `noreply@<provider>.invalid`.
RFC 2606 reserves `.invalid`, so that address resolves nowhere. Two cases land there on
purpose. A gateway such as `litellm` is not a vendor, so no domain is correct for it. And a
provider the table has never heard of gets an honest answer rather than a guessed domain.

No address here belongs to a person, and no forge maps one to a user. The trailer is a label
a reader reads, not a mailbox. The committer stays `sodbreak`, because platform code wrote
the commit.

A run against `TestModel` writes no credit at all. The test model makes no call and writes
no code, so crediting it would be a false claim.

`WorkspaceManager.commit` also disables the target repository's git hooks for that one call.
A cloned repository's own `pre-commit` hook would otherwise run inside the loop, and a
failing hook would read as a sodbreak failure.

## The budget, in two layers

The two layers do not overlap.

pydantic-ai owns one run
: `UsageLimits` stops a single agent run on requests, tool calls, tokens, or dollars. The
  provider enforces it, so nothing in sodbreak counts a token by hand.

sodbreak owns the cycle
: A cycle makes many runs, and no single `UsageLimits` sees the total. `CycleBudget` adds up
  what the stages reported, and it refuses to start another run once a cycle ceiling is
  reached.

The second layer feeds the first. `CycleBudget.act_limits` passes the smaller of the per run
ceiling and what the cycle has left. So the last Act run of an expensive cycle gets a tight
limit rather than a full one.

One harness default bites, so this module always sets it. `UsageLimits.request_limit` is 50
even when a caller passes nothing. A council of five members over two rounds plus an
election is already close to that number.

### Every stage records what it was allowed

A stage that reaches its token ceiling does not raise. `WrapUpAtLimits` asks the agent to
finish rather than fail, so the run returns a partial report. The stage then reads `failed`,
because the plan steps it did not reach failed. Nothing in that record says a ceiling was the
reason.

So `_run_stage` reads `CycleBudget.remaining_tokens` before it starts the stage, and it
writes that number to `StageRecord.token_limit`. Two methods then read it back.

`StageRecord.token_share`
: What the stage used, divided by what it was allowed.

`StageRecord.hit_token_limit`
: True when the share reaches `TOKEN_LIMIT_SHARE`, which is 0.95.

The threshold is a share rather than equality on purpose. The harness checks the total
before each request, so a run stops on the request that would cross the line rather than on
the token that crosses it. A stage can finish a few thousand tokens short of a ceiling near
two million and still have had no room to continue.

`Cycle.limited_stages` returns every stage above the threshold. The web UI marks those
stages, because a retry under the same ceiling reaches the same place.

### A retry may ask for a bigger ceiling, once

`WorkItem.token_multiplier` carries that request. The requeue form offers four choices, and
`StoreWriter.requeue` stores the chosen one on the item. `CycleEngine.budget_for` then scales
`max_cycle_tokens` for that cycle alone. It leaves the dollar ceiling and the per run
ceilings as configured, because a token ceiling is the one that stopped the last attempt.

The multiplier applies to one cycle. `WorkQueue.set_status` clears it when the lease drops,
so a later cycle runs under the configured ceiling again. A `BLOCKED` item keeps its lease,
so it keeps the multiplier, because the same cycle resumes.

### A retry may also start from the commit origin holds

A person who reads a failed cycle may fix the branch by hand. They clone the repository,
check out `sodbreak/<ticket>`, make the change, and push.

A plain retry gets nothing from that push. The mirror fetches the commit into
`refs/remotes/origin/`, and nothing moves `refs/heads/<branch>` onto it. So the next cycle
starts from the commit sodbreak last wrote, and the pushed fix stays invisible. A later
push then fails as a non fast forward, because an ordinary push carries no force.

`WorkItem.refresh_from_origin` carries the request to fix that. The requeue form offers a
checkbox, and `StoreWriter.requeue` stores the answer on the item. `CycleEngine.workspace_for`
then calls `WorkspaceManager.refresh_branch` right after the worktree appears. That method
fetches, resets the branch hard onto `refs/remotes/origin/<branch>`, and runs `git clean -fd`.

Three facts about that reset are worth stating plainly.

1. **It discards uncommitted work in the worktree.** That is the promise rather than a side
   effect. The caller asked for the commit origin holds, and a half written tree is not that
   commit. The form says so, and so does the work detail page.
2. **The harness scratch directory survives.** The clean drops the `-x`, and
   `exclude_scratch` already wrote `.pydantic-ai-harness/` into `info/exclude`.
3. **Origin holding no such branch is not an error.** `refresh_branch` returns `None`, logs
   one line, and the cycle starts from what it has.

The flag applies to one cycle, the same way the multiplier does. The clear is described
under [when a reset request clears](#when-a-reset-request-clears).

### A retry may also throw the branch away

The refresh moves the branch forward onto what origin holds for the same branch. Sometimes a
person wants the opposite.

A cycle can leave a branch worse than it found it. A half applied plan step, a refactor the
Act stage abandoned, or three commits that solve the wrong problem all land on the work
branch, and every later cycle builds on them. No amount of fetching helps, because the bad
commits are what origin holds.

`WorkItem.discard_commits` carries the request to start again. The requeue form offers a
second checkbox, and `CycleEngine.workspace_for` then calls `WorkspaceManager.discard_branch`
right after the worktree appears. That method fetches, resets the branch hard onto
`refs/remotes/origin/<default_branch>`, and runs `git clean -fd`.

Four facts about that reset are worth stating plainly.

1. **Every commit on the branch goes away.** `commits()` reads `base_ref()..HEAD`, so a
   discarded branch correctly reports no commits. An uncommitted edit goes away too, for the
   same reason the refresh discards one.
2. **The harness scratch directory survives.** The clean drops the `-x`, exactly as the
   refresh does.
3. **The next push forces.** See
   [one cycle in the whole design pushes with a force](act.md#one-cycle-in-the-whole-design-pushes-with-a-force)
   for the lease that makes that safe.
4. **The open pull request stays open.** A forced push updates it in place, so it shows the
   new work alone. The Jira issue is untouched.

### The two resets are refused together

They ask for opposite moves. The refresh takes what origin holds for this branch, and the
discard throws the branch away. A person who ticks both boxes has not decided which they
want, so sodbreak refuses the pair rather than guessing.

The refusal sits in three places, because three callers reach the write. `RequeueArgs`
answers 422 and names the field. `RequeueForm.validate` writes nothing and shows the message
on both boxes. `StoreWriter.requeue` raises `RequeueError`, which covers any later caller.

### When a reset request clears

Both flags clear the moment the reset runs. `clear_reset_flags` does that, and
`CycleEngine.workspace_for` calls it right after `discard_branch` or `refresh_branch`
returns.

Clearing there rather than at the claim is deliberate. A cycle that died before it built a
workspace carried out no reset, so it has to keep its request.

`WorkQueue.set_status` clears both flags again when the lease drops. That is the second line
of defence, and it covers a cycle that failed before it reached a workspace.

A `BLOCKED` item keeps its lease, so the same cycle resumes and re-enters
`CycleEngine.workspace_for`. Without the clear at the reset, that resumed turn would reset
the branch a second time, in the middle of its own cycle. For the refresh that would discard
uncommitted work. For the discard it would throw the whole cycle away.

## One bare mirror, one worktree per issue

Every issue needs its own working tree, its own index, and its own branch. A full clone per
issue gives that, and it re-downloads the whole history every time.

`WorkspaceManager` keeps one bare mirror at `<mirror_root>/<kind>/<org>/<repo>.git` and runs
`git worktree add` for each issue. The isolation is identical, the setup takes seconds, and
the history is stored once.

Four details carry that design.

1. **The mirror is bare with a remote tracking refspec, not `--mirror`.** A `--mirror` clone
   fetches `+refs/*:refs/*`, so a prune would delete every local branch the remote does not
   have. That set is exactly the work branches. The refspec here is
   `+refs/heads/*:refs/remotes/origin/*`, so a prune touches only the remote refs.
2. **Garbage collection runs in one place.** Worktrees of one mirror share the object store.
   `gc.auto` is 0 on the mirror, and `collect_garbage` is the only caller. Run it under the
   lease the work queue already holds.
3. **The token never reaches a command line or a config file.** A credential helper echoes
   the value of one environment variable. A token in a URL would land in `.git/config` and
   in `ps` output.
4. **The agent never pushes.** `WorkspaceManager.push` is platform code, and it calls
   `guard_branch` first. The default branch is refused by name.
5. **The work branch is `{prefix}{key}/default`.** The `/default` leaf leaves room for a
   person to push `{prefix}{key}/<anything>` or `{prefix}{key}-<anything>` beside it, and the
   weekly Jira summary reads every such branch as work on the issue. An issue an older build
   worked on holds the bare `{prefix}{key}`, and keeps it: git cannot hold `x` and `x/default`
   together, so `WorkspaceManager.add` takes the bare name when origin holds it and the engine
   writes that answer back onto the work item. See
   [branches a person can push](jira.md#branches-a-person-can-push).

Nothing here merges a work branch or pulls one. `refresh_branch` is the one method that
moves a work branch, and only a retry that asks for it calls that method.

The harness writes scratch files to `.pydantic-ai-harness/` inside the working directory.
`exclude_scratch` appends that path to `.git/info/exclude` right after the worktree appears.
The cloned repository's own `.gitignore` stays untouched, because the loop must not commit a
change it did not plan.

## The forge contract covers the API only

`Forge` is a `typing.Protocol` with three methods: open a pull request, read one, and
comment on one. `forge_for` picks the implementation from `forge.kind`.

The contract holds no `clone`, no `create_branch`, and no `push`. Those three are git rather
than a forge API, and both forges speak the same git. Two copies of one `git clone` call
would drift.

`BitbucketForge` covers Cloud and Data Center in one class, because the difference is
mechanical: the path prefix, the request body, and the response field names.

## The work queue, and the lease

Jira owns what the work is. The record store owns who is working on it. A Jira status is a
board owner's label, and a lease is a concurrency primitive, so the two stay apart. sodbreak
writes no Jira status.

Two workers reading one epic see one issue, so something has to break the tie.
`WorkQueue.claim` breaks it with a compare-and-set write through
`RecordStore.put_if_unchanged`. The loser gets `False` back and moves to the next issue. No
lock service is involved.

A lease carries an expiry, so a crashed worker releases its issue. A long Act run outlives
one lease period, so `WorkQueue.renew` extends the claim rather than reacquiring it.
Reacquiring would open a window for a second worker.

`WorkQueue.refresh` never overwrites the sodbreak status or the lease of an issue it already
knows. A refresh updates the text, the labels, the Jira status, and the create time only.
Otherwise every poll would drop a live lease.

## The start delay

A person writes an issue, then keeps editing it. The summary changes, the description grows,
and the acceptance criteria arrive last. So a new issue waits before a worker takes it.
`jira.start_delay_seconds` sets the wait, and the default is 21600, which is six hours. A
value of `0` turns the feature off.

**The Jira create time starts the clock.** Jira sets `created` once and never moves it, so an
issue that a person edits for two days still starts six hours after it was written. The
search also asks Jira for `updated`, and the delay deliberately ignores it. An edit that
restarted the clock would let one typo postpone the work again.

**An issue with no create time is claimable at once.** This is a fail open rule, and it has
three reasons. Jira always sets `created`, so an absent value means a client problem rather
than a real condition. A frozen queue is the worse failure, because an unattended worker
would look healthy while claiming nothing. And it makes the rollout correct, because every
item written before this feature carries no create time.

`WorkItem.is_claimable` keeps its own meaning, which is that no lease and no terminal status
holds the item. The delay is a second question, and `WorkItem.is_held` answers it.
`WorkQueue.claim` tests both. `claim` is the gate rather than `next_item`, because the web
process and a second worker both reach `claim`.

A person overrides the wait on one issue from three places.

1. **The web UI.** The work detail page shows a `Start this issue now` button while the issue
   waits.
2. **The API.** `POST /api/v1/work/<issue_key>/start` needs no request body.
3. **The command line.** `sodbreak work start SOD-412`.

All three set one stored flag, `skip_start_delay`. The flag never clears, which makes a
repeated call safe. Nothing starts a cycle, and the worker claims the issue on its next poll.
`WorkQueue.refresh` leaves the flag alone, because the flag is sodbreak state rather than
Jira state, and a refresh runs on every poll.

Note that `sodbreak cycle run --work-item SOD-412` never waits. It reads the issue straight
from Jira and takes no lease, so the delay does not reach it.

## The question queue, with two doors

Two things raise a question. A stage may need an answer it cannot derive from the issue text.
The Act stage may hit an approval gate, because the harness raises `ApprovalRequired` for a
command on its ask list. Both land in one queue.

An answer arrives through either of two doors. The web UI writes it onto the question record.
A person who prefers Jira writes a comment instead, and `FeedbackChannel.poll` reads it.

Matching a comment to a question needs a marker that survives a quote and a reply. So the
posted comment carries `[sodbreak:<question id>]` and states the exact reply format. The
poller matches on the question id rather than on the comment order.

A question may carry an expiry. Past that moment `FeedbackChannel.expire` turns it into a
denial, so a worker never blocks forever on a question nobody read.

## Four kinds of work

A claimed issue is not always a cycle. A Jira label decides, and
{class}`~sodbreak.models.work.WorkKind` names the four answers. An issue carrying no kind
label is a `cycle`, which is what every issue was before the kinds existed.

| Kind | Label | What runs | What it delivers |
| --- | --- | --- | --- |
| `cycle` | none | Improve, Plan, Act, Observe | A pull request |
| `ops` | `sb:ops` | One agent | A comment on the issue |
| `ticket` | `sb:ticket` | One agent | One Jira issue per decision |
| `report` | `sb:report` | One agent | One markdown report |

{meth}`~sodbreak.worker.runner.ProjectWorker.run_item` is the one branch. A cycle calls the engine as
it always did. The other three call a runner in {mod}`sodbreak.loop.errands`. Everything
around the branch is shared on purpose: one lease, one heartbeat, one set of status
transitions, and one `except` that fails the item. A second loop for errands would be the one
that forgot to renew a lease.

A worker built with no errand context fails a labelled item rather than running a cycle for
it. A cycle would change files and open the pull request the label asked for none of.

### One phase, not four

An errand runs one agent and then delivers. There is no scoring, no plan, no commit, and no
pull request, so there is no cycle record either.

That is why this is a module beside the engine and not a fifth stage. A stage needs a cycle
to hang off, and a cycle that ran one stage out of four would sit on the cycles page
misreporting itself for as long as anybody kept the record.

### An errand is bounded the same way the Act stage is

The capability list comes from {func}`~sodbreak.act.harness.build_capabilities` with
`read_only` set. So the command allowlist, the operator denylist, the prompt injection
defender, the tool budgets, and the loop detector are the same objects with the same
configuration. Two things change.

1. **The worktree mounts read only.** A cycle mounts the tree read write and the git mirror
   `:ro`. An errand mounts both `:ro`. See [the Act stage](act.md#the-sandbox).
2. **The write tools go away.** An errand has nothing to write, and a model offered a tool it
   cannot use spends its allowance finding that out.

{class}`~sodbreak.act.harness.HarnessExecutor` is not reused. It takes an
{class}`~sodbreak.act.protocol.ActRequest`, which requires a plan, and it reports one outcome
per plan step and runs a repair pass when the verification gate is unsatisfied. An errand has
no plan and no step. Satisfying that interface would mean inventing a one step plan per
errand, so the runners build their own agent and share the part worth sharing.

### A blocked errand does not resume

The harness may ask to run a command outside the allowlist, and that question goes to the
same {class}`~sodbreak.jira.feedback.FeedbackChannel` a cycle uses. The work item then goes
`blocked` and keeps its lease, exactly as a blocked cycle does.

What does not happen is a resume. The next claim runs the errand from the start, because an
errand is one phase and re-reading a repository costs far less than the resume path a four
stage cycle needs. A person who answers an approval is answering for the next run.

### A failure to deliver is reported, not raised

A planning run that files three issues and then cannot link the third keeps all three. The
issues are the work and the links are the trail, and throwing away filed work to keep a
record tidy is the wrong trade.

Each partial failure lands in `ErrandResult.notes`, and the worker logs each one as a
warning. A run that delivered nothing at all carries the reason in `ErrandResult.error`, and
the item goes `failed`.

### What an errand writes back

The status write and the pointer write are two writes, not one. The status says whether the
run finished. The two extra fields on the work item say what it left behind, and only an
errand leaves either.

`report_key`
: The blob key of the markdown a `sb:report` run wrote. A later run replaces it, so the page
  shows the newest report and the earlier one keeps its own key.

`filed_keys`
: The issues a `sb:ticket` run filed. A later run appends, because an issue an earlier run
  filed exists on the board whatever the later run does.

The pointer lands before the status. A page that read a `done` planning issue with no report
key would send a reader after a report that is not there yet.

## The worker

One process serves every enabled project. `sodbreak worker` builds a fleet, and the fleet
holds one project worker per project that names a Jira site and an epic, built from that
project's own settings and its overlaid target registry. Each poll of the fleet visits the
projects round robin, and the first project that claims a turn or an issue ends the poll.
The fleet re-reads the catalog on a schedule, rebuilds a project whose configuration or
secrets changed, and drops a disabled one, so an owner's edit reaches the next cycle with no
restart. [Projects](projects.md#the-fleet) covers the fleet. The rest of this section covers
one project worker.

The project worker holds six jobs. It claims one issue, it runs the right thing for that
issue, it reports the outcome back to the queue, it tells the issue what the run delivered,
it runs the asks people make, and it runs the scores people ask for. Every collaborator
arrives already built, so the loop holds no construction logic and no stage logic. Its
queues are bound to its project: the status index is shared, and a turn or a score another
project asked for is not this worker's to run.

Ten behaviours are decisions rather than details.

1. **A paused queue stops every pickup.** A person can hold the queue from the dashboard.
   The loop tests the switch at the top of each poll, before the first claim, so a pause
   stops a new issue, a requested turn, a requested score, and the groom together. A cycle
   already running is not in that branch at all, because the loop reaches a poll only after
   the last one returned. See [the queue switch](web.md#a-person-can-pause-the-queue).
2. **An ask runs before a new issue.** A person who asked a cycle for something is waiting,
   and a new issue is not. So each poll checks `ContinuationQueue` first and takes an issue
   only when no ask is ready. An ask on a cycle another worker still runs stays queued,
   because a turn and a cycle work in one worktree. The worker dispatches on the ask's kind:
   a turn or a pull request turn continues the Act conversation, a report, tickets, or ops
   ask runs the matching errand over the issue, and a rebase moves the branch. See
   [asks](asks.md).
3. **A label decides what a claimed issue runs.** See
   [four kinds of work](#four-kinds-of-work). The lease, the heartbeat, and the status
   transitions cover every kind, because none of those depends on what the run did.
4. **A blocked issue keeps its lease.** A blocked cycle waits on a person. A released lease
   would make the issue claimable at once, and the worker would re-claim it and block again
   on the next poll. The lease expiry doubles as the retry delay.
5. **A failed cycle releases the lease.** `WorkItem.is_claimable` refuses a `done` item and
   a `failed` one, so the release returns the record to a clean state without feeding the
   item back into the queue.
6. **A long run renews the lease.** The worker renews in the background while a cycle runs.
   `worker.heartbeat_fraction` sets the interval, as a share of `jira.lease_seconds`.
7. **One bad cycle does not stop the worker.** The engine catches a failing stage. It does
   not catch a failure before the first stage, such as git refusing to create the worktree.
   The loop catches that, marks the item failed, and polls again.
8. **A Jira that does not answer gets a few more tries.** See
   [a Jira outage](#a-jira-outage-does-not-end-the-worker).
9. **A failed summary never fails a cycle.** A delivered cycle adds itself to the weekly
   comment on its issue, and so do a failed cycle, a rejection, an ask, and a rebase, each as
   its own row. That comment reports work that already happened, so a model that refuses, a
   Jira that rejects the edit, and a chart that does not render are each a cosmetic loss. The
   worker catches all of them and returns the result anyway. See
   [the weekly executive summary](jira.md#the-weekly-executive-summary).
10. **The worker says whether it runs.** See
    [the worker heartbeat](#the-worker-heartbeat).

A poll that claimed nothing does the work nobody is waiting on. It runs the score a person
asked for, and then it grooms the framework, in that order. The groom reads the verdicts the
score just wrote, so a target that dropped below the pass level gets its issue drafted in
that same poll rather than in the next one.

## A Jira outage does not end the worker

The queue poll is one Jira search. A site that times out once used to raise straight out of
the loop, and the process exited 2. One read timeout then ended an unattended worker, which
is the same bad trade behaviour 7 above rejects for a bad cycle.

So the loop counts consecutive failures and waits between them. `worker.jira_backoff_seconds`
is the whole schedule, and its length is the retry count. The default waits 30 seconds, then
30, then 90, then 200, which covers about six minutes of a site that is slow or restarting. A
fifth failure in a row ends the run.

A poll that answers clears the count. So the measure is one outage rather than every blip
since the worker started.

Four properties are worth stating.

**Only a transient failure waits.** The wait is for
{class}`~sodbreak.jira.client.JiraUnavailableError`, which the client raises for a read
timeout, a refused connection, a 429, and any 5xx. Every one of those says the call did not
get through. A 400 on the JQL, a 401 on the credential, and a 404 stay on the other classes
and end the run at once, because Jira answered those and the answer will not change until
somebody changes a setting.

**A waiting worker reads as `waiting`, not as `idle`.** An idle poll means the queue was
empty, and that is a claim a worker cannot make about a queue it could not read. So the
failed poll counts as a poll, it is not an idle poll, and the heartbeat carries which try it
is on and what Jira said. The page header shows the same word. See
[the header](web.md#the-header-says-whether-a-worker-runs).

**The wait happens in the loop rather than in the Jira client.** The client is synchronous.
A retry inside it would block the event loop, the heartbeat would stop, and the page would
call a waiting worker dead. That is the opposite of what the wait is for.

**Waiting returns to the top of the loop.** So a person can still pause the queue while Jira
is away, and a requested Act turn still runs, because a turn reads the record store rather
than Jira.

Set `worker.jira_backoff_seconds = []` to restore the old behaviour, where the first failure
ends the run.

## The worker heartbeat

The web process shares nothing with the worker but the two stores. It cannot see a process,
a container, or a port. So a page can say whether a worker runs only when the worker writes
that down.

The worker writes one {class}`~sodbreak.models.worker.WorkerHeartbeat` record on a timer. The
record carries the worker id, what the worker does now, the issue it holds, its counters, and
the time it wrote. Every worker writes into the one `WORKER` partition, so the page header
reads every worker with one query.

Three decisions shape it.

1. **The write runs on its own timer, not inside the poll loop.** The loop does not poll
   while a cycle runs, and an Act run takes minutes. A heartbeat tied to the poll would go
   stale during the one period real work happens. So the page would report a fault on a
   healthy worker.
2. **A store that refuses the write logs a warning and nothing else.** A worker that died
   because it could not describe itself is worse than a page that cannot say whether it
   runs.
3. **A worker writes one last record as it leaves.** That record carries the reason, which
   is either the stop condition or the text of the exception that ended the run. So a page
   can say `JiraError: ...` rather than only `down`.

A worker that dies without writing leaves its last record behind. So the reader never trusts
the state word on its own. {meth}`~sodbreak.models.worker.WorkerHeartbeat.is_stale` tests the
age against the interval the record itself carries. Three missed writes make a heartbeat
stale, because one missed write may be a slow store.

{func}`~sodbreak.worker.runner.pulse_interval` sets the rate. It is `worker.poll_seconds`,
capped at 60 seconds. The cap matters for a worker that polls rarely, which would otherwise
look dead for most of its own poll interval.

## Run one cycle

A dry run walks the whole path and calls no model. The workspace is created, the plan is
read, a file changes, a commit lands on the work branch, and the diff reaches the blob store.

```console
$ sodbreak cycle run --models test --dry-run --no-git --store
```

Three flags make a first run safe. `--models test` selects pydantic-ai `TestModel`, so no
key is needed and no socket opens. `--dry-run` pushes nothing and opens no pull request.
`--no-git` reads the tree in place and commits nothing, which suits a tree that is not a git
repository. Drop `--no-git` to exercise the worktree, the commit, and the trailers.

Read the result two ways.

```console
$ sodbreak cycle show --cycle cy-20261208-120000
$ sodbreak cycle report --cycle cy-20261208-120000 --format sarif --out findings.sarif
```

`report` reads the stored verdicts rather than running a stage again. `--observe` reads the
second scorecard. `--strict` turns a blocking failure into exit code 3, which suits a CI
job. The SARIF document loads into GitHub code scanning and into Bitbucket, so the findings
land in the pull request the cycle opened.

## Run the worker

```console
$ sodbreak worker --once --max-cycles 1 --dry-run
```

The worker needs a Jira site, so it refuses rather than polling nothing when no enabled
project names one. The global `--project` flag pins it to one project. `--once` stops on the
first empty poll. `--max-cycles` and `--max-polls` bound a
first run. The worker refuses an approval request rather than deferring it, because nobody
watches an unattended run.

Four more flags pin the worker to one named unit and exit: `--issue KEY`, `--ask ID`,
`--score TARGET`, and `--groom`. Each needs `--project`, claims its unit through the ordinary
lease, and reports `unit`, `nothing_to_do`, or `paused`. `--ephemeral` beside one of them
removes the worker's heartbeat on a clean exit. That is the shape the dispatcher's Kubernetes
Jobs run, and it is also how a person reruns one issue by hand. See
[the dispatcher](dispatch.md).

## Where the records land

| PK | SK | Written by |
| --- | --- | --- |
| `PROJECT#<id>` | `META` | the engine once per cycle, and the web process on a pause |
| `PROJECT#<id>` | `TARGET#<target id>` | the Improve stage |
| `PROJECT#<id>` | `SCORE#<target id>` | the web process, claimed by the worker |
| `PROJECT#<id>` | `TICKET#<target id>` | the groom |
| `CYCLE#<cycle id>` | `META` | the engine, on every stage boundary |
| `CYCLE#<cycle id>` | `STAGE#<n>#<stage>` | the engine, appended |
| `CYCLE#<cycle id>` | `VERDICT#<target id>` | the scoring stages |
| `CYCLE#<cycle id>` | `CONTINUATION#<id>` | the web process or the command line, claimed by the worker |
| `CYCLE#<cycle id>` | `STAGE#<n>#rebase` | the worker, for a rebase ask |
| `CYCLE#<cycle id>` | `CONVERSATION#<id>` | the conversation store, on every Act run |
| `WORK#<issue key>` | `META` | the queue |
| `WORK#<issue key>` | `QUESTION#<id>` | the feedback channel |
| `WORK#<issue key>` | `REJECTION#<cycle id>` | the web process or the command line, read by the next cycle |

See [storage](storage.md) for the key design and the status index.
