"""The work queue pages.

Jira supplies the work and the record store holds the claim. The list page shows the lease,
because a stuck item is almost always a lease that has not lapsed yet.

Every text field on a work item is untrusted input. Anyone who can comment on an issue can
write into it. Jinja escapes by default, and these templates add no ``|safe`` filter, so
the summary and the description render as text rather than as markup.
"""

from __future__ import annotations

import datetime as dt

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from werkzeug.wrappers import Response

from sodbreak.models.work import WorkItemStatus
from sodbreak.web.context import context
from sodbreak.web.forms import ReleaseWaitForm, RequeueForm, StartNowForm
from sodbreak.web.writer import RequeueError, StartNowError, WaitError

__all__ = ["bp"]

bp = Blueprint("work", __name__, url_prefix="/work")


@bp.route("/")
def index() -> str:
    """List the work items, newest first.

    Two filters, and they combine. The status comes from the record index. The sprint flag
    comes from Jira, which :meth:`~sodbreak.jira.queue.WorkQueue.refresh` writes onto each
    item once per poll, so this page reads a stored answer rather than asking Jira.

    Both are links rather than a form, so neither needs a CSRF token. A read takes no token,
    and a filter a person can bookmark is worth more than one they have to post.

    :returns: The page.
    """
    ctx = context()
    wanted = request.args.get("status")
    status = WorkItemStatus(wanted) if wanted in set(WorkItemStatus) else None
    sprint = request.args.get("sprint") == "1"
    return render_template(
        "work/index.html",
        items=ctx.reader.work_items(status=status, sprint=sprint),
        statuses=tuple(WorkItemStatus),
        status=status,
        sprint=sprint,
        now=dt.datetime.now(tz=dt.UTC),
        start_delay=ctx.settings.jira.start_delay_seconds,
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
        report=ctx.reader.report(item),
        now=dt.datetime.now(tz=dt.UTC),
        form=RequeueForm(),
        start_form=StartNowForm(),
        release_form=ReleaseWaitForm(),
        start_delay=ctx.settings.jira.start_delay_seconds,
    )


@bp.route("/<issue_key>/requeue", methods=["POST"])
def requeue(issue_key: str) -> Response:
    """Return one failed work item to the queue.

    The page shows this button on a failed item alone. The write still checks the status,
    because a stale page shows the button after a worker has already claimed the item.

    The form may also raise the cycle token ceiling for the next attempt, and it may ask
    for one of the two branch resets. See :class:`~sodbreak.web.forms.RequeueForm` for why
    all three fields exist.

    A failed form is two different faults, so the flash names the one that happened. A
    missing token is a stale page. Both reset boxes together is a decision the person has
    not made, and that error reads off the discard field.

    The flash names each option that is set. A person who checked either reset box is
    discarding work, so the message says so rather than leaving it to be found later.

    :param issue_key: The Jira issue key.
    :returns: A redirect back to the item.
    """
    form = RequeueForm()
    if not form.validate_on_submit():
        clash = form.discard_commits.errors
        flash(
            clash[0] if clash else "that form is stale. Reload the page and try again.",
            "error",
        )
        return redirect(url_for("work.detail", issue_key=issue_key))
    multiplier = form.token_multiplier.data
    refresh = bool(form.refresh_from_origin.data)
    discard = bool(form.discard_commits.data)
    try:
        context().writer.requeue(
            issue_key,
            token_multiplier=multiplier,
            refresh_from_origin=refresh,
            discard_commits=discard,
        )
    except RequeueError as exc:
        flash(str(exc), "error")
    else:
        extra = "" if not multiplier or multiplier == 1.0 else f" It gets {multiplier:g}x tokens."
        if refresh:
            extra += " It starts from the commit origin holds."
        if discard:
            extra += " It discards every commit on the branch and starts from the default branch."
        flash(
            f"{issue_key} is back in the queue. The worker takes it on the next poll.{extra}",
            "ok",
        )
    return redirect(url_for("work.detail", issue_key=issue_key))


@bp.route("/<issue_key>/start", methods=["POST"])
def start(issue_key: str) -> Response:
    """Start one held work item before its delay elapses.

    A new issue waits ``jira.start_delay_seconds`` after Jira created it, because a person
    often keeps editing an issue after writing it. This button says the writing is finished.

    The page shows the button on a held item alone. The write still checks the status, for
    the same reason the requeue route does. A stale page shows the button after a worker has
    already claimed the item.

    :param issue_key: The Jira issue key.
    :returns: A redirect back to the item.
    """
    form = StartNowForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and try again.", "error")
        return redirect(url_for("work.detail", issue_key=issue_key))
    try:
        context().writer.start_now(issue_key)
    except StartNowError as exc:
        flash(str(exc), "error")
    else:
        flash(f"{issue_key} no longer waits. The worker takes it on the next poll.", "ok")
    return redirect(url_for("work.detail", issue_key=issue_key))


@bp.route("/<issue_key>/release", methods=["POST"])
def release(issue_key: str) -> Response:
    """Let one waiting work item run once, despite its ``sb:wait`` label.

    An ``sb:wait`` label holds an issue out of the queue with no clock on it. This button
    releases one run. The label stays on the issue, so the item waits again as soon as that
    run ends. Removing the label is a board decision, and sodbreak writes no Jira field.

    The page shows the button on a waiting item alone. The write still checks the label and
    the status, for the same reason the start route does. A stale page shows the button after
    a worker has already claimed the item.

    :param issue_key: The Jira issue key.
    :returns: A redirect back to the item.
    """
    form = ReleaseWaitForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and try again.", "error")
        return redirect(url_for("work.detail", issue_key=issue_key))
    try:
        context().writer.release_wait(issue_key)
    except WaitError as exc:
        flash(str(exc), "error")
    else:
        flash(
            f"{issue_key} runs once on the next poll. It waits again after that run, "
            f"because the label stays on the issue.",
            "ok",
        )
    return redirect(url_for("work.detail", issue_key=issue_key))
