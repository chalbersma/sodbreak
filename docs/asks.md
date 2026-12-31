# Asks, rejection, and the rebase

A person talks to a finished cycle in three ways. They ask it for something, they reject what
it delivered, or they ask it to rebase. All three are writes a person makes on the cycle page
or the issue page, and the worker does the work on its next poll.

## Asks

An ask is one record a person writes on one cycle. For a long time the only ask was a turn:
tell the agent what to do next, and it continues the conversation the last Act run saved. The
ask now carries a kind, and the worker dispatches on it.

| Kind | What the worker does | Where the result lands |
| --- | --- | --- |
| `turn` | runs one more Act turn in the saved conversation, with the message as the whole instruction | a stage record and a transcript, as before |
| `pr` | runs a turn framed to finish the work and deliver a pull request, and fails unless one exists afterwards | the same, plus the pull request link |
| `report` | runs the report errand over the cycle's issue, narrowed to the message | the report blob, linked from the ask |
| `tickets` | runs the planning errand that files Jira issues, narrowed to the message | the filed issue keys on the ask |
| `ops` | runs the ops errand, narrowed to the message | the one sentence it concluded with, and a Jira comment |
| `rebase` | rebases the work branch onto the default branch | a `rebase` stage record and a transcript |
| `summary` | posts the weekly Jira comment for the week the message names again, rebuilt from the stored rows | the comment id on the ask, and the comment itself |

A `summary` ask runs no model and adds no row. The work page offers it as a button with a
week selector, because the week is the issue's rather than one cycle's, and it queues the
ask on the issue's latest cycle. The message is the ISO week, such as `2026-W52`, and an
unshaped message means the current week. Two reasons to press it: Jira was down when a row
landed, so the record holds rows the comment does not show, or the week is still running
and somebody wants the comment now rather than at the next cycle.

An errand ask mounts the repository read only, as a labelled errand does, and its prompt
carries the issue text as data and the person's message as the instruction. The three errand
kinds post the Jira comment the labelled errand posts, so the board reads the same whichever
door the ask came through.

The cycle page's form offers every kind, and `POST /api/v1/projects/<id>/cycles/<cycle>/asks`
takes `{kind, message}`. `sodbreak cycle ask --cycle ID --kind KIND --message TEXT` queues
the same record from a terminal. One cycle holds one waiting ask, whatever its kind, so a
second ask is refused until the first has run. The asks panel on the cycle page shows the
kind, the worker that took it, and what it delivered.

## Rejection

A cycle delivered and its pull request is open, and what it delivered is wrong. A person
rejects it with a note, from the issue page or the cycle page, with `sodbreak work reject`, or
with `POST /api/v1/projects/<id>/work/<key>/rejections`. Three things happen, in an order a
crash leaves sensible.

1. The rejection record lands in the issue's partition, with the note, the author, and the
   time. It is the note the next cycle reads, so it is written first.
2. The cycle is marked rejected, so its page says who sent it back and when.
3. The issue returns to the queue with `discard_commits` set, so the next cycle starts from
   the default branch and its push forces with a lease, exactly as a requeue with the discard
   box does.

The next cycle reads the note twice. The planning council reads it under the issue text, as
instructions from the person who owns the work, so the plan addresses it rather than repeating
the rejected approach. The Act agent reads the same lines between the issue and the plan. The
issue page lists every rejection with its author, and the weekly summary draws the rejected
cycle as a critical row.

Only the issue's latest cycle can be rejected, and only when both the issue and the cycle read
done. An older cycle's branch no longer exists, and a running cycle would race the worker. The
writer refuses a second rejection of one cycle.

sodbreak closes no pull request. The forced push replaces its content. A person who wants no
rerun at all labels the issue `sb:wait` or pauses the queue instead.

## The rebase

A pull request that sat for a week falls behind the default branch, and a reviewer asks for
a rebase before merging. The `rebase` ask does it in the worker, and the agent is kept out of
the git commands on purpose.

1. The worker adopts the cycle's worktree, fetches, and records every commit origin holds on
   the branch that the worktree lacks. Those are commits a person pushed by hand, and they
   ride along rather than being pushed over.
2. It fast forwards onto what origin holds. A worktree that holds a commit origin lacks has no
   safe fate in a rebase, so the run refuses and the branch is as it was.
3. It runs `git rebase` onto the default branch. A clean rebase finishes here.
4. git stops on a conflicting commit and names the files. The `rebaser` model, or the actor
   when no such role is configured, reads those files and writes each one with no marker
   left. It runs no `git add` and no `git rebase --continue`. The platform refuses a file that
   still holds a marker, stages the rest, and continues. Each conflicting commit is one round
   under `budget.rebase_*`, and `MAX_ROUNDS` bounds the loop.
5. A conflict nobody can resolve, an exhausted budget, a marker left behind, or a round that
   raised all abandon the rebase whole. `git rebase --abort` puts the branch back, and the
   record says why.
6. A finished rebase pushes with `--force-with-lease` on the sha origin held at the fetch, so
   a commit pushed in the meantime stops the push rather than disappearing.

The run writes a `rebase` stage record on the cycle, with the transcript as a blob, so the
cycle page shows it beside the four stages. The weekly summary draws the rebase as a
milestone. The commits a person pushed that the rebase carried along are not rows of the
rebase: the summary gathers every commit on every branch of the issue off origin on each
publish, and draws each one as a milestone at the moment its author made it. See
[the weekly summary](jira.md#branches-a-person-can-push). `budget.rebase_run_usd = 0.0` lets
a clean rebase through and abandons one that conflicts rather than asking a model.
