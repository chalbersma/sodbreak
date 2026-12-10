"""The work queue endpoints.

Jira supplies the work and the record store holds the claim. A work item carries a lease,
so two workers never run the same issue, and a crashed worker releases its issue when the
lease lapses.

A reader of these endpoints should know one thing about the status index. The index is
shared across record kinds, and a cycle and a work item can both read ``blocked``. The
read layer filters on the record kind, so a blocked cycle never appears in this listing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from flask.views import MethodView
from flask_smorest import Blueprint, abort

from sodbreak.web.api.args import WorkListArgs
from sodbreak.web.api.schemas import QuestionSchema, WorkItemSchema
from sodbreak.web.context import context

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.models.work import Question, WorkItem

__all__ = ["blp"]

blp = Blueprint(
    "work",
    __name__,
    description="The Jira issues the loop works on, and the lease each one carries.",
)


@blp.route("/work")
class WorkList(MethodView):
    """List the work items."""

    @blp.arguments(WorkListArgs, location="query")
    @blp.response(200, WorkItemSchema(many=True))
    def get(self, args: dict[str, Any]) -> list[WorkItem]:
        """List work items, newest first.

        :param args: The query arguments.
        :returns: The items, newest first.
        """
        return context().reader.work_items(status=args.get("status"), limit=args["limit"])


@blp.route("/work/<issue_key>")
class WorkDetail(MethodView):
    """One work item."""

    @blp.response(200, WorkItemSchema)
    def get(self, issue_key: str) -> WorkItem:
        """Read one work item.

        :param issue_key: The Jira issue key, such as ``SOD-412``.
        :returns: The item.
        """
        found = context().reader.work_item(issue_key)
        if found is None:
            abort(404, message=f"no work item {issue_key!r} is recorded")
        return found


@blp.route("/work/<issue_key>/questions")
class WorkQuestions(MethodView):
    """Every question raised on one issue."""

    @blp.response(200, QuestionSchema(many=True))
    def get(self, issue_key: str) -> list[Question]:
        """Read the questions of one issue.

        :param issue_key: The Jira issue key.
        :returns: The questions, in id order.
        """
        return context().reader.questions(issue_key=issue_key)
