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

:var TRANSCRIPT_LABEL: The blob key label a transcript carries, and the prefix the page
    accepts.
"""

from __future__ import annotations

from flask import Blueprint, abort, render_template, request

from sodbreak.models.cycle import CycleStatus, Stage
from sodbreak.web.context import context
from sodbreak.web.forms import RequeueForm

__all__ = ["TRANSCRIPT_LABEL", "bp"]

#: The label the Plan and Act stages store their transcript under. Improve stores one per
#: target, as ``transcript:<target_id>``, so the page matches on the prefix.
TRANSCRIPT_LABEL = "transcript"

bp = Blueprint("cycles", __name__, url_prefix="/cycles")


@bp.route("/")
def index() -> str:
    """List the cycles, newest first.

    :returns: The page.
    """
    ctx = context()
    wanted = request.args.get("status")
    status = CycleStatus(wanted) if wanted in set(CycleStatus) else None
    return render_template(
        "cycles/index.html",
        cycles=ctx.reader.cycles(status=status),
        statuses=tuple(CycleStatus),
        status=status,
    )


@bp.route("/<cycle_id>")
def detail(cycle_id: str) -> str:
    """Render one cycle with its stages, its plan, and both scorecards.

    :param cycle_id: The cycle id.
    :returns: The page.
    """
    ctx = context()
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
        transcript_label=TRANSCRIPT_LABEL,
    )


@bp.route("/<cycle_id>/stages/<int:index>/transcript")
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
    ctx = context()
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
