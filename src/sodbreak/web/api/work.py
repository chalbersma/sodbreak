"""The work queue endpoints.

Jira supplies the work and the record store holds the claim. A work item carries a lease,
so two workers never run the same issue, and a crashed worker releases its issue when the
lease lapses.

A reader of these endpoints should know one thing about the status index. The index is
shared across record kinds, and a cycle and a work item can both read ``blocked``. The
read layer filters on the record kind, so a blocked cycle never appears in this listing.

This module holds two of the three writes in the API. ``POST /work/<issue_key>/requeue``
returns a failed issue to the queue. ``POST /work/<issue_key>/start`` drops the start delay on
a held issue. :mod:`sodbreak.web.api.targets` holds the third. Each write needs the actor role
on the project, and the record names who asked. The reads beside them need a watcher.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from flask.views import MethodView
from flask_smorest import Blueprint, abort

from sodbreak.models.auth import Role
from sodbreak.web.api.args import RejectArgs, RequeueArgs, WorkListArgs
from sodbreak.web.api.schemas import QuestionSchema, RejectionSchema, WorkItemSchema
from sodbreak.web.scope import scope
from sodbreak.web.security import actor, requires
from sodbreak.web.writer import RejectError, RequeueError, StartNowError

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.models.project import Rejection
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

    decorators = (requires(Role.WATCHER),)

    @blp.arguments(WorkListArgs, location="query")
    @blp.response(200, WorkItemSchema(many=True))
    def get(self, args: dict[str, Any]) -> list[WorkItem]:
        """List work items, newest first.

        :param args: The query arguments.
        :returns: The items, newest first.
        """
        return scope().reader.work_items(status=args.get("status"), limit=args["limit"])


@blp.route("/work/<issue_key>")
class WorkDetail(MethodView):
    """One work item."""

    decorators = (requires(Role.WATCHER),)

    @blp.response(200, WorkItemSchema)
    def get(self, issue_key: str) -> WorkItem:
        """Read one work item.

        :param issue_key: The Jira issue key, such as ``SOD-412``.
        :returns: The item.
        """
        found = scope().reader.work_item(issue_key)
        if found is None:
            abort(404, message=f"no work item {issue_key!r} is recorded")
        return found


@blp.route("/work/<issue_key>/rejections")
class WorkRejections(MethodView):
    """Reject what the latest cycle delivered, or list the rejections an item carries."""

    decorators = (requires(Role.ACTOR),)

    @blp.response(200, RejectionSchema(many=True))
    @blp.alt_response(404, description="No work item carries that key.")
    def get(self, issue_key: str) -> list[Rejection]:
        """List every rejection a person wrote on one item, oldest first.

        :param issue_key: The Jira issue key, such as ``SOD-412``.
        :returns: The rejections.
        """
        ctx = scope()
        if ctx.reader.work_item(issue_key) is None:
            abort(404, message=f"no work item {issue_key!r} is recorded")
        return ctx.reader.rejections(issue_key)

    @blp.arguments(RejectArgs, location="json")
    @blp.response(200, RejectionSchema)
    @blp.alt_response(404, description="No work item carries that key.")
    @blp.alt_response(
        409,
        description=(
            "The item is not done, the cycle is not its latest, the cycle is already "
            "rejected, or another writer won."
        ),
    )
    def post(self, args: dict[str, Any], issue_key: str) -> Rejection:
        """Reject what the latest cycle delivered, and send the issue back to the queue.

        The item returns to the queue with the branch marked for discard, so the next cycle
        starts from the default branch and force pushes with a lease. The note reaches the
        planning council and the Act agent of that cycle. sodbreak closes no pull request.
        The forced push replaces its content.

        A missing item answers 404. An item that is not done, a cycle that is not the item's
        latest, and a cycle already rejected each answer 409, because the request names a
        real item and asks for a change it cannot take.

        :param args: The request body.
        :param issue_key: The Jira issue key, such as ``SOD-412``.
        :returns: The recorded rejection.
        """
        ctx = scope()
        if ctx.reader.work_item(issue_key) is None:
            abort(404, message=f"no work item {issue_key!r} is recorded")
        try:
            return ctx.writer.reject(issue_key, args["cycle_id"], args["note"], by=actor())
        except RejectError as exc:
            abort(409, message=str(exc))


@blp.route("/work/<issue_key>/requeue")
class WorkRequeue(MethodView):
    """Return one failed work item to the queue."""

    decorators = (requires(Role.ACTOR),)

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

        The body may also carry ``refresh_from_origin``. A person who fixed the branch by
        hand and pushed needs the next cycle to start from that commit, and nothing moves
        the work branch onto it today. This flag resets the branch and the worktree onto
        the pushed commit, which discards whatever the failed run left uncommitted. It
        applies to the next cycle alone, the same way the multiplier does.

        The body may instead carry ``discard_commits``. A cycle can leave a branch worse
        than it found it, and every later cycle then builds on what it left. This flag
        throws the branch away and starts the next cycle from the default branch, and that
        cycle pushes with a lease. **It discards every commit the branch holds.** It
        applies to the next cycle alone as well.

        The two flags are refused together, because they ask for opposite moves.
        :class:`~sodbreak.web.api.args.RequeueArgs` answers 422 and names both.

        A missing item answers 404. An item that is not failed answers 409, because the
        request names a real item and asks for a change the item cannot take. A lost race
        answers 409 too, for the same reason.

        :param args: The request body. An absent body is an empty mapping.
        :param issue_key: The Jira issue key, such as ``SOD-412``.
        :returns: The queued item.
        """
        ctx = scope()
        if ctx.reader.work_item(issue_key) is None:
            abort(404, message=f"no work item {issue_key!r} is recorded")
        try:
            return ctx.writer.requeue(
                issue_key,
                by=actor(),
                token_multiplier=args.get("token_multiplier"),
                refresh_from_origin=bool(args.get("refresh_from_origin", False)),
                discard_commits=bool(args.get("discard_commits", False)),
            )
        except RequeueError as exc:
            abort(409, message=str(exc))


@blp.route("/work/<issue_key>/start")
class WorkStart(MethodView):
    """Start one held work item before its delay elapses."""

    decorators = (requires(Role.ACTOR),)

    @blp.response(200, WorkItemSchema)
    @blp.alt_response(404, description="No work item carries that key.")
    @blp.alt_response(409, description="The item is not queued, or another writer won.")
    def post(self, issue_key: str) -> WorkItem:
        """Drop the start delay on one issue.

        A new issue waits ``jira.start_delay_seconds`` after Jira created it, because a
        person often keeps editing an issue after writing it. This says the writing is
        finished. The worker claims the issue on its next poll.

        The route takes no body. There is one decision and it carries no options.

        A missing item answers 404. An item that is not queued answers 409, because the
        request names a real item and asks for a change the item cannot take. A lost race
        answers 409 too, for the same reason.

        An item that nothing holds answers 200. The flag reads true afterwards and changes
        nothing, which makes a repeated call safe.

        :param issue_key: The Jira issue key, such as ``SOD-412``.
        :returns: The item, with the delay waived.
        """
        ctx = scope()
        if ctx.reader.work_item(issue_key) is None:
            abort(404, message=f"no work item {issue_key!r} is recorded")
        try:
            return ctx.writer.start_now(issue_key, by=actor())
        except StartNowError as exc:
            abort(409, message=str(exc))


@blp.route("/work/<issue_key>/questions")
class WorkQuestions(MethodView):
    """Every question raised on one issue."""

    decorators = (requires(Role.WATCHER),)

    @blp.response(200, QuestionSchema(many=True))
    def get(self, issue_key: str) -> list[Question]:
        """Read the questions of one issue.

        :param issue_key: The Jira issue key.
        :returns: The questions, in id order.
        """
        return scope().reader.questions(issue_key=issue_key)
