"""The dashboard, and the maturity decision.

The dashboard plots one row per maturity band rather than one project average. Raising
maturity activates new targets, and a new target starts low by definition. One average
would collapse right after a success, which reads as a fault and discourages the thing the
loop is for.

The page also carries the maturity proposal. Promotion is the one decision in the loop with
no undo that matters, so a person confirms it here. A refusal is recorded too, because the
next cycle may raise the same proposal and a reader needs to know this one was seen.

:var RECENT_CYCLES: How many cycles the dashboard lists.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from flask import Blueprint, flash, redirect, render_template, url_for
from werkzeug.wrappers import Response

from sodbreak.models.score import MaturityMove
from sodbreak.web.context import context
from sodbreak.web.forms import ProposalForm
from sodbreak.web.writer import ProposalError

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.models.score import MaturityProposal, ProjectState

__all__ = ["RECENT_CYCLES", "bp"]

#: How many cycles the dashboard lists.
RECENT_CYCLES = 5

bp = Blueprint("dashboard", __name__)


@bp.route("/")
def index() -> str:
    """Render the dashboard.

    :returns: The page.
    """
    ctx = context()
    state = ctx.reader.project()
    return render_template(
        "dashboard.html",
        state=state,
        bands=ctx.reader.bands(ctx.registry),
        cycles=ctx.reader.cycles(limit=RECENT_CYCLES),
        questions=ctx.reader.open_questions(limit=RECENT_CYCLES),
        proposal=_open_proposal(state),
        form=ProposalForm(),
        pass_level=ctx.reader.pass_level,
    )


@bp.route("/project/proposal", methods=["POST"])
def decide() -> Response:
    """Confirm or refuse the open maturity proposal.

    The pressed button names the decision. A post that names neither does nothing, which is
    what a replayed form with no button value should do.

    :returns: A redirect back to the dashboard.
    """
    form = ProposalForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and decide again.", "error")
        return redirect(url_for("dashboard.index"))
    writer = context().writer
    try:
        if form.confirm.data:
            state = writer.confirm_proposal()
            flash(f"the project now runs at maturity {state.maturity}.", "ok")
        elif form.reject.data:
            writer.reject_proposal()
            flash("the maturity stays where it is.", "ok")
    except ProposalError as exc:
        flash(str(exc), "error")
    return redirect(url_for("dashboard.index"))


def _open_proposal(state: ProjectState) -> MaturityProposal | None:
    """Return the proposal that still waits on a person.

    :param state: The project state.
    :returns: The proposal, or ``None`` when none waits.
    """
    proposal = state.proposal
    if proposal is None or proposal.applied or proposal.move is MaturityMove.HOLD:
        return None
    return proposal
