"""The health endpoint.

A readiness probe calls this. The body names each store, so a failure says which one is
down rather than only that the process is up.

The endpoint always answers 200. A degraded store shows in the ``status`` field instead. A
503 would make a Kubernetes probe remove the pod, and a dashboard that cannot reach the
blob store can still show every record. The chart decides what counts as unready, and this
endpoint gives it the facts to decide with.
"""

from __future__ import annotations

from typing import Any

from flask.views import MethodView
from flask_smorest import Blueprint

from sodbreak.web.api.schemas import HealthSchema
from sodbreak.web.context import context

__all__ = ["blp"]

blp = Blueprint(
    "health",
    __name__,
    description="Whether the record store and the blob store answer.",
)


@blp.route("/health")
class HealthResource(MethodView):
    """Report on both stores."""

    @blp.response(200, HealthSchema)
    def get(self) -> dict[str, Any]:
        """Report whether both stores answer.

        :returns: The health report.
        """
        return context().reader.health()
