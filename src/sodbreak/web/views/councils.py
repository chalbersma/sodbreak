"""The council pages.

The transcript is JSON Lines in the blob store, so it stays appendable while a council
runs. The page therefore polls one fragment with htmx rather than reloading, and a half
written last line is skipped rather than raising.

The ballot table shows the round one ballots beside the final ones. That gap is the honest
disagreement signal. Discussion makes models agree, and agreement is not accuracy, so a
reader needs both numbers rather than the final one alone.

:var POLL_SECONDS: How often the transcript fragment refreshes.
"""

from __future__ import annotations

from flask import Blueprint, abort, render_template

from sodbreak.models.auth import Role
from sodbreak.web.scope import scope
from sodbreak.web.security import requires

__all__ = ["POLL_SECONDS", "bp"]

#: How often the transcript fragment refreshes, in seconds.
POLL_SECONDS = 5

bp = Blueprint("councils", __name__, url_prefix="/councils")


@bp.route("/<council_id>")
@requires(Role.WATCHER)
def detail(council_id: str) -> str:
    """Render one council run with its ballots and its transcript.

    :param council_id: The council id.
    :returns: The page.
    """
    ctx = scope()
    run = ctx.reader.council(council_id)
    if run is None:
        abort(404)
    ballots = ctx.reader.ballots(council_id)
    return render_template(
        "councils/detail.html",
        run=run,
        ballots=ballots,
        rounds=sorted({ballot.round for ballot in ballots}),
        events=ctx.reader.council_transcript(run),
        poll_seconds=POLL_SECONDS,
    )


@bp.route("/<council_id>/transcript")
@requires(Role.WATCHER)
def transcript(council_id: str) -> str:
    """Render the transcript fragment alone.

    htmx polls this URL and swaps the result into the page. The fragment carries the poll
    attribute itself, so the swapped content keeps polling.

    :param council_id: The council id.
    :returns: The fragment.
    """
    ctx = scope()
    run = ctx.reader.council(council_id)
    if run is None:
        abort(404)
    return render_template(
        "councils/_transcript.html",
        run=run,
        events=ctx.reader.council_transcript(run),
        poll_seconds=POLL_SECONDS,
    )
