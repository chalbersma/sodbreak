"""The dashboard, the maturity decision, and the queue switch.

The dashboard plots one row per maturity band rather than one project average. Raising
maturity activates new targets, and a new target starts low by definition. One average
would collapse right after a success, which reads as a fault and discourages the thing the
loop is for.

The page also carries the maturity proposal. Promotion is the one decision in the loop with
no undo that matters, so a person confirms it here. A refusal is recorded too, because the
next cycle may raise the same proposal and a reader needs to know this one was seen.

It carries the queue switch for a different reason. A pause is the one control a person
reaches for when something is going wrong, so it belongs on the first page rather than three
clicks in. The switch holds every new pickup and stops no cycle already running. The header
badge reads ``paused`` on every page while it is set, because somebody who pauses the queue
and then walks to another page must not have to remember.

:var RECENT_CYCLES: How many cycles the dashboard lists.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from flask import Blueprint, flash, redirect, render_template, url_for
from werkzeug.wrappers import Response

from sodbreak.models.auth import Role
from sodbreak.models.score import MaturityMove
from sodbreak.web.forms import ProposalForm, QueuePauseForm
from sodbreak.web.scope import scope
from sodbreak.web.security import actor, requires
from sodbreak.web.writer import PauseError, ProposalError

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.models.score import MaturityProposal, ProjectState

__all__ = ["RECENT_CYCLES", "RETURN_PAGES", "bp"]

#: How many cycles the dashboard lists.
RECENT_CYCLES = 5

#: Where :func:`pause` may send a person afterwards, by the key the form carries.
#:
#: Two pages hold the queue switch, and each one has to redirect back to itself. A person
#: who pauses from the settings page and lands on the dashboard has lost their place.
#:
#: The form field holds a key from this table rather than a URL. A redirect target a person
#: can edit is an open redirect, which the ``owasp-a01-broken-access-control`` target scores,
#: and nothing about this form needs a target the application does not already know.
RETURN_PAGES: dict[str, str] = {
    "dashboard": "dashboard.index",
    "settings": "project_settings.index",
}

bp = Blueprint("dashboard", __name__)


@bp.route("/")
@requires(Role.WATCHER)
def index() -> str:
    """Render the dashboard.

    :returns: The page.
    """
    ctx = scope()
    state = ctx.reader.project()
    return render_template(
        "dashboard.html",
        state=state,
        bands=ctx.reader.bands(ctx.registry),
        cycles=ctx.reader.cycles(limit=RECENT_CYCLES),
        questions=ctx.reader.open_questions(limit=RECENT_CYCLES),
        proposal=_open_proposal(state),
        form=ProposalForm(),
        pause_form=QueuePauseForm(),
        pass_level=ctx.reader.pass_level,
    )


@bp.route("/project/proposal", methods=["POST"])
@requires(Role.OWNER)
def decide() -> Response:
    """Confirm or refuse the open maturity proposal.

    The pressed button names the decision. A post that names neither does nothing, which is
    what a replayed form with no button value should do.

    A maturity change is an owner's decision. It changes what every later cycle scores, so
    the actor role is not enough.

    :returns: A redirect back to the dashboard.
    """
    form = ProposalForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and decide again.", "error")
        return redirect(url_for("dashboard.index"))
    writer = scope().writer
    try:
        if form.confirm.data:
            state = writer.confirm_proposal(by=actor())
            flash(f"the project now runs at maturity {state.maturity}.", "ok")
        elif form.reject.data:
            writer.reject_proposal(by=actor())
            flash("the maturity stays where it is.", "ok")
    except ProposalError as exc:
        flash(str(exc), "error")
    return redirect(url_for("dashboard.index"))


@bp.route("/project/pause", methods=["POST"])
@requires(Role.OWNER)
def pause() -> Response:
    """Hold every new pickup, or let them resume.

    The pressed button names the decision, which is what :func:`decide` does for the same
    reason. A post that names neither does nothing. The switch is an owner's, because it
    holds every actor's work at once.

    The flash says the hold is not immediate. A worker tests the switch between polls, so a
    cycle already running finishes first, and a person who presses pause and then watches an
    Act run keep going needs to know that is the design.

    The dashboard and the settings page both post here, and the form names which one. See
    :data:`RETURN_PAGES`.

    :returns: A redirect back to the page the form came from.
    """
    form = QueuePauseForm()
    back = url_for(RETURN_PAGES.get(form.back.data or "", "dashboard.index"))
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and decide again.", "error")
        return redirect(back)
    writer = scope().writer
    try:
        if form.pause.data:
            writer.pause_queue(True, by=actor())
            flash(
                "the queue is paused. A cycle already running finishes, and no worker "
                "claims anything new.",
                "ok",
            )
        elif form.resume.data:
            writer.pause_queue(False, by=actor())
            flash("the queue is running. A worker claims again on its next poll.", "ok")
    except PauseError as exc:
        flash(str(exc), "error")
    return redirect(back)


def _open_proposal(state: ProjectState) -> MaturityProposal | None:
    """Return the proposal that still waits on a person.

    :param state: The project state.
    :returns: The proposal, or ``None`` when none waits.
    """
    proposal = state.proposal
    if proposal is None or proposal.applied or proposal.move is MaturityMove.HOLD:
        return None
    return proposal
