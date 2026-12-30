"""The HTML pages.

Jinja renders the pages and htmx swaps the fragments. No JavaScript build step runs, and
no bundler enters the repository.

htmx itself is not vendored, and ``web.htmx_url`` is empty by default. So every page renders
and every link works out of the box, and the transcript fragment does not poll until a
deployment sets ``SODBREAK_WEB_HTMX_URL`` or drops the file into ``static/``. A fragment
route answers either way, because a poll and a page load reach the same handler.

Every page reads through :class:`~sodbreak.web.reader.StoreReader`, the same layer the API
reads through. So a page and an endpoint cannot disagree about what a cycle holds.

Two pages write. The question page answers a question, and the dashboard decides a maturity
proposal. Both arrive as a form post with a CSRF token.

:func:`register_views` registers each blueprint. The import is lazy, by name, so a view
module imports after :mod:`sodbreak.web.context` rather than beside it.

:var VIEW_MODULES: The modules :func:`register_views` loads, in navigation order.
:var UNKNOWN_FLEET: What the header shows when the record store does not answer.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

from sodbreak.models.worker import WorkerFleet
from sodbreak.storage.base import StorageError
from sodbreak.web.context import context

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from flask import Flask

__all__ = ["UNKNOWN_FLEET", "VIEW_MODULES", "register_views"]

#: The modules :func:`register_views` loads, in navigation order.
VIEW_MODULES: tuple[str, ...] = (
    "dashboard",
    "targets",
    "cycles",
    "councils",
    "work",
    "questions",
    "settings",
)

#: What the header shows when the record store does not answer. This is not the same as an
#: empty fleet. An empty fleet means the store answered and holds no worker.
UNKNOWN_FLEET = WorkerFleet(
    label="unknown",
    tone="warn",
    detail="The record store did not answer, so nothing here knows whether a worker runs.",
)


def register_views(app: Flask) -> None:
    """Register every page blueprint and the shared template values.

    :param app: The application.
    """
    for name in VIEW_MODULES:
        module = import_module(f"sodbreak.web.views.{name}")
        app.register_blueprint(module.bp)
    app.context_processor(header_values)


def header_values() -> dict[str, Any]:
    """Supply the values every page header shows.

    The header carries the open question count, because a blocked cycle clears only when a
    person answers. It carries the worker state too, because an empty queue and a dead
    worker look the same on every other page. It carries the queue switch for the same
    reason: a paused queue and an empty one also look alike, and the pause is the one the
    person who set it has to be reminded of.

    A store that cannot answer reports zero questions, an unknown worker state, and an
    unpaused queue, rather than raising. An error page renders through this same processor,
    so a raise here would turn a 500 into a second 500 and hide the first one. The unknown
    state is not the same as ``none``, which says the store answered and holds no worker.

    :returns: The values to add to every template context.
    """
    try:
        reader = context().reader
        return {
            "open_question_count": len(reader.open_questions()),
            "worker_fleet": reader.fleet(),
            "queue_paused": reader.project().queue_paused,
        }
    except StorageError, RuntimeError:
        return {
            "open_question_count": 0,
            "worker_fleet": UNKNOWN_FLEET,
            "queue_paused": False,
        }
