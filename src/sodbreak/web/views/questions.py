"""The question queue, and the one page that answers a question.

Two things raise a question. A stage may need an answer it cannot derive from the issue
text. The Act stage may hit an approval gate. Both land in one queue, so a person reads one
list rather than two.

An answer is the write that releases a blocked cycle, so it arrives as a form post with a
CSRF token rather than through the API. :meth:`FeedbackChannel.answer` refuses a question
that is not open and refuses free text when the question offers options. So a stale page
and a hand built post both fail closed.
"""

from __future__ import annotations

import datetime as dt

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from werkzeug.wrappers import Response

from sodbreak.models.auth import Role
from sodbreak.models.work import QuestionStatus
from sodbreak.web.forms import AnswerForm
from sodbreak.web.scope import scope
from sodbreak.web.security import actor, requires

__all__ = ["bp"]

bp = Blueprint("questions", __name__, url_prefix="/questions")


@bp.route("/")
@requires(Role.WATCHER)
def index() -> str:
    """List the questions, newest first.

    The page opens on the open questions, because those are the ones that hold a cycle.

    :returns: The page.
    """
    ctx = scope()
    wanted = request.args.get("status", QuestionStatus.OPEN.value)
    status = QuestionStatus(wanted) if wanted in set(QuestionStatus) else None
    return render_template(
        "questions/index.html",
        questions=ctx.reader.questions(status=status),
        statuses=tuple(QuestionStatus),
        status=status,
        now=dt.datetime.now(tz=dt.UTC),
    )


@bp.route("/<issue_key>/<question_id>")
@requires(Role.WATCHER)
def detail(issue_key: str, question_id: str) -> str:
    """Render one question with the form that answers it.

    :param issue_key: The Jira issue key.
    :param question_id: The question id.
    :returns: The page.
    """
    question = scope().reader.question(issue_key, question_id)
    if question is None:
        abort(404)
    return render_template(
        "questions/detail.html",
        question=question,
        form=AnswerForm(),
        now=dt.datetime.now(tz=dt.UTC),
    )


@bp.route("/<issue_key>/<question_id>/answer", methods=["POST"])
@requires(Role.ACTOR)
def answer(issue_key: str, question_id: str) -> Response:
    """Record an answer to one question.

    :param issue_key: The Jira issue key.
    :param question_id: The question id.
    :returns: A redirect back to the question.
    """
    form = AnswerForm()
    target = url_for("questions.detail", issue_key=issue_key, question_id=question_id)
    if not form.validate_on_submit():
        flash("that answer did not arrive. Type an answer and submit it again.", "error")
        return redirect(target)
    answered = scope().feedback.answer(issue_key, question_id, form.answer.data or "", by=actor())
    if answered is None:
        flash(
            "that answer was refused. The question is already closed, or the answer is "
            "not one of the offered options.",
            "error",
        )
    else:
        flash("the answer is recorded. The loop reads it on the next poll.", "ok")
    return redirect(target)
