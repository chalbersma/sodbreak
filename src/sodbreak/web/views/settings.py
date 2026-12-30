"""The settings page.

The page answers one question. Can this process reach the models the configuration names?
A shell answers it with ``sodbreak llm list``, ``sodbreak llm roles``, ``sodbreak llm
check``, and ``sodbreak config show``. A person looking at a stuck loop in a browser has no
shell, so the page gathers all four.

The page edits no configuration. That write path needs two things this project does not have
yet. It needs the token authentication the ``api-authn-authz`` target scores. It also needs
a decision about where the record lives, because a configuration file in git is the record
today, and a page that edits one has to either write that file or hold a second source of
truth. ``possible_todo.md`` carries both.

It does carry the queue switch, and that is not a configuration write. The switch has a home
already, which is the project record, and a worker reads it from there. So it needs neither
of the two things above. It sits here because a person who comes to this page has come to ask
what the worker is doing, and holding the worker is the next thing they want. The dashboard
carries the same control. See :mod:`sodbreak.web.views.dashboard`.

Reading the switch is the one store read on this page, and it is guarded. A person reads this
page to work out why something is broken, and a record store that does not answer is one of
the things that can be broken. So a failed read renders the section as unavailable and the
rest of the page still renders.

Two rules keep a credential off the page.

No value of a secret renders. :class:`~sodbreak.llm.providers.ProviderCheck` reports an
argument by name alone, and the page prints the variable name and whether it resolved. A
default renders only for an argument that is not a secret.

:meth:`~sodbreak.config.Settings.redacted` supplies the configuration block, so a set secret
renders as a mask and an unset one renders as null. That is the same payload ``sodbreak
config show`` prints.

One thing the page does expose is deployment topology. It names every endpoint and every
variable the configuration reaches for. The whole web UI holds no authentication today, so
this matches what the work queue and the council transcripts already show. It is still one
more reason the ``api-authn-authz`` target matters.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from flask import Blueprint, render_template

from sodbreak.storage.base import StorageError
from sodbreak.web.context import context
from sodbreak.web.forms import QueuePauseForm

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Mapping

    from sodbreak.llm.providers import ProviderSpec
    from sodbreak.models.score import ProjectState

__all__ = ["bp"]

LOGGER = logging.getLogger(__name__)

bp = Blueprint("settings", __name__, url_prefix="/settings")


@bp.route("/")
def index() -> str:
    """Render the queue switch, the resolved configuration, the backends, and the roles.

    :returns: The page.
    """
    from sodbreak.llm.providers import resolve_providers

    ctx = context()
    settings = ctx.settings
    providers = resolve_providers(settings.providers)
    return render_template(
        "settings/index.html",
        backends=_backends(providers),
        roles=_roles(settings.models, providers),
        config=json.dumps(settings.redacted(), indent=2, sort_keys=True, default=str),
        config_paths=_config_paths(),
        queue=_queue(),
        pause_form=QueuePauseForm(back="settings"),
    )


def _queue() -> ProjectState | None:
    """Read the project record, for the queue switch alone.

    :returns: The state, or ``None`` when the record store did not answer.
    """
    try:
        return context().reader.project()
    except StorageError:
        LOGGER.warning("the settings page could not read the queue switch", exc_info=True)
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


def _roles(
    models: Mapping[str, str],
    providers: Mapping[str, ProviderSpec],
) -> list[dict[str, Any]]:
    """Map every council seat to the backend it lands on.

    A role whose prefix the registry does not carry reports that rather than failing.
    pydantic-ai reads more prefixes than sodbreak declares, so the registry makes no claim
    about one it does not hold.

    :param models: The ``[models]`` table.
    :param providers: The effective backend table.
    :returns: One row per role, in role order.
    """
    from sodbreak.llm.providers import missing_for_model, options_for, provider_for_model

    resolved: dict[str, dict[str, Any]] = {}
    for model in models.values():
        spec = provider_for_model(model, providers=providers)
        if spec is not None and spec.name not in resolved:
            resolved[spec.name] = options_for(spec.name, providers=providers)

    rows: list[dict[str, Any]] = []
    for role, model in sorted(models.items()):
        spec = provider_for_model(model, providers=providers)
        options = resolved.get(spec.name, {}) if spec is not None else {}
        missing = missing_for_model(model, options=options, providers=providers)
        rows.append(
            {
                "role": role,
                "model": model,
                "backend": spec.name if spec is not None else "not in the registry",
                "state": "fail" if missing else "pass",
                "missing": ", ".join(missing),
            }
        )
    return rows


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
