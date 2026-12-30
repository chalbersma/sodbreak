"""Arguments and helpers that every sodbreak command shares.

A subcommand module calls :func:`add_global_arguments` so one flag means one thing
everywhere. It then calls :func:`settings_from_args` to turn the parsed arguments into a
:class:`~sodbreak.config.Settings` instance with the logging already installed.

A command that spends money also calls :func:`refuse_unreachable_roles` before its first
model call. That is the gate, and it is the reason :mod:`sodbreak.llm.providers` exists.

A command that acts on one project calls :func:`project_settings` once it holds a record
store. The settings :func:`settings_from_args` returns describe the process, and the TOML
``[project]``, ``[jira]``, and ``[forge]`` tables in them seed the first project and nothing
more. The project catalog in the store is the truth after that, so a command that ran cycles
against the TOML alone would run them against a project an owner may have reconfigured. See
:class:`~sodbreak.projects.catalog.ProjectCatalog`.

Every write a command makes names :func:`cli_actor` as the actor, so a record says which
operating system user ran the command rather than the word ``cli``.
"""

from __future__ import annotations

import argparse
import getpass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sodbreak.config import Settings, load_settings
from sodbreak.logging import configure_logging

if TYPE_CHECKING:  # pragma: no cover - imported for typing only
    from sodbreak.llm.registry import ModelRegistry
    from sodbreak.models.project import ProjectConfig
    from sodbreak.projects.catalog import ProjectCatalog
    from sodbreak.storage.base import RecordStore

__all__ = [
    "EXIT_OK",
    "EXIT_POLICY",
    "EXIT_USAGE",
    "ProjectChoiceError",
    "UnreachableRolesError",
    "add_global_arguments",
    "cli_actor",
    "project_settings",
    "refuse_unreachable_roles",
    "settings_from_args",
]

#: Exit code for a run that finished its work.
EXIT_OK = 0

#: Exit code for a run that a configuration or input problem stopped.
EXIT_USAGE = 2

#: Exit code for a run that a policy decision stopped, such as a failing target.
EXIT_POLICY = 3


class UnreachableRolesError(RuntimeError):
    """A configured role cannot reach its model backend.

    This raises before the first model call. The message names the flag and the variable
    that would fix it, so an operator needs no second command to find out.
    """


class ProjectChoiceError(RuntimeError):
    """A command cannot tell which project it should act on.

    The message lists the projects and names the flag, so an operator needs no second
    command to find out.
    """


def cli_actor() -> str:
    """Name the person running this command, for every record a command writes.

    The operating system user is the best name a terminal has. It is not an authenticated
    identity, and a record that carries it says so by the ``cli:`` prefix, which no web
    login can produce.

    :returns: ``cli:`` and the user name, or ``cli:unknown`` when the system reports none.
    """
    try:
        name = getpass.getuser()
    except OSError, KeyError:  # pragma: no cover - depends on the host
        name = ""
    return f"cli:{name or 'unknown'}"


def project_settings(
    args: argparse.Namespace,
    settings: Settings,
    records: RecordStore,
) -> Settings:
    """Resolve the project one command acts on, through the catalog.

    ``--project`` names one. Without the flag, a catalog holding exactly one enabled project
    picks it, and a catalog holding several refuses, because a command that guessed would
    run a cycle against the wrong repository. A catalog holding no project at all falls back
    to the process settings, so a fresh checkout and every offline test run the TOML as they
    always did.

    The catalog is read through the store the command already built, rather than a second
    one, so a command that was pointed at a memory store stays in memory.

    :param args: The parsed arguments, holding the flags :func:`add_global_arguments` added.
    :param settings: The process settings :func:`settings_from_args` returned.
    :param records: The record store the command opened.
    :raises ProjectChoiceError: ``--project`` names no project the store holds, or the
        store holds several and the flag is absent.
    :returns: The settings the project runs under.
    """
    from sodbreak.projects.catalog import ProjectCatalog

    catalog = ProjectCatalog(records=records, settings=settings)
    wanted = getattr(args, "project", None)
    if wanted:
        config = catalog.get(wanted)
        if config is not None:
            return _settings_for(catalog, config)
        if not catalog.list(enabled_only=False):
            # A fresh store. The flag pins the id the process settings already carry, which
            # is what it did before the catalog existed.
            return settings
        raise ProjectChoiceError(
            f"no project {wanted!r} exists. Run `sodbreak project list` to see them."
        )
    enabled = catalog.list()
    if not enabled:
        return settings
    if len(enabled) == 1:
        return _settings_for(catalog, enabled[0])
    names = ", ".join(config.id for config in enabled)
    raise ProjectChoiceError(
        f"the store holds {len(enabled)} enabled projects ({names}). Pass --project ID to "
        "say which one this command acts on."
    )


def _settings_for(catalog: ProjectCatalog, config: ProjectConfig) -> Settings:
    """Turn one project record into settings, naming the project when that fails.

    :param catalog: The project catalog.
    :param config: The project.
    :raises ProjectChoiceError: The project cannot be turned into settings.
    :returns: The settings.
    """
    from sodbreak.projects.catalog import ProjectError

    try:
        return catalog.settings_for(config)
    except ProjectError as exc:
        raise ProjectChoiceError(f"project {config.id} cannot be used: {exc}") from exc


def refuse_unreachable_roles(registry: ModelRegistry) -> None:
    """Stop a run when a configured role cannot reach its backend.

    Every command that spends money calls this first. A sweep that discovers an unset key on
    case 19 of 25 has already spent the money on the first 18.

    One case makes this more than a convenience. ``LiteLLMProvider`` reads no environment
    variable, and its base URL defaults to the OpenAI API. So a ``litellm:`` role with no
    gateway URL does not fail. It sends the evidence pack to OpenAI instead. This refuses
    that run. See :mod:`sodbreak.llm.providers`.

    A role on the test path never blocks, because ``TestModel`` needs nothing. So
    ``--models test`` stays free and offline.

    :param registry: The role table for the run.
    :raises UnreachableRolesError: A role is missing a value it cannot run without.
    """
    broken = registry.preflight()
    if not broken:
        return

    # Several roles usually share one backend, so one unset key breaks all of them. Group
    # by the missing argument, or the message repeats one remedy five times.
    grouped: dict[tuple[str, ...], list[str]] = {}
    for role, missing in sorted(broken.items()):
        grouped.setdefault(missing, []).append(role)
    lines = [
        f"set {', '.join(missing)} to reach {', '.join(roles)}"
        for missing, roles in grouped.items()
    ]
    raise UnreachableRolesError(
        "a configured role cannot reach its model backend, so this run would fail or "
        "misroute after it started spending. "
        + "; ".join(lines)
        + ". Run `sodbreak llm roles` for the whole table, or pass --models test for an "
        "offline run."
    )


def add_global_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Add the flags every sodbreak command accepts.

    :param parser: The parser to extend.
    :returns: The same parser, so a caller can chain the call.
    """
    group = parser.add_argument_group(
        "global options",
        "Flags that every sodbreak command accepts.",
    )
    group.add_argument(
        "--config",
        type=Path,
        default=None,
        metavar="PATH",
        help=(
            "Read defaults from this TOML file instead of config/sodbreak.toml. "
            "The environment still overrides every value in it. "
            "A secret in this file is ignored on purpose: read secrets from the environment."
        ),
    )
    group.add_argument(
        "--project",
        default=None,
        metavar="ID",
        help=(
            "Act on this project id instead of the configured one. "
            "The id prefixes every stored record, so two projects can share one table."
        ),
    )
    group.add_argument(
        "--log-level",
        default=None,
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Set the log level. The configured value applies when this flag is absent.",
    )
    group.add_argument(
        "--text-logs",
        action="store_true",
        help=(
            "Write readable text logs instead of JSON. "
            "Use this at a terminal. A cluster wants the JSON default."
        ),
    )
    return parser


def settings_from_args(args: argparse.Namespace) -> Settings:
    """Build the settings for a command run, and install the logging.

    The function applies the global flags as overrides, so a flag beats both the
    environment and the TOML file.

    :param args: The parsed arguments, holding the flags :func:`add_global_arguments` added.
    :returns: The resolved settings.
    """
    overrides: dict[str, Any] = {}
    logs: dict[str, Any] = {}

    if getattr(args, "project", None):
        overrides["project"] = {"id": args.project}
    if getattr(args, "log_level", None):
        logs["level"] = args.log_level
    if getattr(args, "text_logs", False):
        logs["json_output"] = False
    if logs:
        overrides["logs"] = logs

    settings = load_settings(getattr(args, "config", None), **overrides)
    configure_logging(level=settings.logs.level, json_output=settings.logs.json_output)
    return settings
