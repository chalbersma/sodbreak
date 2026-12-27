"""The work queue endpoints.

Jira supplies the work and the record store holds the claim. A work item carries a lease,
so two workers never run the same issue, and a crashed worker releases its issue when the
lease lapses.

A reader of these endpoints should know one thing about the status index. The index is
shared across record kinds, and a cycle and a work item can both read ``blocked``. The
read layer filters on the record kind, so a blocked cycle never appears in this listing.

This module holds the one write in the API. ``POST /work/<issue_key>/requeue`` returns a
failed issue to the queue. :func:`~sodbreak.web.api.register_api` exempts this blueprint
from CSRF, because an API client carries no token.

That exemption is the open security gap in this build, and it is deliberate. The route
needs no credential, so anyone who reaches the port can requeue an issue and make the
worker spend money on model calls. Three things bound it today. The compose file binds the
web port to the loopback address. The write moves one status and drops one lease, and it
starts no cycle itself. One person runs this project. ``possible_todo.md`` records the
authentication work in full. Read it before any deployment leaves the loopback.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from flask.views import MethodView
from flask_smorest import Blueprint, abort

from sodbreak.web.api.args import RequeueArgs, WorkListArgs
from sodbreak.web.api.schemas import QuestionSchema, WorkItemSchema
from sodbreak.web.context import context
from sodbreak.web.writer import RequeueError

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


@blp.route("/work/<issue_key>/requeue")
class WorkRequeue(MethodView):
    """Return one failed work item to the queue."""

    @blp.arguments(RequeueArgs, location="json", required=False)
    @blp.response(200, WorkItemSchema)
    @blp.alt_response(404, description="No work item carries that key.")
    @blp.alt_response(409, description="The item is not failed, or another writer won.")
    def post(self, args: dict[str, Any], issue_key: str) -> WorkItem:
        """Put one failed item back in the queue.

        The worker claims the item on its next poll and runs a new cycle. The failed cycle
        stays recorded, so the item carries both runs in its history.

        The body may carry ``token_multiplier``. A run that reached the cycle token ceiling
        stops mid plan, so a retry under the same ceiling reaches the same place. The
        multiplier applies to the next cycle alone, and the queue clears it when that cycle
        releases the lease.

        A missing item answers 404. An item that is not failed answers 409, because the
        request names a real item and asks for a change the item cannot take. A lost race
        answers 409 too, for the same reason.

        :param args: The request body. An absent body is an empty mapping.
        :param issue_key: The Jira issue key, such as ``SOD-412``.
        :returns: The queued item.
        """
        ctx = context()
        if ctx.reader.work_item(issue_key) is None:
            abort(404, message=f"no work item {issue_key!r} is recorded")
        try:
            return ctx.writer.requeue(
                issue_key,
                by="api",
                token_multiplier=args.get("token_multiplier"),
            )
        except RequeueError as exc:
            abort(409, message=str(exc))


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
