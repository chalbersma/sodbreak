# Jira

Jira is the only queue. An issue is the unit of work, and sodbreak owns no backlog of its
own. [The cycle loop](loop.md) says how the worker claims an issue, how the lease works, and
how the start delay holds a new issue back.

This page says how the queue is composed, and what sodbreak writes back.

## One epic is the queue

A project owns one Jira project and one epic. Every issue under that epic that nobody has
finished is work for sodbreak. So sodbreak composes the query rather than reading one.

```text
parent = "ABC-12" AND statusCategory != Done ORDER BY priority DESC, created ASC
```

Queueing an issue means moving it under the epic. Taking it back means moving it out. A
person needs no JQL at all, and `jira.epic` is the whole gate on what the agent touches.
[Configuration](configuration.md#what-to-put-in-jiraepic) says why each clause is there and
what to do on a board that spells the epic link another way.

`sodbreak worker --jql` still takes a hand written query, for one run.

## The labels on an issue

A label is how a person tells sodbreak what to do with an issue. There are two families, and
they do different jobs.

| Label | Family | What it does |
| --- | --- | --- |
| `sbstandard:<target-id>` | Binding | This issue advances that maturity target. |
| `sbplan:<issue-key>` | Binding | A planning run filed this issue from that source. |
| `sb:ops` | Kind | Run this issue as an operations errand. |
| `sb:ticket` | Kind | Research a topic, then file one issue per decision. |
| `sb:report` | Kind | Research a topic, then write one markdown report. |
| `sb:wait` | Control | Hold this issue out of the queue. |

A binding label names something. A kind label chooses a runner. A control label changes when
the queue hands the issue over.

An issue that carries no kind label runs a cycle, which is what every issue did before the
kinds existed. An issue that carries two takes `sb:ops` first, then `sb:ticket`, then
`sb:report`. A frozen issue would report nothing to the person who mislabelled it, so the
conflict resolves rather than fails, and the log says which kind ran.

[Concepts](concepts.md#the-sb-labels) holds the same table as a glossary entry. The loop page
says [what each runner does](loop.md#four-kinds-of-work).

## Holding an issue back with `sb:wait`

A `sb:wait` label stops the queue from claiming an issue. The issue stays under the epic and
stays in Jira's own workflow. sodbreak just leaves it alone.

That covers the issue a person is still writing, the issue that waits on something outside
sodbreak, and the issue somebody wants to read once more before an agent touches it.

A waiting issue runs when a person presses **Release this issue for one run** on
`/work/<issue-key>`. One press buys one run. The label stays on the issue, so the next cycle
waits again until a person asks again. The release flag is cleared with the lease, beside the
token ceiling and the two branch resets.

`claim()` is the gate, because the web process and a second worker both reach it. A stale page
that still shows the button cannot start a run that way.

## The active sprint

Jira associates an issue with a sprint, and the field name differs between instances. So
sodbreak asks Jira the membership question instead of reading the field.

```text
parent = "ABC-12" AND sprint in openSprints()
```

One refresh runs that query once, collects the keys, and records `in_active_sprint` on each
item it merged. `/work/?sprint=1` then filters on the stored answer rather than asking Jira
per page view.

A board with no sprints errors on the `sprint` field. That logs once and leaves every item
outside a sprint, rather than freezing the queue.

## Two sources of work, kept apart

A cycle has two possible reasons to exist.

A person filed an issue
: The cycle serves that issue, and nothing else. The scorecard is a guardrail. A step may
  not raise a failing maturity target that the issue did not ask about.

The framework says a target fails
: The cycle serves the maturity framework, and plans from the scorecard.

Both reasons reach the worker as a Jira issue, because the framework files one. The worker
runs a cycle only when the queue hands it an issue, so framework work used to reach a cycle
only by riding inside a ticket cycle. The ticket then lost. Filing an issue makes the two
sources symmetric, and [the Plan stage](loop.md#the-plan-stage-serves-one-source) says what
each one allows the planner to do.

### The `sbstandard:` label binds an issue to a target

A Jira label of `sbstandard:<target-id>` says the issue advances that target. A target id
already matches the label shape, so no mapping table sits between the two.

```text
sbstandard:owasp-a05-injection
```

The label does two jobs.

1. It tells the groom that an issue for the target exists already, so a second one never
   gets filed.
2. It widens what a ticket cycle may plan. An issue carrying the label may advance that
   target as well as deliver what it asks for.

So a person writes the label by hand to say "this ticket is for that target". A stored map
could not describe an issue a person wrote, which is why the binding lives on the issue.

## How a framework issue gets filed

The groom is the pass that files it. It runs on a worker poll that claimed no work, and
`sodbreak work groom` runs the same pass from a terminal. An idle poll is the right moment
twice over. It never delays real work, and an empty queue is when the answer matters.

One pass does six things.

1. Read the project maturity, and the latest verdict of every active target.
2. Compose a draft for every target that scores below `project.pass_level`.
3. Query the epic for an issue carrying the `sbstandard:` label, open or closed.
4. Move a drafted ticket to requested, when `jira.auto_file_framework` is on.
5. Create the issue for every requested ticket, up to `jira.max_framework_issues`.
6. Stop once the epic holds that many open framework issues.

### sodbreak writes the description, and no model does

The description is a bundle of facts the verdict already holds. The reason, the
recommendations, the citations, and the rubric anchor at the current level and at the pass
level. A model call would make the page slow, make the draft cost money, and make the
preview differ from the filed issue. So `sodbreak.jira.groom.draft_for` is a pure function.
The preview on the target page and the filed issue are the same bytes.

### A person presses the button

`jira.auto_file_framework` is off by default, so a draft waits on a person. Open
`/targets/<target-id>`, read the summary and the description, and press **File this issue**.

The web process holds no Jira credential, so the button files nothing by itself. It writes a
record, and the worker files the issue on its next idle poll. That is the same route a human
answer to a question already takes. The page then shows the issue key.

A filed issue skips the start delay. The delay exists because a person keeps editing an
issue after writing it, and sodbreak does not.

### A repeat files nothing

Step 3 is what makes the pass safe to run on every poll. The label query finds a hand written
ticket, and it finds an issue whose create answer was lost. Either one flips the record to
filed with no second create.

### The refile window

A person can close a framework issue without the target improving. A faulty council, a stale
maturity record, or a target the project cannot meet all produce that. Without a rule the
groom would file a new issue on the next poll, forever.

So a closed issue blocks a replacement for `jira.refile_after_days`, which defaults to about
six months.

| What the label query finds | The record reads | Does the groom file? |
| --- | --- | --- |
| An open issue | `filed` | No |
| A closed issue inside the window | `closed` | No |
| A closed issue past the window | `draft` | Only under auto filing |
| Nothing | `draft` or `requested` | Yes, once requested |

A person is never blocked by the window. The button records the request whatever the record
says, and the page states how many days are left so the choice is informed.
`refile_after_days = 0` stops the groom from refiling on its own at all.

### A rejection reads in full

Jira refuses a create for reasons that belong to one board. A mandatory component, a
mandatory team, or an issue type the project does not offer all read the same from here. The
rejection body names which, and that list is the only way a person learns it.

So the whole body is recorded. Nothing truncates it, and `/targets/<target-id>` renders it as
an error block at the bottom of the page. A rejection on the issue type also logs the types
the project does offer, so the record says what is allowed and not only what was refused.

A groom failure never stops the worker. The record reads `failed`, the worker keeps polling,
and a person reads the reason on the target page.

## How a planning run files its children

An issue labelled `sb:ticket` researches a topic and then files one Jira issue per decision.
Each child carries two things that tie it back.

1. A `sbplan:<source-key>` label. That is the trail, and it is the only one left when the
   link itself is refused.
2. A link of type `jira.causes_link_type`, from the source to the child.

The children carry the epic as their parent, so they land in the same queue and run as
ordinary cycle work. `jira.max_planning_issues` caps how many one run may file, for the
reason `jira.max_framework_issues` exists.

### The link direction reads backwards

The REST payload reads `outwardIssue <description> inwardIssue`. So the **source** is the
outward issue and the **child** is the inward one.

```json
{
  "type": {"name": "Causes"},
  "outwardIssue": {"key": "ABC-401"},
  "inwardIssue": {"key": "ABC-402"}
}
```

A reversed pair files a link that says the child caused the planning issue, which is the one
failure a reader of the board would never think to check.

### The link type name is not universal

Jira ships `Problem/Incident` on some sites and `Causes` on others, and an administrator
renames either one. So `jira.causes_link_type` names it, and the default is `Causes`.

A refused link leaves the child issue filed. The run reports the refusal as a note, the
worker logs that note as a warning, and the comment on the source issue marks that child as
unlinked. The work item still records the child, so the issue page still lists it. A wrong
name here costs a link rather than the work.

## What sodbreak writes

sodbreak writes six things to an issue, and nothing else.

A status change
: The queue moves the issue between its own states through the stored work item. It changes
  no Jira workflow state, so a board with a custom workflow needs no mapping.

A question comment
: A stage that needs an answer posts one comment and parks the cycle. The comment carries a
  marker and states the exact reply format. `jira.comment_on_question` turns this off. See
  [the question queue](loop.md#the-question-queue-with-two-doors).

A weekly summary comment
: What the rest of this page covers.

A new issue, for a failing target
: One issue per failing maturity target, carrying the `sbstandard:` label. A person presses
  a button on the target page, or `jira.auto_file_framework` lets the worker file it.

An errand comment
: One comment per finished errand. Each one opens by saying the run changed no file and
  opened no pull request, because that is the first thing a reader of an `sb:` issue needs
  to know. An ops comment carries what the run found. A report comment points at the issue
  page rather than repeating the report. A ticket comment lists the children and marks the
  ones that got no link.

A new issue, from a planning run
: One issue per decision an `sb:ticket` run made, carrying the `sbplan:` label and a link
  from its source.

Every comment goes up in wiki markup. The client pins `api_version="2"` on Jira Cloud and on
Data Center both, because version 3 takes a document tree instead.

## The weekly executive summary

A cycle finishes and nothing tells the person who filed the ticket what happened. The record
exists. The cycle holds every stage, the plan holds the rationale, and the commit subject
already wrote the one line version. All of it sits in the dashboard and in git, and none of
it reaches the issue.

So a delivered cycle writes that answer onto the issue, in prose, grouped by day.

### Every row the week holds

A delivered cycle is one kind of row. Five more exist, so the week reads as a timeline of the
issue rather than of the agent alone. The `commit` row is the one nobody writes: before every
publish the channel reads origin and adds a row for each commit on each branch of the issue,
whoever made it. See [branches a person can push](#branches-a-person-can-push).

| Row | Written when | Reads as | On the chart |
| --- | --- | --- | --- |
| `cycle` | a cycle delivered | the headline, the paragraph, and the pull request | one bar per stage |
| `failed` | a cycle failed | `(failed)` and the error of the stage that failed | the same bars, tagged critical |
| `rejected` | the rerun of a rejected issue starts | `(rejected by ...)` and the first line of the note | one critical bar at its moment |
| `ask` | an ask finished | `(<kind> ask by ...)` and what it concluded | one bar from its start to its end |
| `commit` | the gather read a commit off origin, on any branch of the issue | `(commit <sha7> by ... on <branch>)` and the subject | a milestone at the author time |
| `rebase` | a rebase finished or was abandoned | `(rebased)` and the summary | a milestone |

The rows sort by moment, then by kind, then by cycle id and sha, and every minute is a whole
number the record already holds, so two renders of one record produce one byte sequence.
`tests/test_jira_summary.py` renders a week holding every kind in two orders and asserts the
bytes match. The header counts delivered cycles alone, so a failed row inflates nothing. See
[asks, rejection, and the rebase](asks.md).

### One comment per ISO week

A long lived issue runs many cycles. One comment per cycle would bury the issue under noise.
So one comment covers one ISO week.

1. The first delivered cycle of a week posts a new comment.
2. Every later cycle in that same week edits the existing comment.
3. A cycle in a new week posts a new comment, and leaves the old one alone.

A reader then scrolls one comment per week of work. Each one reads as a timeline.

The week comes from the ISO calendar, so it runs Monday to Sunday and reads as `2026-W52`.
Two cycles that straddle Sunday midnight land in two weeks and get two comments.

A person can post a week again. The work page lists every stored week with its row count
and whether a comment holds it, and a button queues a `summary` ask for one week. The worker
gathers the commits, brings today's paragraph up to date, rebuilds the comment from the
stored rows, and posts or edits it. A closed day keeps its paragraph. That repairs a comment
a Jira outage lost, picks up a push nobody told sodbreak about, and answers somebody who wants
this week's comment before the week ends. See [asks](asks.md).

### What one comment holds

```text
[sodbreak:summary:SOD-412:2026-W52]

h3. sodbreak worked on SOD-412 this week

Week 2026-W52. 2 cycles and 3 commits this week, 11 cycles on this issue to date.

!sodbreak-SOD-412-2026-W52-3.png|thumbnail!

*Branches:*
* [sodbreak/sod-412/default|https://github.com/chalbersma/sodbreak/tree/sodbreak/sod-412/default]: 2 commits, [Pull request|https://github.com/chalbersma/sodbreak/pull/1]
* [sodbreak/sod-412/jane|https://github.com/chalbersma/sodbreak/tree/sodbreak/sod-412/jane]: 1 commit

h4. Monday 21 December

sodbreak added a repair pass that runs after the repository checks fail, so a failed lint run
gets one focused fix instead of ending the cycle, and opened the pull request. Jane fixed the
flaky test on her own branch in the afternoon.

* feat(loop): give a failed check its own repair pass
** [Pull request|https://github.com/chalbersma/sodbreak/pull/1]
* (commit 3f2a9c1 by sodbreak on sodbreak/sod-412/default) feat(loop): give a failed check its own repair pass
* (commit 9b0e7d4 by Jane Doe on sodbreak/sod-412/jane) test: pin the clock in the repair test

h4. Tuesday 22 December

sodbreak documented the four settings the weekly comment reads.

* docs(configuration): document the summary settings
* (commit c71d0aa by sodbreak on sodbreak/sod-412/default) docs(configuration): document the summary settings

----
Written by sodbreak. It edits this comment through week 2026-W52, and a day's paragraph is
rewritten until the day closes.
Days read in America/Los_Angeles.
```

The first line is the marker, and it follows the same convention a question comment uses. It
is how a reader, and a later recovery path, recognise a sodbreak comment.

The header states three counts. The first two cover this week: delivered cycles and commits
on any branch of the issue. The third covers the whole issue, across every week, so a reader
of one comment still learns the total.

The Branches block lists every branch of the issue origin holds, how many commits each one
added beyond the default branch, a link to the branch on the forge, and the pull request a
cycle opened from it when one exists. A commit shared by two branches counts on the first in
this order: `/default`, the bare legacy name, then the rest by name.

Under each day heading comes the day's paragraph, then its rows. A cycle row is the commit
subject the cycle already wrote and a pull request line when it opened one. A commit row
names the seven character sha, the author, and the branch.

### Who writes which part

A model writes one paragraph per day, from the rows of that day alone. While the day runs the
paragraph is rewritten whenever the day's rows change, so the comment keeps up with the
afternoon. On the first publish after the day ends it is written once more, from the whole
day, and then it is final: nothing rewrites a closed day, and a republish keeps its words. A
week therefore carries up to seven paragraphs, and a cycle on Friday never pays a model to
restate Monday's work.

sodbreak stores every paragraph on the week record and assembles the comment from the record.
That makes {func}`~sodbreak.jira.summary.comment_body` a pure function of the stored record,
so a test reads it with no Jira and no model, and a republish renders the same bytes.

The paragraph runs on the `summarizer` role through the `summary.day` prompt. The model reads
the issue title and the day's rows, each as one line naming who did the thing, and nothing
else. It reaches no repository and it runs no tool, so the prompt is its whole world. The
persona bans invention, because this text goes to the person who filed the ticket and nothing
checks it before it does.

### Branches a person can push

sodbreak works on `{prefix}{key}/default`, such as `sodbreak/sod-412/default`. The `/default`
leaf leaves room beside it. A person who clones the repository and wants their work in the
week pushes to `{prefix}{key}/<anything>` or `{prefix}{key}-<anything>`, such as
`sodbreak/sod-412/jane` or `sodbreak/sod-412-jane-tests`, and every commit they make there
becomes a row and a milestone at the moment they made it. The branch itself appears in the
Branches block. sodbreak never commits to, pushes to, or rebases a branch it did not create.

Whose commit it is comes from the author email. A commit whose author email is
`forge.committer_email` is sodbreak's, and the comment says `by sodbreak`. Any other email is a
person's, and the comment names them as git recorded them. A person who commits with
sodbreak's identity reads as sodbreak; that is their choice.

A rebase rewrites every sha. The week keeps one row per commit anyway, because a commit row is
matched by its author time, author email, and subject as well as by its sha, and a match
under a new sha replaces the stored sha in place.

A merged pull request does not make the week forget the work. A branch with nothing beyond
the default branch is looked for on the default branch's first parent line: the merge commit
whose second parent is the branch tip brought it in, and the range between its two parents is
what the branch added. A squash merge leaves the branch unmerged in git's eyes, so the plain
read still holds for it. A fast forward merge leaves no merge commit and no way to tell the
branch's commits from the default branch's own, so such a branch reads as empty; the rows the
week gathered before the merge stay.

A branch the forge deleted after its merge is read the same way, found by name. Bitbucket
writes `Merged in <branch> (pull request #N)`, GitHub writes `Merge pull request #N from
<owner>/<branch>`, and git writes `Merge branch '<branch>'`; the gather reads the merge
commits on the default branch's first parent line, matches the branch name to the issue, and
takes the range between the two parents. The Branches block names such a branch with
`(merged and deleted)` and offers no link, because the page is gone.

An issue an older build worked on holds the bare `{prefix}{key}`, with no leaf. Git cannot
hold `x` and `x/default` at the same time, one being a file and the other a directory under
`refs/heads`, so the two are never siblings. Such an issue keeps the bare branch for as long
as origin holds it, and the gather reads it as one more branch of the issue. A fresh issue
gets `/default`. Nothing renames a branch on origin.

How the commits get read is cheap by design. Every publish of a week gathers the issue's
branches through the mirror the worker already holds. Between publishes the groom runs a
sweep, at most once per `jira.summary_sweep_seconds`, which asks origin for the tip of every
work branch in one `ls-remote` and reads the log only for an issue whose tips moved since the
last sweep. The same sweep closes yesterday's paragraphs, so a day ends even when nothing else
happened to the issue. In cronjob mode the groom Job runs the sweep.

### The chart

Each comment carries a Gantt chart of the week.

Jira renders no Mermaid, so a fenced block would show as source text. sodbreak composes the
Mermaid source from the stage timestamps, renders it to a PNG through
[merman](https://github.com/Latias94/merman), and attaches the file to the issue. The comment
then embeds it by name.

```{mermaid} diags/summary-gantt.mmd
```

**The axis is the time of day, not the date.** Every bar carries one reference date, and the
section heading names the real day instead.

A calendar axis across a whole week was the obvious shape and it does not work. A rendered
week is about 2000 pixels wide, so one day is under 300 of them. A ninety minute Act run then
draws as a mark too thin to read. Folding the week onto one day makes every bar wide enough
to carry its own label, and the reader still learns the hour the stage ran. Mermaid trims the
axis to the hours the work covered, so a team that works one shift gets a chart of that
shift.

The reference date is a constant rather than today. `dateFormat HH:mm` would parse against
the render clock, and a render that straddled midnight would then place two bars on two
different days.

A stage that rounds to no minutes gets a five minute bar, because Mermaid draws nothing from
no duration.

### The attachment rotates

The file name carries the revision, as `sodbreak-<issue>-<week>-<revision>.png`. Jira keeps
two files of the same name, and the comment has to name exactly one.

So each cycle uploads a new file and removes the old one. The order matters three ways.

1. The upload runs first, so the comment never names a file that is not there yet.
2. The comment goes out second.
3. The removal of the old file runs last, so a failed removal leaves a stale file rather than
   a broken image.

### The day is the only thing that reads a zone

Every stored time in sodbreak is UTC and stays UTC. A day heading is a reading aid though,
and a person reads it in their own day.

A cycle that finishes at 18:30 Pacific is already the next day in UTC. A UTC heading would
file half a week's work under the wrong date. So `jira.summary_timezone` names the zone that
groups the days and picks the week. The default is `America/Los_Angeles`.

The footer of every comment names that zone on purpose. A reader in another zone can then see
why a cycle sits under one day and not the next.

### What writes nothing

A failed cycle
: The comment reports delivered work. Only a `done` cycle contributes.

A blocked cycle
: A blocked cycle asked a question, and the question has its own comment.

A dry run
: A dry run changes no repository, so it has nothing to report.

A replayed report
: The record names every cycle it already holds, so a second report of one cycle adds
  nothing and calls no model.

`comment_summary = false`
: The off switch. Nothing is stored and nothing is posted.

### A failure here never fails a cycle

The work already shipped by the time the comment goes out. A model that refuses, a Jira that
rejects the edit, and a chart that does not render are each a cosmetic loss.

So each failure degrades the result rather than stopping it.

| What fails | What happens |
| --- | --- |
| The model call | The commit subject carries the day, with no paragraph under it. |
| The `summarizer` role is missing | The paragraph runs on `actor`, and one line reaches the log. |
| The render | The comment goes up with no image. The text is the valuable part. |
| The upload | The same. The comment names no file. |
| A person deleted the comment | The edit reports it, and sodbreak posts a new comment. |
| Anything else | The worker logs it, and the cycle result still reaches the caller. |

### Where it is stored

One record per issue per week, under the `WORK#<issue_key>` partition. See
[the key design](storage.md#the-key-design).

The record holds every stored paragraph, the comment id, the attachment id, and the revision.
sodbreak writes it before the comment goes out, and writes it again afterwards. That order
matches the question queue, and for the same reason. A stored week with no comment is a week
a later cycle can still publish. A posted comment with no record is a comment the next cycle
would duplicate.

### The settings

| Setting | Default | What it does |
| --- | --- | --- |
| `jira.comment_summary` | `true` | Write the comment at all. |
| `jira.summary_timezone` | `America/Los_Angeles` | The zone that names a day and picks the week. |
| `budget.summary_run_usd` | `0.10` | The ceiling on one paragraph. `0.0` skips the model call. |
| `budget.summary_request_limit` | `4` | How many requests one paragraph may take. |
| `models.summarizer` | A small model | What writes the paragraph. Remove it to run on `actor`. |

See [configuration](configuration.md#the-weekly-summary).
