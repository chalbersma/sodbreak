# Jira

Jira is the only queue. An issue is the unit of work, and sodbreak owns no backlog of its
own. [The cycle loop](loop.md) says how the worker claims an issue, how the lease works, and
how the start delay holds a new issue back.

This page says what sodbreak writes back.

## What sodbreak writes

sodbreak writes three things to an issue, and nothing else.

A status change
: The queue moves the issue between its own states through the stored work item. It changes
  no Jira workflow state, so a board with a custom workflow needs no mapping.

A question comment
: A stage that needs an answer posts one comment and parks the cycle. The comment carries a
  marker and states the exact reply format. `jira.comment_on_question` turns this off. See
  [the question queue](loop.md#the-question-queue-with-two-doors).

A weekly summary comment
: What the rest of this page covers.

Every comment goes up in wiki markup. The client pins `api_version="2"` on Jira Cloud and on
Data Center both, because version 3 takes a document tree instead.

## The weekly executive summary

A cycle finishes and nothing tells the person who filed the ticket what happened. The record
exists. The cycle holds every stage, the plan holds the rationale, and the commit subject
already wrote the one line version. All of it sits in the dashboard and in git, and none of
it reaches the issue.

So a delivered cycle writes that answer onto the issue, in prose, grouped by day.

### One comment per ISO week

A long lived issue runs many cycles. One comment per cycle would bury the issue under noise.
So one comment covers one ISO week.

1. The first delivered cycle of a week posts a new comment.
2. Every later cycle in that same week edits the existing comment.
3. A cycle in a new week posts a new comment, and leaves the old one alone.

A reader then scrolls one comment per week of work. Each one reads as a timeline.

The week comes from the ISO calendar, so it runs Monday to Sunday and reads as `2026-W52`.
Two cycles that straddle Sunday midnight land in two weeks and get two comments.

### What one comment holds

```text
[sodbreak:summary:SOD-412:2026-W52]

h3. sodbreak worked on SOD-412 this week

Week 2026-W52. 2 cycles this week, 11 on this issue to date.

!sodbreak-SOD-412-2026-W52-3.png|thumbnail!

h4. Monday 21 December

* feat(loop): give a failed check its own repair pass
** The agent added a repair pass that runs after the repository checks fail. A failed
   lint run now gets one focused fix instead of ending the cycle.
** [Pull request|https://github.com/chalbersma/sodbreak/pull/1]

h4. Tuesday 22 December

* docs(configuration): document the summary settings
** The configuration page now lists the four settings the weekly comment reads.

----
Written by sodbreak. It edits this comment on each cycle in week 2026-W52.
Days read in America/Los_Angeles.
```

The first line is the marker, and it follows the same convention a question comment uses. It
is how a reader, and a later recovery path, recognise a sodbreak comment.

The header states two counts. The first covers this week. The second covers the whole issue,
across every week, so a reader of one comment still learns the total.

Each bullet is one cycle. The headline is the commit subject the cycle already wrote. The
paragraph under it is what a model wrote. A pull request gets its own line.

### Who writes which part

A model writes one paragraph per cycle, once. sodbreak stores it and never rewrites it. So a
cycle on Friday does not pay a model to restate Monday's work.

sodbreak then assembles the whole comment from the stored paragraphs. That makes
{func}`~sodbreak.jira.summary.comment_body` a pure function of the stored record, so a test
reads it with no Jira and no model.

The paragraph runs on the `summarizer` role. The model reads what the cycle already wrote and
nothing else. It reaches no repository and it runs no tool, so the prompt is its whole world.
The persona bans invention, because this text goes to the person who filed the ticket and
nothing checks it before it does.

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
