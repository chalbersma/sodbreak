"""The question endpoints.

Two things raise a question. A stage may need an answer it cannot derive from the issue
text. The Act stage may hit an approval gate. Both land in one queue, so a person reads one
list rather than two.

These endpoints read and never write. An answer is a write, and it arrives through the HTML
form in :mod:`sodbreak.web.views.questions` or through a Jira comment. Two reasons hold
that line. flask-wtf protects every form post with a CSRF token, and an API client cannot
carry one. And an answer releases a blocked cycle, so it deserves the confirm step a form
gives it. ``possible_todo.md`` records the token authenticated write path as later work.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from flask.views import MethodView
from flask_smorest import Blueprint, abort

from sodbreak.web.api.args import QuestionListArgs
from sodbreak.web.api.schemas import QuestionSchema
from sodbreak.web.context import context

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.models.work import Question

__all__ = ["blp"]

blp = Blueprint(
    "questions",
    __name__,
    description="What the loop needs a person to answer. One queue, whatever raised it.",
)


@blp.route("/questions")
class QuestionList(MethodView):
    """List the questions."""

    @blp.arguments(QuestionListArgs, location="query")
    @blp.response(200, QuestionSchema(many=True))
    def get(self, args: dict[str, Any]) -> list[Question]:
        """List questions.

        An issue key reads one work partition. No issue key reads the status index, which
        returns the newest questions across every issue.

        :param args: The query arguments.
        :returns: The questions.
        """
        return context().reader.questions(
            issue_key=args.get("issue_key"),
            status=args.get("status"),
            limit=args["limit"],
        )


@blp.route("/questions/<issue_key>/<question_id>")
class QuestionDetail(MethodView):
    """One question."""

    @blp.response(200, QuestionSchema)
    def get(self, issue_key: str, question_id: str) -> Question:
        """Read one question.

        :param issue_key: The Jira issue key.
        :param question_id: The question id.
        :returns: The question.
        """
        found = context().reader.question(issue_key, question_id)
        if found is None:
            abort(404, message=f"no question {question_id!r} is recorded on {issue_key!r}")
        return found
