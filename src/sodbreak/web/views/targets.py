"""The target pages.

A target is a markdown policy file, and the library loads at startup. So the list page
reads the registry rather than the store. The detail page adds the latest verdict, which
the loop writes into the project partition.

The detail page renders the markdown body as plain text inside a block rather than as HTML.
A target file is trusted content today, but a later phase may load a target from a
repository under development, and that content is not trusted.

This blueprint carries four writes, and every one of them hands work to the worker rather
than doing it here.

A failing target gets a drafted Jira issue, and the button records a request for it. **That
record makes the worker write to a real Jira board.** The web process holds no Jira
credential, so it cannot file the issue itself. See
:meth:`~sodbreak.web.writer.StoreWriter.request_ticket`.

Two buttons ask for a score, one on the list page for every active target and one on the
detail page for a single target. **A score spends money.** A council run calls a model once
per member per round, and the sweep runs one council per active target. A web request also
cannot wait minutes for that, so both record a request and the worker runs the councils on
its next idle poll. See :meth:`~sodbreak.web.writer.StoreWriter.request_score`.

The last one is the maturity goal, and it is the widest write in the web process. Maturity
decides which targets are active, which decides what the councils score, what the quorum
counts, and which failures the groom files an issue for. See
:meth:`~sodbreak.web.writer.StoreWriter.set_maturity`.
"""

from __future__ import annotations

import datetime as dt

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from werkzeug.wrappers import Response

from sodbreak.models.auth import Role
from sodbreak.storage.keys import EVERY_TARGET
from sodbreak.web.forms import (
    MaturityGoalForm,
    RequestTicketForm,
    ScoreAllForm,
    ScoreTargetForm,
)
from sodbreak.web.scope import scope
from sodbreak.web.security import actor, requires
from sodbreak.web.writer import MaturityError, ScoreError, TicketError

__all__ = ["bp"]

bp = Blueprint("targets", __name__, url_prefix="/targets")


@bp.route("/")
@requires(Role.WATCHER)
def index() -> str:
    """List the targets.

    A ``tag`` or ``maturity`` query value filters the list. The filter links on the page
    carry them, so a person needs no form.

    The page also carries the two project wide writes: the maturity goal, and a score of
    every active target. The goal field shows the stored maturity rather than the filter, so
    a person who filtered the list does not then move the goal by accident.

    :returns: The page.
    """
    ctx = scope()
    registry = ctx.registry
    maturity = request.args.get("maturity", type=int)
    found = registry.active(maturity) if maturity is not None else list(registry)
    tag = request.args.get("tag")
    if tag:
        # Match on the id. A Target is a pydantic model, and pydantic models are not
        # hashable, so a set of targets would raise rather than filter.
        wanted = {target.id for target in registry.by_tag(tag)}
        found = [target for target in found if target.id in wanted]
    latest = {verdict.target_id: verdict for verdict in ctx.reader.target_verdicts()}
    state = ctx.reader.project()
    return render_template(
        "targets/index.html",
        targets=sorted(found, key=lambda target: target.id),
        verdicts=latest,
        tickets={ticket.target_id: ticket for ticket in ctx.groom.tickets()},
        scores={ask.target_id: ask for ask in ctx.writer.scores.pending()},
        every_target=EVERY_TARGET,
        active_count=len(registry.active(state.maturity)),
        tags=registry.tags(),
        maturity=maturity,
        tag=tag,
        state=state,
        pass_level=ctx.reader.pass_level,
        score_form=ScoreAllForm(),
        goal_form=MaturityGoalForm(maturity=state.maturity),
    )


@bp.route("/<target_id>")
@requires(Role.WATCHER)
def detail(target_id: str) -> str:
    """Render one target with its rubric, its evidence rules, and its latest verdict.

    A failing target also gets the drafted Jira issue and the button that requests it. The
    draft is composed rather than read, because
    :func:`~sodbreak.jira.groom.draft_for` is pure. So the preview on this page and the
    filed issue are the same bytes.

    Every target gets the score button, failing or not. A person asks for a score to find out
    where a target stands, and a target that passed last cycle is exactly the one somebody
    doubts.

    :param target_id: The target id.
    :returns: The page.
    """
    ctx = scope()
    if target_id not in ctx.registry:
        abort(404)
    verdict = next(
        (found for found in ctx.reader.target_verdicts() if found.target_id == target_id),
        None,
    )
    fails = verdict is not None and verdict.level < ctx.reader.pass_level
    return render_template(
        "targets/detail.html",
        target=ctx.registry.get(target_id),
        verdict=verdict,
        state=ctx.reader.project(),
        fails=fails,
        ticket=ctx.groom.get(target_id),
        draft=ctx.groom.draft(target_id, verdict) if fails and verdict is not None else None,
        refile_after_days=ctx.settings.jira.refile_after_days,
        auto_file=ctx.settings.jira.auto_file_framework,
        now=dt.datetime.now(tz=dt.UTC),
        form=RequestTicketForm(),
        score=ctx.writer.scores.get(target_id),
        score_form=ScoreTargetForm(),
    )


@bp.route("/<target_id>/ticket", methods=["POST"])
@requires(Role.ACTOR)
def ticket(target_id: str) -> Response:
    """Ask the worker to file the Jira issue this target deserves.

    **This write makes another process reach a real Jira board.** It is a wider step than
    starting a cycle, so the flash says plainly that the worker files the issue next.

    The page shows the button on a failing target alone. The write still checks, because a
    stale page shows the button after a cycle has already raised the target.

    :param target_id: The target id.
    :returns: A redirect back to the target.
    """
    form = RequestTicketForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and try again.", "error")
        return redirect(url_for("targets.detail", target_id=target_id))
    try:
        scope().writer.request_ticket(target_id, by=actor())
    except TicketError as exc:
        flash(str(exc), "error")
    else:
        flash(
            f"sodbreak will file the issue for {target_id}. The worker files it on its "
            "next idle poll, and this page then shows the issue key.",
            "ok",
        )
    return redirect(url_for("targets.detail", target_id=target_id))


@bp.route("/score", methods=["POST"])
@requires(Role.ACTOR)
def score_all() -> Response:
    """Ask the worker to score every active target.

    **This write spends money.** It runs one council per active target, and each council
    calls a model once per member per round. The page states how many targets that is, so a
    person presses it knowing the size.

    :returns: A redirect back to the list.
    """
    form = ScoreAllForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and try again.", "error")
        return redirect(url_for("targets.index"))
    try:
        scope().writer.request_score(by=actor())
    except ScoreError as exc:
        flash(str(exc), "error")
    else:
        flash(
            "sodbreak will score every active target. The worker runs the councils on its "
            "next idle poll, and the verdicts on this page then move.",
            "ok",
        )
    return redirect(url_for("targets.index"))


@bp.route("/<target_id>/score", methods=["POST"])
@requires(Role.ACTOR)
def score(target_id: str) -> Response:
    """Ask the worker to score one target.

    A second press replaces the first rather than queueing a second council run. So a person
    who reloads and presses again spends nothing extra.

    :param target_id: The target id.
    :returns: A redirect back to the target.
    """
    if target_id not in scope().registry:
        abort(404)
    form = ScoreTargetForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and try again.", "error")
        return redirect(url_for("targets.detail", target_id=target_id))
    try:
        scope().writer.request_score(target_id, by=actor())
    except ScoreError as exc:
        flash(str(exc), "error")
    else:
        flash(
            f"sodbreak will score {target_id}. The worker runs the council on its next idle "
            "poll, and the verdict on this page then moves.",
            "ok",
        )
    return redirect(url_for("targets.detail", target_id=target_id))


@bp.route("/maturity", methods=["POST"])
@requires(Role.OWNER)
def maturity() -> Response:
    """Set the maturity the project aims at.

    This decides which targets are active, so it decides what every later cycle scores. The
    flash says what a rise does to the dashboard, because a newly activated target reads as
    level 1 until a council scores it and that looks like a regression. It is the widest write
    in the web process, so it belongs to an owner.

    :returns: A redirect back to the list.
    """
    form = MaturityGoalForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and try again.", "error")
        return redirect(url_for("targets.index"))
    try:
        state = scope().writer.set_maturity(int(form.maturity.data), by=actor())
    except MaturityError as exc:
        flash(str(exc), "error")
    else:
        flash(
            f"the project now aims at maturity {state.maturity}. A target activated by the "
            "change reads level 1 until a council scores it, so ask for a score next. The "
            "promotion rule still proposes its own moves from here.",
            "ok",
        )
    return redirect(url_for("targets.index"))
