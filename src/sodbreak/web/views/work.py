"""The work queue pages.

Jira supplies the work and the record store holds the claim. The list page shows the lease,
because a stuck item is almost always a lease that has not lapsed yet.

Every text field on a work item is untrusted input. Anyone who can comment on an issue can
write into it. Jinja escapes by default, and these templates add no ``|safe`` filter, so
the summary and the description render as text rather than as markup.
"""

from __future__ import annotations

import datetime as dt

from flask import Blueprint, abort, render_template, request

from sodbreak.models.work import WorkItemStatus
from sodbreak.web.context import context

__all__ = ["bp"]

bp = Blueprint("work", __name__, url_prefix="/work")


@bp.route("/")
def index() -> str:
    """List the work items, newest first.

    :returns: The page.
    """
    ctx = context()
    wanted = request.args.get("status")
    status = WorkItemStatus(wanted) if wanted in set(WorkItemStatus) else None
    return render_template(
        "work/index.html",
        items=ctx.reader.work_items(status=status),
        statuses=tuple(WorkItemStatus),
        status=status,
        now=dt.datetime.now(tz=dt.UTC),
    )


@bp.route("/<issue_key>")
def detail(issue_key: str) -> str:
    """Render one work item with its questions and its cycles.

    :param issue_key: The Jira issue key, such as ``SOD-412``.
    :returns: The page.
    """
    ctx = context()
    item = ctx.reader.work_item(issue_key)
    if item is None:
        abort(404)
    return render_template(
        "work/detail.html",
        item=item,
        questions=ctx.reader.questions(issue_key=issue_key),
        now=dt.datetime.now(tz=dt.UTC),
    )
