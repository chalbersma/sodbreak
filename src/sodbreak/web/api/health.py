"""The two public endpoints: the health check and the status word.

A readiness probe calls the health endpoint. The body names each store, so a failure says
which one is down rather than only that the process is up. The endpoint always answers 200.
A degraded store shows in the ``status`` field instead. A 503 would make a Kubernetes probe
remove the pod, and a dashboard that cannot reach the blob store can still show every record.
The chart decides what counts as unready, and this endpoint gives it the facts to decide with.

The status endpoint answers one word about the worker fleet and nothing more. A monitor that
wants to know whether anything runs reads it with no credential. It names no project, no
issue, and no person, because it is public.

Both are the only API routes that need no bearer token, and ``tests/test_web_security.py``
lists them as the whole exemption.
"""

from __future__ import annotations

from typing import Any

from flask.views import MethodView
from flask_smorest import Blueprint

from sodbreak.storage.base import StorageError
from sodbreak.web.api.schemas import HealthSchema, StatusSchema
from sodbreak.web.context import context
from sodbreak.web.security import public

__all__ = ["blp"]

blp = Blueprint(
    "health",
    __name__,
    description="Whether the record store and the blob store answer, and whether a worker runs.",
)


@blp.route("/health")
class HealthResource(MethodView):
    """Report on both stores."""

    decorators = (public,)

    @blp.response(200, HealthSchema)
    def get(self) -> dict[str, Any]:
        """Report whether both stores answer.

        :returns: The health report.
        """
        return context().reader.health()


@blp.route("/status")
class StatusResource(MethodView):
    """One word about the worker fleet."""

    decorators = (public,)

    @blp.response(200, StatusSchema)
    def get(self) -> dict[str, Any]:
        """Report whether a worker runs.

        The word comes from the same heartbeat reduction the page header shows. A store that
        does not answer reads as ``unknown`` rather than failing, for the reason the health
        endpoint never answers 503.

        :returns: The status word.
        """
        try:
            worker = context().reader.fleet().label
        except StorageError:
            worker = "unknown"
        return {"worker": worker}
