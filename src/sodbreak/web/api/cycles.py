"""The cycle endpoints.

One cycle runs Improve, Plan, Act, and Observe. Two of those four score the project, and
they record separately. So every scoring read takes a ``stage`` argument rather than
guessing which one the caller meant.

The project endpoint sits here too, because a dashboard asks for the project and the
newest cycles in one page load.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from flask.views import MethodView
from flask_smorest import Blueprint, abort

from sodbreak.loop.continuations import ContinuationError
from sodbreak.models.auth import Role
from sodbreak.web.api.args import AskArgs, CycleListArgs, StageArgs
from sodbreak.web.api.schemas import (
    AskSchema,
    BandSchema,
    CycleSchema,
    CycleSummarySchema,
    PlanSchema,
    ProjectStateSchema,
    ScorecardSchema,
    VerdictSchema,
)
from sodbreak.web.scope import scope
from sodbreak.web.security import actor, requires

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.models.council import Verdict
    from sodbreak.models.cycle import Continuation, Cycle
    from sodbreak.models.score import ProjectState
    from sodbreak.web.reader import MaturityBand

__all__ = ["blp"]

blp = Blueprint(
    "cycles",
    __name__,
    description="One cycle runs Improve, Plan, Act, and Observe, in that order.",
)


def _cycle(cycle_id: str) -> Cycle:
    """Read one cycle, or stop with a 404.

    :param cycle_id: The cycle id.
    :returns: The cycle.
    """
    found = scope().reader.cycle(cycle_id)
    if found is None:
        abort(404, message=f"no cycle {cycle_id!r} is recorded")
    return found


@blp.route("/project")
class ProjectResource(MethodView):
    """Where the project stands."""

    decorators = (requires(Role.WATCHER),)

    @blp.response(200, ProjectStateSchema)
    def get(self) -> ProjectState:
        """Read the project state.

        A fresh install answers with maturity 1 and nothing scored, which is the truth
        rather than an error.

        ``queue_paused`` here is the switch a worker reads between polls. So this route is
        how anything outside the loop asks whether work is held. Setting it goes through the
        dashboard form rather than through this API, because it is a human decision and a
        form carries the CSRF token an API client cannot.

        :returns: The project state.
        """
        return scope().reader.project()


@blp.route("/project/bands")
class BandList(MethodView):
    """The project score, one maturity band at a time."""

    decorators = (requires(Role.WATCHER),)

    @blp.response(200, BandSchema(many=True))
    def get(self) -> list[MaturityBand]:
        """Summarize the project one maturity band at a time.

        A band rather than one average, because raising maturity activates new targets and
        a new target starts low. One average would collapse right after a success.

        :returns: One band per maturity value the library uses, lowest first.
        """
        ctx = scope()
        return ctx.reader.bands(ctx.registry)


@blp.route("/cycles")
class CycleList(MethodView):
    """List the recorded cycles."""

    decorators = (requires(Role.WATCHER),)

    @blp.arguments(CycleListArgs, location="query")
    @blp.response(200, CycleSummarySchema(many=True))
    def get(self, args: dict[str, Any]) -> list[Cycle]:
        """List cycles, newest first.

        The response holds no stage record. Read one cycle to get those, because four
        stage records per row would cost one query per row.

        :param args: The query arguments.
        :returns: The cycles, newest first.
        """
        return scope().reader.cycles(status=args.get("status"), limit=args["limit"])


@blp.route("/cycles/<cycle_id>")
class CycleDetail(MethodView):
    """One cycle, with its stage records."""

    decorators = (requires(Role.WATCHER),)

    @blp.response(200, CycleSchema)
    def get(self, cycle_id: str) -> Cycle:
        """Read one cycle in full.

        :param cycle_id: The cycle id.
        :returns: The cycle.
        """
        return _cycle(cycle_id)


@blp.route("/cycles/<cycle_id>/asks")
class CycleAsks(MethodView):
    """Ask one cycle for something, or list what people asked it for."""

    decorators = (requires(Role.ACTOR),)

    @blp.response(200, AskSchema(many=True))
    @blp.alt_response(404, description="No cycle carries that id.")
    def get(self, cycle_id: str) -> list[Continuation]:
        """List every ask made of one cycle, newest first.

        :param cycle_id: The cycle id.
        :returns: The asks.
        """
        ctx = scope()
        if ctx.reader.cycle(cycle_id) is None:
            abort(404, message=f"no cycle {cycle_id!r} is recorded")
        return ctx.writer.said(cycle_id)

    @blp.arguments(AskArgs, location="json")
    @blp.response(202, AskSchema)
    @blp.alt_response(404, description="No cycle carries that id.")
    @blp.alt_response(409, description="An ask already waits on this cycle.")
    def post(self, args: dict[str, Any], cycle_id: str) -> Continuation:
        """Queue one ask on one cycle.

        The request queues the ask and answers 202, because a worker runs it and a request
        cannot wait minutes. The kind says what the worker does. See
        :class:`~sodbreak.models.cycle.AskKind`. One cycle holds one waiting ask, so a second
        one answers 409 until the first has run.

        :param args: The request body.
        :param cycle_id: The cycle id.
        :returns: The queued ask.
        """
        ctx = scope()
        if ctx.reader.cycle(cycle_id) is None:
            abort(404, message=f"no cycle {cycle_id!r} is recorded")
        try:
            return ctx.writer.say(cycle_id, args["message"], by=actor(), kind=args["kind"])
        except ContinuationError as exc:
            abort(409, message=str(exc))


@blp.route("/cycles/<cycle_id>/scorecard")
class CycleScorecard(MethodView):
    """The scorecard of one scoring stage."""

    decorators = (requires(Role.WATCHER),)

    @blp.arguments(StageArgs, location="query")
    @blp.response(200, ScorecardSchema)
    def get(self, args: dict[str, Any], cycle_id: str) -> Any:
        """Build the scorecard from the recorded verdicts.

        :param args: The query arguments.
        :param cycle_id: The cycle id.
        :returns: The scorecard.
        """
        cycle = _cycle(cycle_id)
        found = scope().reader.scorecard(cycle, args["stage"])
        if found is None:
            abort(404, message=f"the {args['stage']} stage of {cycle_id!r} recorded no verdict")
        return found


@blp.route("/cycles/<cycle_id>/verdicts")
class CycleVerdicts(MethodView):
    """Every verdict one scoring stage wrote."""

    decorators = (requires(Role.WATCHER),)

    @blp.arguments(StageArgs, location="query")
    @blp.response(200, VerdictSchema(many=True))
    def get(self, args: dict[str, Any], cycle_id: str) -> list[Verdict]:
        """Read the verdicts of one scoring stage.

        :param args: The query arguments.
        :param cycle_id: The cycle id.
        :returns: The verdicts, in target id order.
        """
        return scope().reader.verdicts(cycle_id, args["stage"])


@blp.route("/cycles/<cycle_id>/plan")
class CyclePlan(MethodView):
    """The plan the meta council wrote."""

    decorators = (requires(Role.WATCHER),)

    @blp.response(200, PlanSchema)
    def get(self, cycle_id: str) -> Any:
        """Read the plan of one cycle.

        :param cycle_id: The cycle id.
        :returns: The plan.
        """
        found = scope().reader.plan(cycle_id)
        if found is None:
            abort(404, message=f"the Plan stage of {cycle_id!r} recorded no plan")
        return found
