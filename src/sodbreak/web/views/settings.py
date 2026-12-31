"""The platform settings page, for an admin.

The page answers two questions. Can this process reach the models the configuration names?
And who does the platform know? A shell answers the first with ``sodbreak llm list``,
``sodbreak llm roles``, ``sodbreak llm check``, and ``sodbreak config show``, and the second
with ``sodbreak user list`` and ``sodbreak project list``. A person looking at a stuck loop in
a browser has no shell, so the page gathers all of it.

The page edits no configuration file. A change to the process-wide tables goes in
``config/sodbreak.toml`` or in the environment, and the process restarts. A change to one
project goes on that project's own settings page, which an owner reads. What an admin does
here is the user directory: create a user ahead of a first login, grant or revoke the admin
flag, disable an account, reset a pinned subject. :mod:`sodbreak.web.views.admin` holds those
writes.

Two rules keep a credential off the page.

No value of a secret renders. :class:`~sodbreak.llm.providers.ProviderCheck` reports an
argument by name alone, and the page prints the variable name and whether it resolved. A
default renders only for an argument that is not a secret.

:meth:`~sodbreak.config.Settings.redacted` supplies the configuration block, so a set secret
renders as a mask and an unset one renders as null. That is the same payload ``sodbreak
config show`` prints.

The page names every endpoint and every variable the configuration reaches for, which is
deployment topology. That is why it belongs to a platform admin and to no project role.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from typing import TYPE_CHECKING, Any

from flask import Blueprint, render_template
from pydantic import ValidationError

from sodbreak.models.worker import WorkerHeartbeat
from sodbreak.storage.base import StorageError
from sodbreak.storage.keys import WORKER_PARTITION, worker_prefix
from sodbreak.web.context import context
from sodbreak.web.forms import EnsureUserForm, UserIdForm
from sodbreak.web.seats import seat_rows
from sodbreak.web.security import requires_admin

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Mapping

    from sodbreak.llm.providers import ProviderSpec
    from sodbreak.models.auth import User
    from sodbreak.models.project import ProjectConfig

__all__ = ["bp"]

LOGGER = logging.getLogger(__name__)

bp = Blueprint("settings", __name__, url_prefix="/settings")


@bp.route("/")
@requires_admin
def index() -> str:
    """Render the users, the projects, the resolved configuration, the backends, and the roles.

    :returns: The page.
    """
    from sodbreak.llm.providers import resolve_providers

    ctx = context()
    settings = ctx.settings
    providers = resolve_providers(settings.providers)
    projects = _projects()
    return render_template(
        "settings/index.html",
        users=_users(),
        projects=projects,
        spend=_spend(projects or []),
        workers=_workers(),
        now=dt.datetime.now(tz=dt.UTC),
        ensure_form=EnsureUserForm(),
        user_form=UserIdForm(),
        backends=_backends(providers),
        roles=seat_rows(settings.models, providers),
        config=json.dumps(settings.redacted(), indent=2, sort_keys=True, default=str),
        config_paths=_config_paths(),
        secrets_key_set=settings.secrets_key is not None
        and bool(settings.secrets_key.get_secret_value()),
        login=(
            "provider" if settings.auth.enabled else "dev user" if settings.auth.dev_user else "off"
        ),
    )


def _users() -> list[User] | None:
    """Read every user, for the directory section alone.

    :returns: The users, or ``None`` when the record store did not answer.
    """
    try:
        return context().users.list()
    except StorageError:
        LOGGER.warning("the settings page could not read the users", exc_info=True)
        return None


def _workers() -> list[WorkerHeartbeat] | None:
    """Read every heartbeat, freshest first.

    In cronjob mode these are the dispatcher and the ephemeral Jobs still running, which is
    the list an admin wants when asking what the cluster is doing right now.

    :returns: The heartbeats, or ``None`` when the record store did not answer.
    """
    try:
        records = context().records.query(WORKER_PARTITION, sk_prefix=worker_prefix())
    except StorageError:
        LOGGER.warning("the settings page could not read the workers", exc_info=True)
        return None
    beats: list[WorkerHeartbeat] = []
    for record in records:
        try:
            beats.append(WorkerHeartbeat.model_validate(record.data))
        except ValidationError:
            continue
    return sorted(beats, key=lambda beat: beat.updated_at, reverse=True)


def _spend(projects: list[ProjectConfig]) -> dict[str, float]:
    """Read what every project spent over the last thirty days.

    :param projects: The projects.
    :returns: Dollars by project id. A project whose store did not answer is absent.
    """
    from sodbreak.web.scope import scope_for

    found: dict[str, float] = {}
    for project in projects:
        try:
            found[project.id] = sum(day.usd for day in scope_for(project).reader.spend(30))
        except StorageError:
            LOGGER.warning(
                "the settings page could not read the spend", extra={"project": project.id}
            )
    return found


def _projects() -> list[ProjectConfig] | None:
    """Read every project, disabled ones included.

    :returns: The projects, or ``None`` when the record store did not answer.
    """
    try:
        return context().catalog.list(enabled_only=False)
    except StorageError:
        LOGGER.warning("the settings page could not read the projects", exc_info=True)
        return None


def _backends(providers: Mapping[str, ProviderSpec]) -> list[dict[str, Any]]:
    """Describe every backend this process can reach.

    The source value says whether the ``[providers]`` section touched the entry. An operator
    who wrote an endpoint has to see that here, or they cannot tell a setting that took
    effect from one that did nothing.

    :param providers: The effective backend table.
    :returns: One row per backend, holding no credential value.
    """
    from sodbreak.llm.providers import PROVIDERS, check_provider, options_for

    rows: list[dict[str, Any]] = []
    for name, spec in providers.items():
        if name not in PROVIDERS:
            source = "configured"
        elif spec != PROVIDERS[name]:
            source = f"adjusted by [providers.{name}]"
        else:
            source = "shipped"
        check = check_provider(
            name,
            options=options_for(name, providers=providers),
            providers=providers,
        )
        rows.append(
            {
                "name": name,
                "source": source,
                "kind": str(spec.kind),
                "model": spec.model,
                "help": spec.help,
                "flags": ", ".join(spec.flags),
                "notes": spec.notes,
                "state": "pass" if check.ok else "fail",
                "summary": check.summary(),
                "args": [_argument(arg, check.present) for arg in spec.args],
            }
        )
    return rows


def _argument(arg: Any, present: tuple[str, ...]) -> dict[str, Any]:
    """Describe one provider argument.

    A default renders only for an argument that is not a secret. A secret takes its value
    from the environment and never from the configuration file, so a default on one would
    mean a credential reached a file this project expects in git.

    The state has three values rather than two. An unset optional value is not a fault, so
    it reads as neither a pass nor a failure. An unset required value stops a run.

    :param arg: The :class:`~sodbreak.llm.providers.ProviderArg`.
    :param present: The flag names that resolved, from the check.
    :returns: One row, holding no credential value.
    """
    resolved = arg.flag in present
    if resolved:
        state = "pass"
    elif arg.required:
        state = "fail"
    else:
        state = "none"
    return {
        "flag": arg.flag,
        "env_var": arg.env_var,
        "need": "required" if arg.required else "optional",
        "kind": "secret" if arg.secret else "value",
        "set": resolved,
        "state": state,
        "default": "" if arg.secret else (arg.default or ""),
    }


def _config_paths() -> list[dict[str, Any]]:
    """Report every path the loader reads, and whether it exists.

    A value that surprises a reader usually comes from a file they forgot. So the page names
    the files rather than only the result.

    This reads the same list the loader reads, which honors ``SODBREAK_CONFIG_FILE``. It
    does not see ``sodbreak serve --config PATH``, because that flag resolves the settings
    before :func:`sodbreak.web.app.create_app` runs and nothing records the path. The page
    says so rather than claiming the list is complete.

    :returns: One row per candidate path.
    """
    from sodbreak.config import default_config_paths

    return [{"path": str(path), "found": path.is_file()} for path in default_config_paths()]
