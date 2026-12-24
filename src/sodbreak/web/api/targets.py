"""The target endpoints.

A target is a markdown policy file, and the library is loaded at startup. So these reads
touch the registry rather than the record store. The one exception is the latest verdict,
which the loop writes into the project partition.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from flask.views import MethodView
from flask_smorest import Blueprint, abort

from sodbreak.web.api.args import TargetListArgs
from sodbreak.web.api.schemas import TargetSchema, TargetSummarySchema, VerdictSchema
from sodbreak.web.context import context

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.models.target import Target

__all__ = ["blp"]

blp = Blueprint(
    "targets",
    __name__,
    description="The policy library. A target says what good means at one maturity.",
)


@blp.route("/targets")
class TargetList(MethodView):
    """List the loaded targets."""

    @blp.arguments(TargetListArgs, location="query")
    @blp.response(200, TargetSummarySchema(many=True))
    def get(self, args: dict[str, Any]) -> list[Target]:
        """List the targets, in target id order.

        The response holds no markdown body, because a list page shows one line per target
        and a body runs to pages. Read one target to get its body.

        :param args: The query arguments.
        :returns: The matching targets.
        """
        registry = context().registry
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

    @blp.response(200, TargetSchema)
    def get(self, target_id: str) -> Target:
        """Read one target in full.

        :param target_id: The target id.
        :returns: The target.
        """
        registry = context().registry
        if target_id not in registry:
            abort(404, message=f"no target {target_id!r} is loaded")
        return registry.get(target_id)


@blp.route("/targets/<target_id>/verdict")
class TargetVerdict(MethodView):
    """The latest verdict on one target."""

    @blp.response(200, VerdictSchema)
    def get(self, target_id: str) -> Any:
        """Read the latest recorded verdict for one target.

        The target state record holds it, so this is one read rather than a walk over
        every cycle.

        :param target_id: The target id.
        :returns: The verdict.
        """
        for verdict in context().reader.target_verdicts():
            if verdict.target_id == target_id:
                return verdict
        abort(404, message=f"no verdict is recorded for target {target_id!r}")
