"""The HTML pages.

Jinja renders the pages and htmx swaps the fragments. No JavaScript build step runs, and
no bundler enters the repository.

Two kinds of page exist. A **project page** sits under ``/p/<project_id>`` and reads one
project through :func:`sodbreak.web.scope.scope`. A **platform page** sits at the root and
reads the catalog, the users, or the principal's own profile. :data:`PROJECT_VIEW_MODULES`
and :data:`PLATFORM_VIEW_MODULES` name the two sets, and :func:`register_views` mounts them.

The project id travels through the URL and never through the session, so a bookmark works
and the gate reads the project from the path on every request. Two Flask hooks carry it, and
both sit on the application rather than on a blueprint, because a blueprint is a module level
object that a test registers on several applications and Flask refuses a setup call after the
first. A URL value preprocessor pops ``project_id`` out of every view's arguments and onto
``g``, so a view keeps its old signature. A URL default puts it back into every ``url_for``
call that builds a URL naming a project, so the templates keep their old ``url_for`` calls.

Every page reads through :class:`~sodbreak.web.reader.StoreReader`, the same layer the API
reads through. So a page and an endpoint cannot disagree about what a cycle holds.

:var PROJECT_PREFIX: The URL prefix every project page sits under.
:var PROJECT_VIEW_MODULES: The project page modules, in navigation order.
:var PLATFORM_VIEW_MODULES: The platform page modules, in navigation order.
:var UNKNOWN_FLEET: What the header shows when the record store does not answer.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

from flask import current_app, g

from sodbreak.models.worker import WorkerFleet
from sodbreak.storage.base import StorageError
from sodbreak.web.context import context
from sodbreak.web.scope import scope
from sodbreak.web.security import current_principal

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from flask import Flask

    from sodbreak.models.project import ProjectConfig

__all__ = [
    "PLATFORM_VIEW_MODULES",
    "PROJECT_PREFIX",
    "PROJECT_VIEW_MODULES",
    "UNKNOWN_FLEET",
    "header_values",
    "pull_project",
    "push_project",
    "register_views",
    "visible_projects",
]

#: The URL prefix every project page sits under.
PROJECT_PREFIX = "/p/<project_id>"

#: The project page modules, in navigation order. Each one reads one project.
PROJECT_VIEW_MODULES: tuple[str, ...] = (
    "dashboard",
    "targets",
    "cycles",
    "councils",
    "work",
    "questions",
    "project_settings",
)

#: The platform page modules, in navigation order. None of them reads one project.
PLATFORM_VIEW_MODULES: tuple[str, ...] = (
    "projects",
    "queue",
    "settings",
    "admin",
    "auth",
    "me",
)

#: What the header shows when the record store does not answer. This is not the same as an
#: empty fleet. An empty fleet means the store answered and holds no worker.
UNKNOWN_FLEET = WorkerFleet(
    label="unknown",
    tone="warn",
    detail="The record store did not answer, so nothing here knows whether a worker runs.",
)


def register_views(app: Flask) -> None:
    """Register every page blueprint, the project id hooks, and the shared template values.

    :param app: The application.
    """
    app.url_value_preprocessor(pull_project)
    app.url_defaults(push_project)
    for name in PROJECT_VIEW_MODULES:
        module = import_module(f"sodbreak.web.views.{name}")
        bp = module.bp
        app.register_blueprint(bp, url_prefix=f"{PROJECT_PREFIX}{bp.url_prefix or ''}")
    for name in PLATFORM_VIEW_MODULES:
        module = import_module(f"sodbreak.web.views.{name}")
        app.register_blueprint(module.bp)
    app.context_processor(header_values)


def pull_project(endpoint: str | None, values: dict[str, Any] | None) -> None:
    """Move the project id from the view arguments onto ``g``.

    This runs before the gate, so the gate reads ``g.project_id``. It covers every endpoint
    of the application, the API included, so a view never receives the id as an argument.

    :param endpoint: The matched endpoint. Unused.
    :param values: The view arguments. The id leaves them here.
    """
    del endpoint
    if values is not None:
        g.project_id = values.pop("project_id", None)


def push_project(endpoint: str, values: dict[str, Any]) -> None:
    """Put the current project id into a ``url_for`` call that needs one.

    A template on a project page calls ``url_for('cycles.detail', cycle_id=...)`` and says
    nothing about the project, so this supplies it. An explicit ``project_id`` wins, which is
    how a platform page links into a project.

    :param endpoint: The endpoint being built.
    :param values: The values the call supplied. The id joins them here.
    """
    if "project_id" in values:
        return
    held = g.get("project_id")
    if held and current_app.url_map.is_endpoint_expecting(endpoint, "project_id"):
        values["project_id"] = held


def visible_projects() -> list[ProjectConfig]:
    """Return the projects the current principal may read, in id order.

    An admin sees every project, disabled ones included. Anyone else sees the enabled
    projects their roles name.

    :returns: The projects.
    """
    principal = current_principal()
    if principal is None:
        return []
    catalog = context().catalog
    if principal.is_admin:
        return catalog.list(enabled_only=False)
    return [project for project in catalog.list() if project.id in principal.roles]


def header_values() -> dict[str, Any]:
    """Supply the values every page header shows.

    The header carries the worker state, because an empty queue and a dead worker look the
    same on every other page. Inside a project it also carries the open question count and
    the queue switch, because a blocked cycle clears only when a person answers and a paused
    queue looks like an empty one. It carries the projects the principal may switch to.

    A store that cannot answer reports an unknown worker state, zero questions, an unpaused
    queue, and no projects, rather than raising. An error page renders through this same
    processor, so a raise here would turn a 500 into a second 500 and hide the first one.

    :returns: The values to add to every template context.
    """
    values: dict[str, Any] = {
        "open_question_count": 0,
        "worker_fleet": UNKNOWN_FLEET,
        "queue_paused": False,
        "projects": [],
        "current_project": g.get("project"),
    }
    try:
        values["worker_fleet"] = context().reader.fleet()
        values["projects"] = visible_projects()
        if g.get("project_id"):
            held = scope()
            values["open_question_count"] = len(held.reader.open_questions())
            values["queue_paused"] = held.reader.project().queue_paused
            values["current_project"] = held.project
    except StorageError, RuntimeError:
        pass
    return values
