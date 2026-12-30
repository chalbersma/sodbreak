"""The platform queue endpoint.

One call returns what runs or waits across every project the caller may read, with the
project on every row. :mod:`sodbreak.web.views.queue` renders the same gathering as a page,
and both read :func:`~sodbreak.web.views.queue.platform_queue`, so the page and the endpoint
cannot disagree.
"""

from __future__ import annotations

from typing import Any

from flask.views import MethodView
from flask_smorest import Blueprint

from sodbreak.web.api.schemas import QueueSchema
from sodbreak.web.security import requires_login
from sodbreak.web.views import visible_projects
from sodbreak.web.views.queue import platform_queue

__all__ = ["blp"]

blp = Blueprint(
    "queue",
    __name__,
    description="What runs or waits across every project the caller may read.",
)


@blp.route("/queue")
class QueueResource(MethodView):
    """The platform queue."""

    decorators = (requires_login,)

    @blp.response(200, QueueSchema)
    def get(self) -> dict[str, Any]:
        """Gather the live cycles, the touchable work, the open questions, and the waiting turns.

        :returns: The four lists and the project ids the sweep covered.
        """
        gathered = platform_queue(visible_projects())
        return {
            "projects": gathered.projects,
            "cycles": gathered.cycles,
            "work": gathered.work,
            "questions": gathered.questions,
            "asks": gathered.asks,
        }
