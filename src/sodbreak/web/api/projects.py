"""The project endpoints of the platform.

A client lists the projects it may read, reads one, and, as an owner, reads the members.
The record a client gets back carries no ACL and no secret. The ACL has its own endpoint
and a secret is never serialized by anything.

The two routes that name a project read it from ``g.project_id``, where the application's
URL preprocessor left it, rather than from an argument. Every view in the application reads
the project that way, so no view can be handed a project it did not check.
"""

from __future__ import annotations

from typing import Any

from flask import g
from flask.views import MethodView
from flask_smorest import Blueprint, abort

from sodbreak.models.auth import Role
from sodbreak.models.project import ProjectConfig
from sodbreak.web.api.schemas import DailySpendSchema, MemberSchema, ProjectSchema, SpendArgs
from sodbreak.web.context import context
from sodbreak.web.scope import scope_for
from sodbreak.web.security import requires, requires_admin, requires_login
from sodbreak.web.views import visible_projects

__all__ = ["blp", "project_view"]

blp = Blueprint(
    "projects",
    __name__,
    description="The projects this deployment runs. One Jira queue and one repository each.",
)


def project_view(config: ProjectConfig) -> dict[str, Any]:
    """Flatten one project for the schema.

    :param config: The record.
    :returns: The fields :class:`~sodbreak.web.api.schemas.ProjectSchema` declares.
    """
    return {
        "id": config.id,
        "name": config.title(),
        "enabled": config.enabled,
        "jira_url": config.jira.url,
        "jira_project_key": config.jira.project_key,
        "jira_epic": config.jira.epic,
        "forge_kind": config.forge.kind,
        "forge_org": config.forge.org,
        "forge_repo": config.forge.repo,
        "maturity": config.rules.maturity,
        "pass_level": config.rules.pass_level,
        "created_at": config.created_at,
        "updated_at": config.updated_at,
    }


def _named_project() -> ProjectConfig:
    """Read the project the URL names, or stop with a 404.

    :returns: The project.
    """
    project_id = str(g.get("project_id") or "")
    config = context().catalog.get(project_id)
    if config is None:
        abort(404, message=f"no project {project_id!r} exists")
    return config


@blp.route("/projects")
class ProjectList(MethodView):
    """The projects the caller may read."""

    decorators = (requires_login,)

    @blp.response(200, ProjectSchema(many=True))
    def get(self) -> list[dict[str, Any]]:
        """List the projects the caller holds a role in, or every project for an admin.

        :returns: The projects, in id order.
        """
        return [project_view(config) for config in visible_projects()]


@blp.route("/projects/<project_id>")
class ProjectDetail(MethodView):
    """One project."""

    decorators = (requires(Role.WATCHER),)

    @blp.response(200, ProjectSchema)
    def get(self) -> dict[str, Any]:
        """Read one project.

        :returns: The project.
        """
        return project_view(_named_project())


@blp.route("/projects/<project_id>/spend")
class ProjectSpend(MethodView):
    """What one project spent, one row per UTC day.

    A platform admin reads this for billing. It is the one project endpoint a project role
    does not open, because spend is a platform matter: the bill is the platform's, and an
    owner reading another project's spend would learn what that team is doing.
    """

    decorators = (requires_admin,)

    @blp.arguments(SpendArgs, location="query")
    @blp.response(200, DailySpendSchema(many=True))
    def get(self, args: dict[str, Any]) -> list[dict[str, Any]]:
        """Read the last so many days of spend, oldest first.

        :param args: ``days``, how many calendar days back from today. Default 90.
        :returns: The days that hold a record.
        """
        held = scope_for(_named_project())
        return [day.model_dump() for day in held.reader.spend(int(args.get("days", 90)))]


@blp.route("/projects/<project_id>/members")
class ProjectMembers(MethodView):
    """Who holds a role in one project."""

    decorators = (requires(Role.OWNER),)

    @blp.response(200, MemberSchema(many=True))
    def get(self) -> list[dict[str, Any]]:
        """Read the ACL of one project.

        :returns: One entry per member, in user id order.
        """
        config = _named_project()
        return [{"user_id": user_id, "role": role} for user_id, role in sorted(config.acl.items())]
