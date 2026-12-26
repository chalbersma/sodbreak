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
"""

from __future__ import annotations

from flask import Blueprint, abort, render_template, request

from sodbreak.models.cycle import CycleStatus, Stage
from sodbreak.web.context import context
from sodbreak.web.forms import RequeueForm

__all__ = ["bp"]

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
    )
