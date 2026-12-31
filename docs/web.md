# The web UI and the API

One process serves two halves. Jinja templates render the pages a person reads. flask-smorest
serves the JSON a program reads. Both halves read one store through one reader, so a page and
an endpoint cannot disagree about what a cycle holds.

[The command line tools](cli.md) covers `sodbreak serve`. This page covers what it serves.

Every request is authenticated and every endpoint is authorized by default. A page needs a
session an OIDC login opened, an API path needs a bearer token, and a route with no rule
answers 403. [Authentication](auth.md) covers the gate. Every project page sits under
`/p/<project_id>/` and every project API path under `/api/v1/projects/<project_id>/`, and the
platform dashboard, the platform queue, and the platform settings sit at the root.
[Projects](projects.md) covers the layout and the roles.

## Every read goes through one reader

`StoreReader` is the only thing in `sodbreak.web` that touches a store. The pages read it and
the API reads it.

That matters because the alternative drifts. A dashboard that mapped a verdict to a score
itself would hold a second copy of the promotion rule. The first time the rule changed, the
page and the API would disagree, and a reader would not know which one lied. So the reader
imports `scorecard_from` from the loop rather than repeating it.

The reader hides three store rules that every caller would otherwise get wrong.

The status index is shared across kinds
: A cycle and a work item both carry the status `running`. An unfiltered status read lists a
  work item as a cycle. So every status read filters on the record kind.

Observe records under its own cycle id
: The Observe stage scores the project a second time. It writes under a `-observe` suffix, so
  its verdicts cannot overwrite the Improve verdicts. A caller names the stage, and the
  reader builds the key.

A stale record drops rather than raising
: A record an older version wrote fails validation. The reader returns `None` for that row.
  A page that loses one row is more useful than a page that returns a 500.

## Two bars, one per scope

Every page opens with the platform bar: the brand, the worker badge, and the links that
read the whole deployment. Projects, the queue across projects, the platform settings for an
admin, the API document, and who is signed in. Inside a project a second bar renders under
it, with the project's name and the switcher on the left and the project's own pages on the
right: dashboard, targets, cycles, work, questions, and for an owner the project settings.

The split is the answer to one question a person kept asking: which of these links change
when I switch projects. Everything on the lower bar does. Nothing on the upper bar does. The
`queue: paused` badge sits on the lower bar for the same reason, because the pause is one
project's.

## The header says whether a worker runs

The platform bar carries one badge beside the brand. It reads `worker: running`,
`worker: idle`, `worker: paused`, `worker: waiting`, `worker: down`, `worker: none`, or
`worker: unknown`. Hovering it shows the worker id and either the issue it holds or how long
ago it last wrote.

The badge is there because an empty queue and a dead worker look the same on every other
page. A work item sitting at `queued` tells you nothing about whether anything will pick it
up.

In the chart's cronjob mode the heartbeat the badge trusts is the dispatcher's, written once
per run with the schedule as its interval. A finished Job removes its own record and a dead
one leaves a `stopped` row, so `down` means the dispatcher stopped running rather than that a
Job ended. The platform settings page lists every heartbeat, which in that mode is the
dispatcher and the Jobs in flight. See [the dispatcher](dispatch.md).

The seven words mean seven different things.

`running`
: A worker wrote recently, and it holds an issue or a cycle.

`idle`
: A worker wrote recently, and it holds nothing. The queue is empty or everything in it is
  held.

`paused`
: Every worker that wrote recently is holding, because a person paused the queue. See
  [the queue switch](#a-person-can-pause-the-queue). One worker running outvotes this,
  because a pause never stops a cycle that already started.

`waiting`
: A worker wrote recently, and Jira did not answer its queue poll. The worker is waiting out
  its backoff and will ask again. The tooltip carries which try it is on and what Jira said.
  See [a Jira outage](loop.md#a-jira-outage-does-not-end-the-worker). A paused queue outvotes
  this, because a person held the queue and that explains the rest of the page. This outvotes
  `idle`, because an idle badge beside a Jira that answers nothing is the wrong answer.

`down`
: A worker wrote once and then stopped writing. The tooltip carries the age and the reason,
  when the worker managed to record one.

`none`
: The store answered and holds no worker record. Nothing has ever run against this store.

`unknown`
: The record store did not answer. This is not the same as `none`.

The badge is a liveness signal rather than a health check. It proves a worker wrote
recently. It says one thing about Jira, which is that `waiting` means the last queue poll
went unanswered. Any other word proves nothing about Jira, because a worker holding a cycle
polls no queue. And no word proves a cycle makes progress. See
[the worker heartbeat](loop.md#the-worker-heartbeat) for what the worker writes and when.

## A person can pause the queue

The dashboard carries one button that holds every new pickup. The queue card sits at the top
of the page, above the bands, because a person who needs it needs it now. The settings page
carries the same control under `The worker queue`, beside what the worker last said about
itself.

One route serves both. The form names the page to come back to, as a key rather than as a
URL, and `RETURN_PAGES` in `sodbreak.web.views.dashboard` maps the key to an endpoint. A
redirect target a person can edit is an open redirect, which the
`owasp-a01-broken-access-control` target scores.

A pause stops four things. No worker claims a new work item, a requested Act turn, a
requested score, or a framework groom. It stops nothing else. The worker keeps polling and
keeps writing its heartbeat, so the page still reports a live worker.

A cycle that was already running when the pause arrived runs to the end. The switch is read
between polls rather than inside a cycle, so there is no point at which a pause can interrupt
one. That is the whole reason this exists rather than scaling the deployment to nothing: a
killed pod leaves a lease held, a branch half written, and a Jira issue in `running` with no
worker behind it.

The pause takes up to one poll interval to take effect. `worker.poll_seconds` sets that
interval.

### Nothing on the page reaches a worker

The toggle writes `queue_paused` onto the project record. The worker reads that field on
every poll, through the same `project_state()` call it already made once a cycle.

So neither process needs a network route to the other. This is the heartbeat in reverse. The
worker writes a heartbeat and the web process reads it; here the web process writes the switch
and the worker reads it. Both travel through the record store the two already share.

A worker that cannot read the store treats the queue as running. The reason is that every
queue the loop polls lives in that same store, so a store a worker cannot read is a worker
that can do no work anyway. Holding there would report a pause nobody asked for.

### Where to read it

`GET /api/v1/project` carries `queue_paused`, `paused_at`, and `paused_by`. That is how
anything outside the loop asks whether work is held.

Setting it goes through the dashboard form rather than through the API. It is a human
decision, and a form carries the CSRF token an API client does not have. See
[the writes a person makes](#twelve-writes-a-person-makes).

The header carries a second badge, `queue: paused`, on every page while the queue is held. It
renders only when paused, because a running queue is the normal case and needs no badge.

## The dashboard plots a band, not an average

The dashboard shows one row per maturity band. It shows no project average on purpose.

Raising the maturity activates new targets, and a new target starts low by definition. So a
project average drops right after a successful promotion. A person who reads that number
reads a fault where there is a success. One row per band shows a new band starting low, which
is the truth.

See [the cycle loop](loop.md) for the promotion rule the bands feed.

## A stage transcript reads call by call

The cycle detail page lists one row per stage. The Output column names what the stage wrote
to the blob store. A label that starts with `transcript` is a link, and it opens the account
of that run.

Read it when a summary says a stage failed and does not say why. A stage summary holds one
line. The transcript holds every tool call, every argument, and every answer the tool gave.
That is where the reason sits.

Each stage labels its output differently, so the route takes the label as a query argument.
Act writes `transcript`, plus one `transcript:continue:<n>` per requested turn. Plan writes
`transcript` and `plan`. Improve writes one `transcript:<target_id>` per target. A turn
transcript opens with the instruction the person gave, so it reads as a conversation rather
than as a second run. The route refuses a label the stage does not hold, and
it refuses a label that does not start with `transcript`. A plan is not JSON Lines, so
rendering one here would report zero events rather than say the page cannot read it.

### One page reads two shapes

A council transcript and an Act transcript are both JSON Lines. Each line holds a type, a
time, and a payload. They are not the same shape otherwise.

`TranscriptEvent` cannot read an Act line. Its `type` is a closed enum of council event
names, and it requires a council id. An Act line carries `type="attempts"` and no council id,
so every line would fail validation and the page would report an empty file.

So `StoreReader.stage_transcript` reads into `ActEvent`, whose `type` is a plain string. It
then merges every other top level key into the payload. A council line carries `member_id`
and `round` beside the payload, and pydantic drops an extra field by default. Dropping those
two would render a council transcript with the author missing.

### The page does not refresh itself

The Act stage writes its transcript once, after the run returns. There is nothing to poll.
The [council transcript](councils.md) grows while its council runs, and that page does poll.
The note on the page says which one a reader is looking at.

### The shapes the page renders

An `attempts` event carries one entry per tool call. The page names the tool, and it puts the
arguments and the result behind a details element. One Act run makes dozens of calls, and a
page that opened every one would bury the shape of the run. A short value opens anyway.

Two marks sit beside a call. A `refused` tag means the sandbox blocked the call, and the
result holds the reason. A `no answer` tag means the run ended before the tool answered. Both
are the reason a stage failed more often than the summary is.

Every other event falls back to a list of keys and values.

### Why the page does not use `tojson`

Flask ships a `tojson` filter, and it escapes `<`, `>`, `&`, and `'`. That makes the result
safe inside a `<script>` element. A transcript holds shell commands, so `tojson` renders
`cd src && pytest` unreadably.

So `sodbreak.web.app.pretty_json` escapes nothing. It writes indented JSON with sorted keys,
and Jinja escapes the result as ordinary text. No template on the transcript page adds the
`safe` filter, because a tool result holds model output and file contents.

The API serves no twin of this page. `possible_todo.md` records it.

## Twelve writes a person makes

The loop and the worker own almost every write to the store. Twelve decisions belong to a
person, and the loop cannot make any of them. Each one records the user who made it, and each
one sits behind a role: a `watcher` reads, an `actor` runs things, and an `owner` configures.
See [roles](projects.md#roles).

A maturity change
: The loop proposes a promotion or a demotion. `project.promote_confirm` makes it a proposal
  rather than a change. The dashboard shows the proposal, and a person confirms it or refuses
  it. A refusal is recorded too, because the next cycle may raise the same proposal and a
  reader needs to know this one was seen.

An answer to a question
: A blocked cycle clears only when a person answers. The question page lists the open
  questions, and the header carries the count.

A requeue
: A cycle that raises leaves its issue in `failed`. A failed item is not claimable, so the
  worker skips it forever. The work detail page carries a button that puts the status back to
  `queued` and drops the lease.

An ask
: A run that stopped on a failed check or a token limit is not finished. The cycle page
  carries a form that tells the run what to do next, and the same form asks for a pull
  request, a report, Jira issues, an ops errand, or a rebase. The work page adds one more
  door to the same write: a button that asks for the weekly Jira summary of one week to be
  posted again. See the next section and [asks](asks.md).

A rejection
: A cycle delivered the wrong thing. The issue page and the cycle page carry a form that
  sends the issue back to the queue with a note, resets the branch onto the default branch,
  and marks the cycle rejected. The next cycle reads the note. See
  [rejection](asks.md#rejection).

An early start
: A new issue waits six hours after Jira created it, because a person writes an issue and
  then keeps editing it. The work detail page carries a button that says the writing is
  finished. See [the start delay](loop.md) for the clock and the fail open rule.

A requested Jira issue
: A failing maturity target gets a drafted issue, and `/targets/<target-id>` carries a button
  that asks for it. This is the one write that reaches outside the project. See the section
  below.

A release from `sb:wait`
: A `sb:wait` label holds an issue out of the queue. The work detail page carries a button
  that releases it for one run. The label stays on the issue, so the next cycle waits again.
  See [holding an issue back](jira.md#holding-an-issue-back-with-sbwait).

A requested score
: A council run costs money and minutes, so the loop scores on its own schedule.
  `/targets/` asks for a sweep of every active target, and `/targets/<target-id>` asks for
  one. The worker claims the request on its next idle poll, and the groom that follows files
  for anything that now fails.

A maturity goal
: The project maturity decides which targets are active at all. `/targets/` carries a select
  from 1 to 10 that writes it. The promotion rule in the engine still moves this number on
  its own, so a person sets the goal and the rule walks it.

A paused queue
: Nothing in the loop decides to stop working. The dashboard carries a button that holds
  every new pickup, and a worker reads the switch between polls. See
  [the queue switch](#a-person-can-pause-the-queue).

A project's configuration is the thirteenth, and it is an owner's alone. See
[what an owner configures](projects.md#what-an-owner-configures).

Most of the twelve arrive as a form post alone. A form carries a CSRF token, a token belongs
to a session, and a session belongs to a browser. The API carries a bearer token instead, and
the whole API is CSRF exempt for that reason: a browser cannot attach a bearer header on its
own. Five writes have an API twin: the requeue, the start, the ticket request, the ask, and
the rejection. A `POST` to any read endpoint answers 405.

## The requeue, and the three open writes

A requeue is the third write, and the API accepts it. The reason is the shape of the decision
rather than convenience. A promotion has no undo that matters. A requeue has one, because a
second failure returns the item to the same place. The early start is the second route the
API accepts, for the same reason: starting an issue sooner changes a wait rather than a
record. The requested Jira issue is the third, and it is the widest of the three.

```console
$ curl -X POST http://127.0.0.1:8080/api/v1/work/SOD-412/requeue
```

The write is deliberately small. It moves one status and drops one lease. It starts no cycle,
because a web request answers in milliseconds and a cycle runs for minutes. The worker claims
the item on its next poll and runs a **new** cycle. The failed cycle stays recorded, so the
item carries both runs in its history. A reader then sees the failure and the retry beside
each other, which is the record a repeated failure needs.

### A retry may ask for more tokens

A cycle that reached its token ceiling stops mid plan, and it reports the steps it did not
reach as failed. Running it again under the same ceiling reaches the same place. So the
retry form carries one field, and the API carries one body value.

```console
$ curl -X POST http://127.0.0.1:8080/api/v1/work/SOD-412/requeue \
    -H 'Content-Type: application/json' \
    -d '{"token_multiplier": 2.0}'
```

The form offers four choices: the configured ceiling, 1.5 times, 2 times, and 3 times.
`TOKEN_MULTIPLIERS` holds them, and the form reads that list. The API accepts any value from
1.0 to `MAX_TOKEN_MULTIPLIER`, which is 3.0. A value outside that range answers 422 and
leaves the item failed.

The multiplier scales `budget.max_cycle_tokens` for the next cycle alone. The queue clears it
when that cycle releases its lease. The work detail page shows a pending multiplier, so a
person can see a raise that has not been spent yet.

The cycle detail page marks the stage that ran out. A stage that used at least 95 percent of
its token allowance carries a `token limit` tag, and the Tokens column shows the share. That
mark is the signal to raise the ceiling. A stage above the line had no room to continue,
whatever its report says.

### A retry may also grab fresh commits from origin

A person who reads a failed cycle may fix the branch by hand, then push. A plain retry gets
nothing from that push, because nothing moves the work branch onto the pushed commit. So the
retry form carries a `Grab fresh commits from origin` checkbox, and the API carries a second
body value.

```console
$ curl -X POST http://127.0.0.1:8080/api/v1/work/SOD-412/requeue \
    -H 'Content-Type: application/json' \
    -d '{"refresh_from_origin": true}'
```

The flag resets the work branch and the worktree onto `refs/remotes/origin/<branch>` before
the next cycle starts. **It discards uncommitted work in the worktree.** The failed run's
edits are the usual casualty, which is the point: a person who pushed a fix does not want
them. The checkbox description and the page both say this before the post.

Origin holding no such branch is not an error. The refresh logs one line and the cycle
starts from what it has.

The flag applies to the next cycle alone, the same way the multiplier does. The work detail
page carries an `Origin refresh` row, so a person can see a pending request before it runs.
See [the retry](loop.md) for what `refresh_branch` does, step by step.

### A retry may instead discard every commit on the branch

Sometimes the branch is the problem. A half applied plan step, or three commits that solve
the wrong problem, sit on the work branch and every later cycle builds on them. Fetching
cannot help, because those commits are what origin holds.

So the retry form carries a second checkbox, `Discard every commit on this branch`, and the
API carries a third body value.

```console
$ curl -X POST http://127.0.0.1:8080/api/v1/work/SOD-412/requeue \
    -H 'Content-Type: application/json' \
    -d '{"discard_commits": true}'
```

The flag resets the work branch onto the default branch before the next cycle starts. **It
discards every commit the branch holds, and it discards uncommitted work too.** The next push
then forces, so the open pull request shows the new work alone. The force carries a lease, so
a commit a person pushed to that branch stops the push rather than disappearing.

The page says all of that before the post. The checkbox description names the force, and a
warning paragraph above the form names the commits. The work detail page also carries a
`Commit discard` row, so a second person reads a pending request before it runs.

**The two reset boxes are refused together.** They ask for opposite moves. The form shows the
refusal on both boxes and writes nothing. The API answers 422 and names `discard_commits`.
Check one box or neither.

See [the retry that throws the branch away](loop.md#a-retry-may-also-throw-the-branch-away)
for what `discard_branch` does, step by step.

### Starting a held issue early

A new issue waits `jira.start_delay_seconds` before a worker claims it, and the default is
six hours. The work detail page shows the time that wait ends, and it carries a
`Start this issue now` button while the wait holds. `work/index.html` carries a `Start delay`
column too, because an operator reading a quiet queue needs the difference between held and
empty.

```console
$ curl -X POST http://127.0.0.1:8080/api/v1/work/SOD-412/start
```

The write is one flag, `skip_start_delay`. It starts no cycle and it moves no status. The
worker claims the item on its next poll. The flag never clears, so a repeated call reports
success rather than a refusal.

The route refuses an item that is not `queued`. A running item already passed the gate, and a
done item or a failed one is unclaimable, so waiving a wait would mean nothing. A missing item
answers 404 and any other status answers 409, which is what the requeue route already does.

### Refusals

The endpoint refuses an item that is not failed, and the status code says which refusal it
is. A missing item answers 404. An item in any other status answers 409, because the request
names a real item and asks for a change the item cannot take. A lost race answers 409 too. A
leased item is the case that matters: clearing its status would let a second worker claim it
while the first one still writes.

:::{danger}
Neither endpoint carries authentication, and that is the open security gap in the build.

`CSRFProtect` covers every blueprint, so `register_api` exempts the work blueprint by name.
`CSRF_EXEMPT` holds that one name. The exemption means anyone who reaches the port can
requeue an issue or start a held one, and the worker then spends money on model calls.

Three things bound the risk today, and each one is temporary. `compose.yaml` binds the web
port to `127.0.0.1`, so the write is local. The write itself starts no cycle, reaches no
forge, and posts no Jira comment. One person runs this project, so there is no account to
separate yet.

`possible_todo.md` records the repair in full. Read it before any deployment leaves the
loopback address. A read-only API on a private port is defensible. A write API on a public
port with no credential is not.
:::

:::{admonition} The web process needs no Jira credential
:class: note

`FeedbackChannel` takes the record store first and the Jira client second. The client accepts
`None`. So the web process answers a question by writing the record, and the worker reads that
record on its next poll. A deployment that serves the dashboard and runs no worker needs no
Jira token at all.
:::

## Asking a cycle for something

The cycle page carries a second form, and it writes nothing to the work queue. A requeue runs
a **new** cycle from the start. A turn continues the Act run this cycle already recorded, so
the agent reads what it already wrote and what already failed. [The Act stage](act.md#a-person-can-re-open-a-run)
covers the conversation the turn continues.

The form carries a kind. A `turn` is what it always did. A `pr` finishes the work and delivers
a pull request. A `report`, `tickets`, or `ops` ask runs the matching errand over the cycle's
issue, narrowed to the message. A `rebase` moves the branch onto the default branch. The
worker dispatches on the kind, and [asks](asks.md) covers each one.

```console
$ curl -X POST -H 'Authorization: Bearer ...' \
    http://127.0.0.1:8080/api/v1/projects/sodbreak/cycles/cy-20261208-120000/asks \
    -H 'Content-Type: application/json' -d '{"kind": "report", "message": "write it up"}'
```

The API twin answers 202 with the queued ask, and the GET on the same path lists them. The
form posts to `/p/<project>/cycles/<id>/say`, and a call without a session answers with the
login redirect.

The form appears when the Act stage saved a conversation or an issue supplied the work. A
cycle with neither has nothing to continue and nothing to run an errand against, so the page
says so rather than offering a form that cannot work.

The form carries no multiplier, and the status does not gate it. A turn runs under
`budget.turn_tokens` rather than `max_cycle_tokens`, so a cycle that spent its whole token
ceiling still answers. A finished cycle answers too, and it stays finished whatever the turn
reports. See [a turn gets its own token
allowance](act.md#a-turn-gets-its-own-token-allowance).

### The request queues the turn and returns

The web process runs no agent. A turn runs for minutes and a request answers in milliseconds.
So `StoreWriter.say` writes one `CONTINUATION#` record and returns, and the worker claims it
on its next poll.

Three rules in `ContinuationQueue` carry that handoff.

A claimed turn leaves the status index
: `WAITING` is the only status the queue ever writes. A claimed turn carries none, so the
  index holds exactly the turns still waiting. The value is `continuation` rather than
  `queued`, because `queued` already means a work item waiting for a cycle, and the index is
  shared.

One cycle holds one waiting turn
: A second ask while one waits is refused. A person who presses the button twice would
  otherwise queue two turns on one conversation, and the second one would run against a
  history the first one changed.

The claim is a conditional write
: Two workers poll one index. `claim` writes with `put_if_unchanged`, so the loser reads
  `None` and polls again rather than running the same turn twice.

### The panel polls while a turn waits

The page shows every ask this cycle holds, newest first, with its kind, its status, the
worker that took it, and its message. A finished turn names the turn it wrote. An errand ask
names the report it stored, the issues it filed, or the sentence it concluded with.

htmx swaps the `/cycles/<cycle id>/turns` fragment into the panel every `POLL_SECONDS`
seconds, which is 10. The detail page and the fragment render one partial, so the list cannot
drift between the two.

The `hx-trigger` attribute appears only while a turn is unfinished. A page where every turn is
`done` or `failed` stops polling, because nothing on it can change until a person asks again.

### Refusals

The route tells four failures apart, because the right answer differs for each one.

| Failure | What the person reads |
| --- | --- |
| The cycle is absent | 404, rather than a flash. The redirect would land on a 404 page. |
| The CSRF token is stale | Reload the page and try again. |
| The message is empty or over `MAX_MESSAGE` | That message is empty or too long. |
| A turn already waits | The sentence `ContinuationQueue` raised. |

The second and third both fail one `validate_on_submit` call, so the route reads
`form.message.errors` to pick the sentence. A person told to reload a page whose message was
simply too long reloads for nothing.

## The requested Jira issue, and why the page files nothing

The target page is the widest write in the UI. Every other one changes a record this project
owns. This one makes the worker create an issue on a Jira board other people read.

The web process holds no Jira credential, and `tests/test_compose.py` enforces that. So the
button cannot file the issue even if it wanted to. It writes one record reading `requested`,
and the worker files the issue on its next idle poll. The page then shows the issue key.

```console
$ curl http://127.0.0.1:8080/api/v1/targets/demo-logging/ticket
$ curl -X POST http://127.0.0.1:8080/api/v1/targets/demo-logging/ticket
```

The `GET` returns the composed draft and the stored record together, because both answer one
question. The draft is composed on every read rather than stored, so the preview and the filed
issue are the same bytes.

The `POST` refuses three things. An unknown target answers 404. A target that passes answers
409, and so does a target that already carries an open issue. The refile window never
answers 409, because a person is informed of it and never blocked by it.

A `failed` record renders the whole Jira rejection body as an error block at the bottom of the
page. Nothing truncates it. A board refuses a create for reasons that are specific to that
board, and the body names which.

## The work queue page carries two filters

The status comes from the record index. The sprint flag comes from Jira, which
`WorkQueue.refresh` writes onto each item once per poll, so `/work/?sprint=1` reads a stored
answer rather than asking Jira per page view.

Both are links rather than a form, so neither needs a CSRF token. A read takes no token, and
a filter a person can bookmark is worth more than one they have to post.

The two combine, and the order costs something. The status index returns the rows, and the
sprint flag then drops some of them. So the limit counts rows before the filter, and a page
asking for both can return fewer rows than the limit while more matching items exist. That is
the cost of filtering a status index on a second field, and the alternative is a query Jira
answers rather than the store.

## What an errand left shows on the issue page

A `sb:report` errand writes markdown to the blob store and the key onto the work item.
`/work/<issue-key>` reads the blob and renders it inside a `<pre>` block.

**The report renders as text, not as markup.** Every text field on a work item is untrusted,
because anyone who can comment on an issue can write into it. A model wrote the report, and
that model read whatever the repository holds, so the report is no different. The target
page renders target guidance the same way and for the same reason.

A key the blob store cannot answer for renders the page anyway, with a line saying the
report is not there. The work item already says the run finished, and a page that said so
and then failed would be worse than a page that says the report is gone.

A `sb:ticket` errand records the issues it filed, and the page lists each one as a link to
its own work page. Each child is ordinary cycle work, so each has a page of its own.

## The settings page answers one question

`/settings/` answers whether this process can reach the models the configuration names. A
shell answers the same question with four commands. `sodbreak llm list` names the backends,
`sodbreak llm roles` maps a council seat to a backend, `sodbreak llm check` reports whether a
run can start, and `sodbreak config show` prints the resolved values. A person who watches a
stuck loop in a browser has no shell, so the page gathers all four.

`/settings/` is the platform settings page, and an admin reads it. It edits no process
configuration: a change to the backends, the roles, or the providers goes in
`config/sodbreak.toml` or in the environment, and the process restarts. It lists the users,
with the admin flag, the disable switch, and the subject reset. The `[project]`, `[jira]`,
and `[forge]` sections render with a note that they seed the first project only, because a
project's own configuration lives on the record and an owner edits it at
`/p/<project_id>/settings/`. See [projects](projects.md#what-an-owner-configures) and
[Configuration](configuration.md) for the `[providers]` section the page reports on.

It does carry one control. The worker queue section holds the same switch the dashboard
holds, because this is the page a person opens to ask what the worker is doing, and holding
the worker is the next thing they want. That is not a configuration write. The switch lives
on the project record and a worker reads it from there, so it needs neither the
authentication nor the record decision a configuration write still needs.

Reading the switch is the one store read on this page, and it is guarded. A person reads
this page to work out why something is broken, and a record store that does not answer is
one of the things that can be broken. So a failed read renders the section as unavailable,
offers no button, and leaves the backend table rendering.

Two rules keep a credential off the page.

No value of a secret renders
: `ProviderCheck` reports an argument by name alone. So the page prints the variable name and
  whether the value resolved. A default renders only for an argument that is not a secret.

The configuration block comes from `Settings.redacted`
: A set secret renders as a mask, and an unset one renders as null. That is the same payload
  `sodbreak config show` prints.

One thing the page does expose is deployment topology. It names every endpoint and every
variable the configuration reaches for. That is why the page is an admin's alone.

## htmx is vendored, pinned, and served from this origin

The pages load no JavaScript bundle. No bundler enters the repository, and no build step runs.
htmx swaps two fragments, the council transcript and the requested turns panel, and those are
the only moving parts.

`web.htmx_url` defaults to `/static/htmx.min.js`, which this package ships. So a fresh clone
polls out of the box, and nothing third party loads at runtime. A default pointing at a public
CDN would load a third party script on every page with nothing checking what arrived. That is
the failure the `owasp-a08-integrity-failures` target scores, and this project scores itself.

### The pin is the record

`web-assets.toml` is to a vendored script what `mise.toml` is to an OS tool. It names the
version, the release URL, the destination, and both digests.

```console
$ make vendor-htmx     # fetch the pinned build and verify it
$ make vendor-check    # hash the committed file and report whether it matches
```

Three things hold the pin together.

1. **The committed file is byte for byte what upstream published.** So the recorded `sha256`
   is reproducible from the release URL by anyone.
2. **`tests/test_web_assets.py` hashes the committed file.** A swapped file is a failed test
   rather than a silent change. That is the same tie `tests/test_compose.py` makes between
   `mise.toml` and the sandbox image.
3. **The whitespace hooks skip the path.** A hook that appended one newline would change the
   digest and break the first claim. `.pre-commit-config.yaml` says so at the exclude.

To move a version: edit `version` in `web-assets.toml`, run `make vendor-htmx`, and commit
the file with the digests the command prints.

:::{note}
The pin names htmx 2, not htmx 4. The templates use `hx-get`, `hx-trigger`, and `hx-swap`,
which is the htmx 2 attribute set. htmx 4 ships an `htmx-2-compat` shim beside its own build,
which is direct evidence that it changed behavior this project has not read yet. 2.0.11
shipped after 4.0.0, so the 2 line is current rather than abandoned. `possible_todo.md` holds
the upgrade.
:::

### Two overrides stay available

Set `SODBREAK_WEB_HTMX_URL` to a CDN, and set `SODBREAK_WEB_HTMX_INTEGRITY` to the `integrity`
value in `web-assets.toml`. The browser then checks the hash of what it loaded. A same origin
file needs no such check, which is why the integrity default is empty.

Set `SODBREAK_WEB_HTMX_URL` to an empty value, and no page loads a script at all. Every page
still renders and every link still works. The fragments stop refreshing themselves, and the
transcript page offers a refresh link instead. The routes answer either way, because a poll
and a page load reach one handler.

## The API, and why it carries a name prefix

flask-smorest builds the OpenAPI document from the marshmallow schemas. The document renders
at `{api_prefix}/openapi.json`, which is `/api/v1/openapi.json` by default.

```{list-table}
:header-rows: 1
:widths: 30 70

* - Blueprint
  - Reads
* - `api-health`
  - Whether each store answers. A degraded store reports which one.
* - `api-cycles`
  - The cycle list, one cycle with its stages, both scorecards, and the plan.
* - `api-targets`
  - The loaded library, one target with its rubric, and the latest verdict.
* - `api-councils`
  - One council run, its ballots by round, and its transcript.
* - `api-work`
  - The work queue, one issue with its lease, its questions, and its rejections.
* - `api-questions`
  - The question queue, filtered by status.
* - `api-projects`
  - The projects the principal may read, one project, and its members.
* - `api-queue`
  - The platform queue across every readable project.
```

Every blueprint but `api-health` registers under `/projects/<project_id>`, and the two
health endpoints and the OpenAPI document are the only public paths. Everything else needs a
bearer token. See [the API side of authentication](auth.md#the-api-a-bearer-token-and-nothing-else).

One application holds the pages and the API, so the two share one blueprint namespace. The API
blueprints therefore register under an `api-` prefix. flask-smorest uses the Flask blueprint
name as the OpenAPI tag, so the tags carry that prefix too.

The document paths carry the URL prefix. An endpoint registered as `/health` appears as
`/api/v1/health`, because `register_api` supplies the prefix rather than the blueprint.

## Two schema systems, on purpose

pydantic owns the domain and every model call. marshmallow owns the HTTP edge. The project
carries both, and the line between them is one module.

`web/api/schemas.py` holds the marshmallow schemas. `web/api/adapters.py` converts. An API
contract that changes independently of an internal model is usually what a documented API
wants, so the duplication buys something.

The risk is drift. `SCHEMA_MODELS` names every pair, and one test walks the table and round
trips a fully populated instance through each schema and back.

```python
assert load(schema(), model, dump(schema(), instance)) == instance
```

Two more tests make that honest. One asserts the schema declares every model field and no
extra field. One asserts the test instance fills every field, because an instance holding a
default in an optional field would pass while the schema declared half the fields.

## The error page checks the request path

flask-smorest registers one handler for every `HTTPException`. A handler registered for a
specific status code beats it.

So `_register_error_pages` cannot register a plain 404 page. That page would answer the API's
own 404 as well, and a JSON client would read a stylesheet link rather than a message. The
handler reads `request.path` and delegates to the flask-smorest handler for an API path.

A page 404 renders HTML with the navigation intact. An API 404 stays JSON. One test asserts
each, because the handler reads as an ordinary error page registration and the next reader
would not suspect it.

## Running it

`sodbreak serve` runs the Werkzeug development server. It serves one developer well and a
cluster badly.

A container runs `gunicorn sodbreak.web.wsgi:application`. That module builds one application
at import time, because gunicorn needs a module level callable. A gunicorn worker takes no
command line argument, so every value comes from the environment and from the TOML file. See
[configuration](configuration.md).

Set `SODBREAK_WEB_SECRET_KEY` for any deployment. A process with no key generates one and logs
a warning. A generated key breaks a session across a restart, so a form a browser already
holds reports itself stale after the restart.

:::{warning}
Two processes that each generate a key break every form, not only the forms open across a
restart. Flask signs the session cookie with that key, and the CSRF token lives in the
session. Worker A renders the page and worker B receives the post, so worker B reads a cookie
it cannot decode. flask-wtf logs `The CSRF session token is missing` and answers 400. The
failure follows whichever worker answers, so it looks random.

The image passes `--preload` to gunicorn for this reason. The master builds the application
once and forks, so every worker inherits one key. The flag is a correctness fix here rather
than a speed option, and `tests/test_compose.py` guards it against a later edit.

A 400 from a stale form renders a page that says to reload. A bare werkzeug 400 named no
cause, and a person pressing a retry button read it on a real failure.
:::
