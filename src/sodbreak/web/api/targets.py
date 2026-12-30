"""The target endpoints.

A target is a markdown policy file, and the library is loaded at startup. So these reads
touch the registry rather than the record store. The one exception is the latest verdict,
which the loop writes into the project partition.

This module also holds one write. ``POST /targets/<target_id>/ticket`` asks sodbreak to file
the Jira issue a failing target deserves. The web process holds no Jira credential, so the
route writes a record and the worker files the issue on its next idle poll.

**This route makes the worker write to a real Jira board.** That is a wider step than
starting a cycle, because the consequence leaves this project and reaches a system other
people read. So the route needs the actor role on the project, where the reads beside it need
a watcher, and the record names who asked.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from flask.views import MethodView
from flask_smorest import Blueprint, abort

from sodbreak.models.auth import Role
from sodbreak.web.api.args import TargetListArgs
from sodbreak.web.api.schemas import (
    TargetSchema,
    TargetSummarySchema,
    TicketSchema,
    TicketViewSchema,
    VerdictSchema,
)
from sodbreak.web.scope import scope
from sodbreak.web.security import actor, requires
from sodbreak.web.writer import TicketError

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.models.target import Target
    from sodbreak.models.work import FrameworkTicket

__all__ = ["blp"]

blp = Blueprint(
    "targets",
    __name__,
    description="The policy library. A target says what good means at one maturity.",
)


@blp.route("/targets")
class TargetList(MethodView):
    """List the loaded targets."""

    decorators = (requires(Role.WATCHER),)

    @blp.arguments(TargetListArgs, location="query")
    @blp.response(200, TargetSummarySchema(many=True))
    def get(self, args: dict[str, Any]) -> list[Target]:
        """List the targets, in target id order.

        The response holds no markdown body, because a list page shows one line per target
        and a body runs to pages. Read one target to get its body.

        :param args: The query arguments.
        :returns: The matching targets.
        """
        registry = scope().registry
        maturity = args.get("maturity")
        found = registry.active(maturity) if maturity is not None else list(registry)
        tag = args.get("tag")
        if tag:
            # Match on the id. A Target is a pydantic model, and pydantic models are not
            # hashable, so a set of targets would raise rather than filter.
            wanted = {target.id for target in registry.by_tag(tag)}
            found = [target for target in found if target.id in wanted]
        return sorted(found, key=lambda target: target.id)


@blp.route("/targets/<target_id>")
class TargetDetail(MethodView):
    """One target, with its rubric and its body."""

    decorators = (requires(Role.WATCHER),)

    @blp.response(200, TargetSchema)
    def get(self, target_id: str) -> Target:
        """Read one target in full.

        :param target_id: The target id.
        :returns: The target.
        """
        registry = scope().registry
        if target_id not in registry:
            abort(404, message=f"no target {target_id!r} is loaded")
        return registry.get(target_id)


@blp.route("/targets/<target_id>/verdict")
class TargetVerdict(MethodView):
    """The latest verdict on one target."""

    decorators = (requires(Role.WATCHER),)

    @blp.response(200, VerdictSchema)
    def get(self, target_id: str) -> Any:
        """Read the latest recorded verdict for one target.

        The target state record holds it, so this is one read rather than a walk over
        every cycle.

        :param target_id: The target id.
        :returns: The verdict.
        """
        for verdict in scope().reader.target_verdicts():
            if verdict.target_id == target_id:
                return verdict
        abort(404, message=f"no verdict is recorded for target {target_id!r}")


def _failing_verdict(target_id: str) -> Any:
    """Return the latest verdict on one target when it scores below the pass level.

    :param target_id: The target id.
    :returns: The verdict, or ``None`` when the target passes or nothing scored it.
    """
    ctx = scope()
    for verdict in ctx.reader.target_verdicts():
        if verdict.target_id == target_id:
            return verdict if verdict.level < ctx.reader.pass_level else None
    return None


@blp.route("/targets/<target_id>/ticket")
class TargetTicket(MethodView):
    """The Jira issue one failing target deserves."""

    decorators = (requires(Role.WATCHER, POST=Role.ACTOR),)

    @blp.response(200, TicketViewSchema)
    @blp.alt_response(404, description="No target carries that id.")
    def get(self, target_id: str) -> dict[str, Any]:
        """Read the drafted issue and what sodbreak recorded about it.

        The draft is composed rather than stored, because
        :func:`~sodbreak.jira.groom.draft_for` is pure. So this answer and the filed issue
        are the same bytes.

        A passing target answers 200 with a null draft. It needs no issue, and that is an
        answer rather than an error.

        :param target_id: The target id.
        :returns: The draft and the record.
        """
        ctx = scope()
        if target_id not in ctx.registry:
            abort(404, message=f"no target {target_id!r} is loaded")
        verdict = _failing_verdict(target_id)
        return {
            "target_id": target_id,
            "fails": verdict is not None,
            "draft": ctx.groom.draft(target_id, verdict) if verdict is not None else None,
            "ticket": ctx.groom.get(target_id),
        }

    @blp.response(200, TicketSchema)
    @blp.alt_response(404, description="No target carries that id.")
    @blp.alt_response(409, description="The target passes, or an issue is already open.")
    def post(self, target_id: str) -> FrameworkTicket:
        """Ask sodbreak to file the Jira issue this target deserves.

        **This write makes another process reach a real Jira board.** The route records the
        request and the worker files the issue on its next idle poll. See the module
        docstring.

        The route takes no body. There is one decision and it carries no options.

        A missing target answers 404. A passing target answers 409, because the request
        names a real target and asks for a change the target does not need. A target that
        already carries an open issue answers 409 too, because a second issue is a duplicate
        rather than a decision.

        The refile window never answers 409. A person is informed of it and never blocked by
        it, so a closed issue inside the window still records the request.

        :param target_id: The target id.
        :returns: The requested ticket.
        """
        ctx = scope()
        if target_id not in ctx.registry:
            abort(404, message=f"no target {target_id!r} is loaded")
        try:
            return ctx.writer.request_ticket(target_id, by=actor())
        except TicketError as exc:
            abort(409, message=str(exc))
