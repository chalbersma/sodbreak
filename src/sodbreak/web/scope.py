"""The project one request works in.

Every project page and every project endpoint sits under ``/p/<project_id>`` or
``/api/v1/projects/<project_id>``. The gate resolves that id into a
:class:`~sodbreak.models.project.ProjectConfig` and checks the principal against it. This
module turns that record into the objects a handler reads and writes through: a reader, a
writer, a target registry, a groom channel, and a feedback channel, each bound to the one
project.

:func:`scope` builds them once per request and caches them on ``g``. A handler calls it the
way it used to call :func:`~sodbreak.web.context.context`, and the attribute names match, so
``scope().reader`` reads this project and nothing else.

:func:`scope_for` builds the same bundle for a project a platform page names, such as one
card on the platform dashboard, with no cache.

The settings a project runs under come from :meth:`~sodbreak.projects.catalog.ProjectCatalog
.settings_for`, with its secrets laid over the global credentials. The registry comes from
:meth:`~sodbreak.projects.catalog.ProjectCatalog.registry_for`, with its target overrides laid
over the shipped library. So an owner's edit reaches the next request with no restart.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from flask import g

from sodbreak.jira.feedback import FeedbackChannel
from sodbreak.jira.groom import GroomChannel
from sodbreak.web.context import context
from sodbreak.web.reader import StoreReader
from sodbreak.web.writer import StoreWriter

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.config import Settings
    from sodbreak.models.project import ProjectConfig
    from sodbreak.targets.registry import TargetRegistry

__all__ = ["ProjectScope", "scope", "scope_for"]


@dataclass(slots=True)
class ProjectScope:
    """What a handler reaches for inside one project.

    :ivar project: The project record.
    :ivar settings: The settings the project runs under.
    :ivar registry: The target library, with the project's overrides laid over it.
    :ivar reader: The read layer, bound to this project.
    :ivar writer: The project writes a person makes, bound to this project.
    :ivar groom: The framework issue channel. It carries no queue, so it composes a draft
        and files nothing.
    :ivar feedback: The question channel. It writes an answer and never posts to Jira.
    """

    project: ProjectConfig
    settings: Settings
    registry: TargetRegistry
    reader: StoreReader
    writer: StoreWriter
    groom: GroomChannel
    feedback: FeedbackChannel


def scope() -> ProjectScope:
    """Return the scope of the project this request names.

    The gate sets ``g.project``. A request whose project could not be read, because the
    store did not answer, falls back to the project the settings describe, so an admin still
    reads the page that says the store is down.

    :raises RuntimeError: The route declared no project rule, so no project is in scope.
    :returns: The scope, built once per request.
    """
    held = g.get("scope")
    if isinstance(held, ProjectScope):
        return held
    project = g.get("project")
    if project is None:
        if g.get("project_id") is None:
            raise RuntimeError("no project on this request. The route declared no project rule")
        project = context().catalog.config_from_settings()
    built = scope_for(project)
    g.scope = built
    return built


def scope_for(project: ProjectConfig) -> ProjectScope:
    """Build the scope of one project.

    :param project: The project record.
    :returns: The scope.
    """
    ctx = context()
    settings = ctx.catalog.settings_for(project)
    registry = ctx.catalog.registry_for(project)
    groom = GroomChannel.from_settings(settings, records=ctx.records, targets=registry)
    return ProjectScope(
        project=project,
        settings=settings,
        registry=registry,
        reader=StoreReader.from_settings(settings, records=ctx.records, blobs=ctx.blobs),
        writer=StoreWriter(records=ctx.records, project_id=project.id, groom=groom),
        groom=groom,
        feedback=FeedbackChannel.from_settings(settings, records=ctx.records),
    )
