"""The cycle pages.

The list page reads the status index, one status at a time. The detail page reads one
partition, which returns the cycle, its four stage records, and its verdicts.

Observe records its verdicts under its own cycle id, so its councils cannot overwrite what
Improve wrote. The detail page therefore shows two scorecards, and
:meth:`~sodbreak.web.reader.StoreReader.verdicts` holds the id rule.

A failed cycle that came from an issue carries the requeue form as well. A person who reads
a failure reads it here, so the retry belongs here too. The form posts to the work route
rather than to a cycle route, because the queue holds the retry and a cycle record is
history. The redirect then lands on the work item, which is where the new cycle appears.

The Stages table links each transcript it recorded. A stage summary says one Act run made 33
tool calls and failed two steps. It cannot say which command the model ran, what came back,
or which call the sandbox refused. The transcript holds that, and a person reading a failure
needs it. See :func:`transcript`.

The page also holds the form that asks for another Act turn. See :func:`say`. The turn runs
in a worker rather than in the request, so the panel polls until the status moves. The
council transcript page already holds that pattern.

:var TRANSCRIPT_LABEL: The blob key label a transcript carries, and the prefix the page
    accepts.
:var POLL_SECONDS: How often the requested turns panel refreshes.
"""

from __future__ import annotations

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from werkzeug.wrappers import Response

from sodbreak.loop.continuations import ContinuationError
from sodbreak.models.auth import Role
from sodbreak.models.cycle import AskKind, Cycle, CycleStatus, Stage
from sodbreak.web.forms import RejectForm, RequeueForm, SayForm
from sodbreak.web.scope import scope
from sodbreak.web.security import actor, requires

__all__ = ["POLL_SECONDS", "TRANSCRIPT_LABEL", "bp"]

#: The label the Plan and Act stages store their transcript under. Improve stores one per
#: target, as ``transcript:<target_id>``, so the page matches on the prefix.
TRANSCRIPT_LABEL = "transcript"

#: How often the requested turns panel refreshes, in seconds.
#:
#: A turn runs an agent for minutes, so this is slower than the council poll. A council
#: transcript grows line by line and a reader watches it. A turn moves through three
#: statuses and nothing else.
POLL_SECONDS = 10

bp = Blueprint("cycles", __name__, url_prefix="/cycles")


def _turn_panel(cycle_id: str) -> dict[str, object]:
    """Build what the requested turns panel renders from.

    The detail page and the poll route render one partial, so both supply one mapping. A
    Jinja filter cannot call :meth:`~sodbreak.models.cycle.Continuation.is_finished`, because
    ``selectattr`` takes the bound method rather than its result. So the pending flag is
    computed here. :meth:`~sodbreak.models.cycle.Cycle.limited_stages` exists for the same
    reason.

    :param cycle_id: The cycle id.
    :returns: The template arguments.
    """
    found = scope().writer.said(cycle_id)
    return {
        "cycle_id": cycle_id,
        "turns": found,
        "pending": any(not one.is_finished() for one in found),
        "poll_seconds": POLL_SECONDS,
    }


@bp.route("/")
@requires(Role.WATCHER)
def index() -> str:
    """List the cycles, newest first.

    :returns: The page.
    """
    ctx = scope()
    wanted = request.args.get("status")
    status = CycleStatus(wanted) if wanted in set(CycleStatus) else None
    return render_template(
        "cycles/index.html",
        cycles=ctx.reader.cycles(status=status),
        statuses=tuple(CycleStatus),
        status=status,
    )


@bp.route("/<cycle_id>")
@requires(Role.WATCHER)
def detail(cycle_id: str) -> str:
    """Render one cycle with its stages, its plan, and both scorecards.

    :param cycle_id: The cycle id.
    :returns: The page.
    """
    ctx = scope()
    cycle = ctx.reader.cycle(cycle_id)
    if cycle is None:
        abort(404)
    return render_template(
        "cycles/detail.html",
        cycle=cycle,
        plan=ctx.reader.plan(cycle_id),
        improve=ctx.reader.scorecard(cycle, Stage.IMPROVE),
        observe=ctx.reader.scorecard(cycle, Stage.OBSERVE),
        verdicts=ctx.reader.verdicts(cycle_id, Stage.IMPROVE),
        pass_level=ctx.reader.pass_level,
        form=RequeueForm(),
        say_form=SayForm(),
        reject_form=RejectForm(),
        rejectable=_rejectable(cycle),
        turn_tokens=ctx.settings.budget.turn_tokens,
        transcript_label=TRANSCRIPT_LABEL,
        **_turn_panel(cycle_id),
    )


def _rejectable(cycle: Cycle) -> bool:
    """Report whether the page should offer the reject form for one cycle.

    The writer holds the rule. This repeats the cheap half of it, so the page shows the form
    only where a press could succeed. A stale page still reaches the writer's check.

    :param cycle: The cycle on the page.
    :returns: True for a done, unrejected cycle whose issue's latest cycle this is.
    """
    if cycle.status is not CycleStatus.DONE or cycle.rejected_at is not None:
        return False
    if not cycle.work_item_key:
        return False
    item = scope().reader.work_item(cycle.work_item_key)
    return item is not None and bool(item.cycle_ids) and item.cycle_ids[-1] == cycle.id


@bp.route("/<cycle_id>/turns")
@requires(Role.WATCHER)
def turns(cycle_id: str) -> str:
    """Render the requested turns alone, for the page to poll.

    htmx swaps this fragment into the panel, so a queued turn shows ``running`` and then
    ``done`` with no page reload. The fragment is the same partial the detail page includes,
    which keeps one list rather than two.

    :param cycle_id: The cycle id.
    :raises HTTPException: 404 when the store holds no such cycle.
    :returns: The fragment.
    """
    if scope().reader.cycle(cycle_id) is None:
        abort(404)
    return render_template("cycles/_turns.html", **_turn_panel(cycle_id))


@bp.route("/<cycle_id>/say", methods=["POST"])
@requires(Role.ACTOR)
def say(cycle_id: str) -> Response:
    """Ask one cycle to run one more Act turn.

    The request queues the turn and returns. It runs no agent, because a turn takes minutes
    and a request answers in milliseconds. The worker claims the turn on its next poll.

    An absent cycle aborts rather than flashing. The redirect lands on the detail page, and
    that page answers 404 for the same cycle, so a flashed sentence would never be read.
    :meth:`~sodbreak.loop.continuations.ContinuationQueue.ask` still carries its own check,
    which covers a cycle deleted between these two reads.

    A missing token and a bad message both fail one call, so the two get their own sentence.
    A person told to reload a page whose message was simply too long reloads for nothing.

    :param cycle_id: The cycle id.
    :returns: A redirect back to the cycle.
    """
    if scope().reader.cycle(cycle_id) is None:
        abort(404)
    form = SayForm()
    if not form.validate_on_submit():
        if form.message.errors:
            flash("that message is empty or too long. Try again.", "error")
        else:
            flash("that form is stale. Reload the page and try again.", "error")
        return redirect(url_for("cycles.detail", cycle_id=cycle_id))
    kind = AskKind(form.kind.data or AskKind.TURN.value)
    try:
        scope().writer.say(cycle_id, form.message.data or "", by=actor(), kind=kind)
    except ContinuationError as exc:
        flash(str(exc), "error")
    else:
        flash(f"the {kind} ask is queued. The worker takes it on the next poll.", "ok")
    return redirect(url_for("cycles.detail", cycle_id=cycle_id))


@bp.route("/<cycle_id>/stages/<int:index>/transcript")
@requires(Role.WATCHER)
def transcript(cycle_id: str, index: int) -> str:
    """Render one transcript a stage recorded.

    The label arrives as a query argument, because a stage may hold several. Improve stores
    one transcript per target, and the label names which. The default reads the single
    transcript that Plan and Act each store.

    The page does not poll. A council transcript grows while its council runs, so the
    council page refreshes itself. A stage writes its transcript once, after the stage
    finishes, so there is nothing here to refresh.

    :param cycle_id: The cycle id.
    :param index: Which stage of the cycle, counting from zero.
    :raises HTTPException: 404 when the cycle, the stage, or the label is absent.
    :returns: The page.
    """
    ctx = scope()
    cycle = ctx.reader.cycle(cycle_id)
    if cycle is None:
        abort(404)
    record = next((one for one in cycle.stages if one.index == index), None)
    if record is None:
        abort(404)
    label = request.args.get("label", TRANSCRIPT_LABEL)
    # A stage also records a plan and a diff, and neither is JSON Lines. Rendering one here
    # would report zero events rather than say the page cannot read it.
    if not label.startswith(TRANSCRIPT_LABEL) or label not in record.blob_keys:
        abort(404)
    return render_template(
        "cycles/transcript.html",
        cycle=cycle,
        record=record,
        label=label,
        key=record.blob_keys[label],
        events=ctx.reader.stage_transcript(record, label),
    )
