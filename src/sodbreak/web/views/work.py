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

from sodbreak.jira.summary import week_of
from sodbreak.loop.continuations import ContinuationError
from sodbreak.models.auth import Role
from sodbreak.models.cycle import AskKind
from sodbreak.models.work import WorkItemStatus
from sodbreak.web.forms import (
    RejectForm,
    ReleaseWaitForm,
    RequeueForm,
    StartNowForm,
    SummaryForm,
)
from sodbreak.web.scope import scope
from sodbreak.web.security import actor, requires
from sodbreak.web.writer import RejectError, RequeueError, StartNowError, WaitError

__all__ = ["bp"]

bp = Blueprint("work", __name__, url_prefix="/work")


@bp.route("/")
@requires(Role.WATCHER)
def index() -> str:
    """List the work items, newest first.

    Two filters, and they combine. The status comes from the record index. The sprint flag
    comes from Jira, which :meth:`~sodbreak.jira.queue.WorkQueue.refresh` writes onto each
    item once per poll, so this page reads a stored answer rather than asking Jira.

    Both are links rather than a form, so neither needs a CSRF token. A read takes no token,
    and a filter a person can bookmark is worth more than one they have to post.

    :returns: The page.
    """
    ctx = scope()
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
@requires(Role.WATCHER)
def detail(issue_key: str) -> str:
    """Render one work item with its questions and its cycles.

    :param issue_key: The Jira issue key, such as ``SOD-412``.
    :returns: The page.
    """
    ctx = scope()
    item = ctx.reader.work_item(issue_key)
    if item is None:
        abort(404)
    summaries = ctx.reader.summaries(issue_key)
    return render_template(
        "work/detail.html",
        item=item,
        questions=ctx.reader.questions(issue_key=issue_key),
        report=ctx.reader.report(item),
        rejections=ctx.reader.rejections(issue_key),
        summaries=summaries,
        now=dt.datetime.now(tz=dt.UTC),
        form=RequeueForm(),
        start_form=StartNowForm(),
        release_form=ReleaseWaitForm(),
        reject_form=RejectForm(),
        summary_form=_summary_form(summaries),
        start_delay=ctx.settings.jira.start_delay_seconds,
    )


def _summary_form(summaries: list[object]) -> SummaryForm:
    """Build the weekly summary form, with the current week first and every stored week after.

    :param summaries: The stored weeks, newest first.
    :returns: The form.
    """
    current = week_of(dt.datetime.now(tz=dt.UTC), scope().settings.jira.summary_timezone)
    weeks = [current, *(week.week for week in summaries if week.week != current)]  # type: ignore[attr-defined]
    form = SummaryForm()
    form.week.choices = [(week, week) for week in weeks]
    return form


@bp.route("/<issue_key>/summary", methods=["POST"])
@requires(Role.ACTOR)
def summary(issue_key: str) -> Response:
    """Ask the worker to post the weekly Jira comment for one week again.

    The web process reaches no Jira, so this queues a ``summary`` ask on the item's latest
    cycle and the worker posts the comment on its next poll, rebuilt from the stored week.
    The ask shows on that cycle's page like any other, with what it posted or why it could
    not.

    :param issue_key: The Jira issue key.
    :returns: A redirect back to the item.
    """
    ctx = scope()
    item = ctx.reader.work_item(issue_key)
    if item is None:
        abort(404)
    form = SummaryForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and try again.", "error")
        return redirect(url_for("work.detail", issue_key=issue_key))
    if not item.cycle_ids:
        flash(f"{issue_key} has run no cycle, so there is no week to post.", "error")
        return redirect(url_for("work.detail", issue_key=issue_key))
    week = (form.week.data or "").strip()
    try:
        ctx.writer.say(item.cycle_ids[-1], week, by=actor(), kind=AskKind.SUMMARY)
    except ContinuationError as exc:
        flash(str(exc), "error")
    else:
        flash(
            f"the worker posts the {week} summary for {issue_key} on its next poll. The ask "
            f"shows on cycle {item.cycle_ids[-1]}.",
            "ok",
        )
    return redirect(url_for("work.detail", issue_key=issue_key))


@bp.route("/<issue_key>/reject", methods=["POST"])
@requires(Role.ACTOR)
def reject(issue_key: str) -> Response:
    """Reject what the latest cycle delivered, and send the issue back to the queue.

    The work page and the cycle page both post here, so the cycle id arrives in the form
    rather than in the path. The writer refuses a cycle that is not the item's latest, so a
    stale page cannot reject a branch that no longer exists.

    The redirect goes back to where the person was. A post from the cycle page returns to
    the cycle, because the rejection shows there as well, and a post from the work page
    returns to the item.

    :param issue_key: The Jira issue key.
    :returns: A redirect back to the page the form was on.
    """
    form = RejectForm()
    cycle_id = (form.cycle_id.data or "").strip()
    back = (
        url_for("cycles.detail", cycle_id=cycle_id)
        if cycle_id and request.form.get("back") == "cycle"
        else url_for("work.detail", issue_key=issue_key)
    )
    if not form.validate_on_submit():
        if form.note.errors:
            flash("the note is empty or too long. Say what went wrong, in a few lines.", "error")
        else:
            flash("that form is stale. Reload the page and try again.", "error")
        return redirect(back)
    try:
        scope().writer.reject(issue_key, cycle_id, form.note.data or "", by=actor())
    except RejectError as exc:
        flash(str(exc), "error")
    else:
        flash(
            f"{issue_key} is back in the queue. The next cycle starts from the default "
            "branch and reads your note.",
            "ok",
        )
    return redirect(back)


@bp.route("/<issue_key>/requeue", methods=["POST"])
@requires(Role.ACTOR)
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
        scope().writer.requeue(
            issue_key,
            by=actor(),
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
@requires(Role.ACTOR)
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
        scope().writer.start_now(issue_key, by=actor())
    except StartNowError as exc:
        flash(str(exc), "error")
    else:
        flash(f"{issue_key} no longer waits. The worker takes it on the next poll.", "ok")
    return redirect(url_for("work.detail", issue_key=issue_key))


@bp.route("/<issue_key>/release", methods=["POST"])
@requires(Role.ACTOR)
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
        scope().writer.release_wait(issue_key, by=actor())
    except WaitError as exc:
        flash(str(exc), "error")
    else:
        flash(
            f"{issue_key} runs once on the next poll. It waits again after that run, "
            f"because the label stays on the issue.",
            "ok",
        )
    return redirect(url_for("work.detail", issue_key=issue_key))
