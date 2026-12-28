"""The target pages.

A target is a markdown policy file, and the library loads at startup. So the list page
reads the registry rather than the store. The detail page adds the latest verdict, which
the loop writes into the project partition.

The detail page renders the markdown body as plain text inside a block rather than as HTML.
A target file is trusted content today, but a later phase may load a target from a
repository under development, and that content is not trusted.

The detail page also carries the one write in this blueprint. A failing target gets a
drafted Jira issue, and the button records a request for it. **That record makes the worker
write to a real Jira board.** The web process holds no Jira credential, so it cannot file
the issue itself. See :meth:`~sodbreak.web.writer.StoreWriter.request_ticket`.
"""

from __future__ import annotations

import datetime as dt

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from werkzeug.wrappers import Response

from sodbreak.web.context import context
from sodbreak.web.forms import RequestTicketForm
from sodbreak.web.writer import TicketError

__all__ = ["bp"]

bp = Blueprint("targets", __name__, url_prefix="/targets")


@bp.route("/")
def index() -> str:
    """List the targets.

    A ``tag`` or ``maturity`` query value filters the list. The filter links on the page
    carry them, so a person needs no form.

    :returns: The page.
    """
    ctx = context()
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
    return render_template(
        "targets/index.html",
        targets=sorted(found, key=lambda target: target.id),
        verdicts=latest,
        tickets={ticket.target_id: ticket for ticket in ctx.groom.tickets()},
        tags=registry.tags(),
        maturity=maturity,
        tag=tag,
        state=ctx.reader.project(),
        pass_level=ctx.reader.pass_level,
    )


@bp.route("/<target_id>")
def detail(target_id: str) -> str:
    """Render one target with its rubric, its evidence rules, and its latest verdict.

    A failing target also gets the drafted Jira issue and the button that requests it. The
    draft is composed rather than read, because
    :func:`~sodbreak.jira.groom.draft_for` is pure. So the preview on this page and the
    filed issue are the same bytes.

    :param target_id: The target id.
    :returns: The page.
    """
    ctx = context()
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
    )


@bp.route("/<target_id>/ticket", methods=["POST"])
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
        context().writer.request_ticket(target_id)
    except TicketError as exc:
        flash(str(exc), "error")
    else:
        flash(
            f"sodbreak will file the issue for {target_id}. The worker files it on its "
            "next idle poll, and this page then shows the issue key.",
            "ok",
        )
    return redirect(url_for("targets.detail", target_id=target_id))
