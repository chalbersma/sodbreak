"""The ``sodbreak project`` command.

A project is a record in the store, and this command is the terminal side of the project
settings page. It lists and shows projects, creates and changes them, turns them on and
off, grants and revokes roles, replaces or disables targets, and sets model overrides.

Every field of a project is reachable through ``--set path=value``. The path is dotted, so
``jira.url``, ``forge.repo``, ``rules.maturity``, and ``budget.max_cycle_usd`` all work, and
the value is read as JSON when it parses and as text when it does not. The record validates
the result the same way the page does, so a wrong value prints the same sentence.

``seed`` writes the first project from the TOML file when the store holds none. The web
process and the worker both do this at startup, so an operator rarely needs it. It exists
for a deployment that wants the record before either process starts.

:var ACTIONS: The actions the command accepts.
:var FORMATS: The output formats the command accepts.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sodbreak.cli.common import (
    EXIT_OK,
    EXIT_POLICY,
    EXIT_USAGE,
    add_global_arguments,
    cli_actor,
    settings_from_args,
)

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.models.project import ProjectConfig
    from sodbreak.projects.catalog import ProjectCatalog

__all__ = ["ACTIONS", "FORMATS", "add_arguments", "get_argparse", "run", "set_path"]

#: The actions the command accepts.
ACTIONS = (
    "list",
    "show",
    "create",
    "update",
    "enable",
    "disable",
    "seed",
    "grant",
    "revoke",
    "target-set",
    "target-remove",
    "target-disable",
    "target-enable",
    "model-set",
    "model-unset",
    "forge-access",
    "forge-check",
)

#: The output formats the command accepts.
FORMATS = ("text", "json")

#: How many words each action needs after the project id, and what they are.
_WORDS: dict[str, tuple[str, ...]] = {
    "grant": ("USER", "ROLE"),
    "revoke": ("USER",),
    "target-set": ("FILE",),
    "target-remove": ("TARGET",),
    "target-disable": ("TARGET",),
    "target-enable": ("TARGET",),
    "model-set": ("ROLE", "MODEL"),
    "model-unset": ("ROLE",),
}


def get_argparse(
    color: bool = False,
    prog: str = "sodbreak project",
) -> argparse.ArgumentParser:
    """Build the parser for the project command.

    :param color: Color the help output. `sphinx-argparse` relies on the ``False`` default.
    :param prog: The program name that the help output shows.
    :returns: The configured parser.
    """
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Manage the projects one deployment serves. A project is a record in the store "
            "holding its Jira site, its forge, its rules, its members, its model and budget "
            "overrides, and its disabled targets. One worker serves every enabled project."
        ),
        epilog=(
            "Change any field with --set path=value, such as --set jira.url=https://x "
            "--set rules.maturity=3. The value is JSON when it parses and text otherwise. "
            "Roles are watcher, actor, and owner. A target override is a markdown file in "
            "the shipped format, and it replaces the shipped target with the same id."
        ),
        color=color,
    )
    add_arguments(parser)
    return parser


def add_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Add the project command arguments to a parser.

    :param parser: The parser or subparser to extend.
    :returns: The same parser.
    """
    add_global_arguments(parser)
    parser.add_argument(
        "action",
        nargs="?",
        default="list",
        choices=list(ACTIONS),
        help=(
            "list prints every project. show prints one. create ID and update ID write one, "
            "with --name and --set. enable and disable turn one on and off. seed writes the "
            "first project from the TOML file. grant ID USER ROLE and revoke ID USER change "
            "the members. target-set ID FILE and target-remove ID TARGET manage overrides, "
            "and target-disable and target-enable hide or restore a shipped target. "
            "model-set ID ROLE MODEL and model-unset ID ROLE change the model overrides. "
            "forge-access ID says which credential reaches the repository, and forge-check "
            "ID proves it does, exiting 3 when it does not."
        ),
    )
    parser.add_argument(
        "project_id",
        nargs="?",
        default=None,
        metavar="ID",
        help="The project id. Every action but list and seed needs it.",
    )
    parser.add_argument(
        "words",
        nargs="*",
        default=[],
        metavar="WORD",
        help="The user and role, the file, the target id, or the role and model the action names.",
    )
    parser.add_argument(
        "--name",
        default=None,
        metavar="NAME",
        help="create and update only. What the pages call the project.",
    )
    parser.add_argument(
        "--set",
        dest="assignments",
        action="append",
        default=[],
        metavar="PATH=VALUE",
        help=(
            "create and update only. Set one field by its dotted path. Repeat the flag for "
            "several fields."
        ),
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        default="text",
        choices=list(FORMATS),
        help="text prints a table or a readable page. json prints the stored record.",
    )
    parser.set_defaults(handler=run)
    return parser


def run(args: argparse.Namespace) -> int:
    """Run the project command.

    :param args: The parsed arguments.
    :returns: A process exit code. 2 means a missing argument, an unknown project, a storage
        fault, or a refused write.
    """
    if args.action not in ("list", "seed") and not args.project_id:
        print(
            f"{args.action} needs a project id. Run sodbreak project list to see them.",
            file=sys.stderr,
        )
        return EXIT_USAGE
    wanted = _WORDS.get(args.action, ())
    if len(args.words) != len(wanted):
        shape = " ".join(wanted) or "nothing"
        print(f"{args.action} takes {shape} after the project id.", file=sys.stderr)
        return EXIT_USAGE

    from pydantic import ValidationError

    from sodbreak.projects.catalog import ProjectCatalog, ProjectError
    from sodbreak.storage import StorageError, record_store

    settings = settings_from_args(args)
    try:
        catalog = ProjectCatalog(records=record_store(settings), settings=settings)
        return _dispatch(args, catalog)
    except ProjectError as exc:
        print(f"project error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except ValidationError as exc:
        print(f"project error: {_validation_message(exc)}", file=sys.stderr)
        return EXIT_USAGE
    except ValueError as exc:
        print(f"project error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except StorageError as exc:
        print(f"storage error: {exc}", file=sys.stderr)
        print("Run sodbreak storage describe to check the table.", file=sys.stderr)
        return EXIT_USAGE


def _dispatch(args: argparse.Namespace, catalog: ProjectCatalog) -> int:
    """Run one action against the catalog.

    :param args: The parsed arguments.
    :param catalog: The project catalog.
    :raises ProjectError: The catalog refused.
    :returns: A process exit code.
    """
    from sodbreak.models.auth import Role
    from sodbreak.models.project import ProjectConfig

    by = cli_actor()
    if args.action == "list":
        return _print_projects(catalog.list(enabled_only=False), args.output_format)
    if args.action == "seed":
        config = catalog.seed_from_settings(by=by)
        print(f"the store holds project {config.id}.")
        return EXIT_OK
    if args.action == "show":
        return _print_project(catalog.require(args.project_id), catalog, args.output_format)
    if args.action == "create":
        data: dict[str, Any] = {"id": args.project_id}
        if args.name is not None:
            data["name"] = args.name
        for assignment in args.assignments:
            set_path(data, *_split(assignment))
        config = catalog.create(ProjectConfig.model_validate(data), by=by)
        print(f"created project {config.id}.")
        return _print_project(config, catalog, args.output_format)
    if args.action == "update":
        held = catalog.require(args.project_id)
        data = held.model_dump(mode="json")
        if args.name is not None:
            data["name"] = args.name
        for assignment in args.assignments:
            set_path(data, *_split(assignment))
        config = catalog.update(ProjectConfig.model_validate(data), by=by)
        print(f"updated project {config.id}.")
        return _print_project(config, catalog, args.output_format)
    if args.action in ("enable", "disable"):
        config = catalog.set_enabled(args.project_id, args.action == "enable", by=by)
        print(f"project {config.id} is {config.status}.")
        return EXIT_OK
    if args.action == "grant":
        user, role = args.words
        config = catalog.grant(args.project_id, user, Role(role), by=by)
        print(f"{user.lower()} is {role} of {config.id}.")
        return EXIT_OK
    if args.action == "revoke":
        config = catalog.revoke(args.project_id, args.words[0], by=by)
        print(f"{args.words[0].lower()} holds no role in {config.id}.")
        return EXIT_OK
    if args.action == "target-set":
        source = Path(args.words[0]).read_text(encoding="utf-8")
        override = catalog.set_target_override(args.project_id, source, by=by)
        print(f"project {args.project_id} overrides target {override.target_id}.")
        return EXIT_OK
    if args.action == "target-remove":
        if not catalog.remove_target_override(args.project_id, args.words[0], by=by):
            print(f"project {args.project_id} holds no override for {args.words[0]}.")
            return EXIT_USAGE
        print(f"project {args.project_id} no longer overrides {args.words[0]}.")
        return EXIT_OK
    if args.action in ("target-disable", "target-enable"):
        return _toggle_target(args, catalog, by=by)
    if args.action in ("forge-access", "forge-check"):
        return _forge(args, catalog)
    held = catalog.require(args.project_id)
    models = dict(held.models)
    if args.action == "model-set":
        role, model = args.words
        models[role] = model
    else:
        role = args.words[0]
        if role not in models:
            print(f"project {held.id} overrides no model for the {role} role.", file=sys.stderr)
            return EXIT_USAGE
        del models[role]
    config = catalog.update(held.model_copy(update={"models": models}), by=by)
    print(f"project {config.id} overrides {len(config.models)} model roles.")
    return EXIT_OK


def _forge(args: argparse.Namespace, catalog: ProjectCatalog) -> int:
    """Say which credential reaches the repository, and with ``forge-check`` prove it.

    :param args: The parsed arguments.
    :param catalog: The project catalog.
    :raises ProjectError: The catalog refused.
    :returns: ``EXIT_OK``, or ``EXIT_POLICY`` when the check found a credential that does
        not reach the repository.
    """
    from sodbreak.forges.access import ForgeAccess, probe_api, probe_git
    from sodbreak.forges.base import ForgeError
    from sodbreak.forges.workspace import GitError

    config = catalog.require(args.project_id)
    settings = catalog.settings_for(config)
    held = {secret.name for secret in catalog.secrets(config).names()}
    access = ForgeAccess.resolve(settings, held)
    if args.output_format == "json" and args.action == "forge-access":
        _dump(
            {
                "project": config.id,
                "transport": access.transport,
                "clone_url": access.clone_url,
                "git": {"credential": access.git_credential, "source": access.git_source},
                "api": {"credential": access.api_credential, "source": access.api_source},
                "warnings": list(access.warnings),
            }
        )
        return EXIT_OK
    print(f"{config.id}  forge access")
    print()
    print(f"git            over {access.transport} to {access.clone_url or '(no url)'}")
    print(f"               with the {access.git_credential} ({access.git_source})")
    print(f"pull requests  through the {config.forge.kind} API")
    print(f"               with the {access.api_credential} ({access.api_source})")
    for warning in access.warnings:
        print(f"cannot start   {warning}")
    if args.action == "forge-access":
        return EXIT_OK
    if access.warnings:
        return EXIT_POLICY
    print()
    failed = False
    try:
        sha = probe_git(settings)
    except (ForgeError, GitError) as exc:
        print(f"git            FAILED: {exc}")
        failed = True
    else:
        print(f"git            ok, {config.forge.default_branch} is at {sha[:12]}")
    if access.transport != "local":
        try:
            name = probe_api(settings)
        except ForgeError as exc:
            print(f"api            FAILED: {exc}")
            failed = True
        else:
            print(f"api            ok, reached {name}")
    return EXIT_POLICY if failed else EXIT_OK


def _toggle_target(args: argparse.Namespace, catalog: ProjectCatalog, *, by: str) -> int:
    """Hide or restore one shipped target for one project.

    :param args: The parsed arguments.
    :param catalog: The project catalog.
    :param by: Who asked.
    :raises ProjectError: The catalog refused.
    :returns: A process exit code.
    """
    held = catalog.require(args.project_id)
    target_id = args.words[0]
    disabled = [one for one in held.disabled_targets if one != target_id]
    if args.action == "target-disable":
        disabled.append(target_id)
    config = catalog.update(held.model_copy(update={"disabled_targets": sorted(disabled)}), by=by)
    verb = "disables" if args.action == "target-disable" else "no longer disables"
    print(f"project {config.id} {verb} target {target_id}.")
    return EXIT_OK


def set_path(data: dict[str, Any], path: str, value: str) -> None:
    """Write one value into a nested mapping by its dotted path.

    The value is parsed as JSON when it parses, so ``3`` becomes an integer and ``false`` a
    boolean, and kept as text otherwise, so a URL needs no quoting. A missing intermediate
    mapping is created.

    :param data: The mapping to change.
    :param path: The dotted path, such as ``jira.url``.
    :param value: The value as typed.
    :raises ValueError: The path is empty, or it runs through a value that is not a mapping.
    """
    parts = [part for part in path.split(".") if part]
    if not parts:
        raise ValueError("--set needs a field path before the equals sign")
    cursor = data
    for part in parts[:-1]:
        child = cursor.get(part)
        if child is None:
            child = cursor[part] = {}
        if not isinstance(child, dict):
            raise ValueError(f"{path} runs through {part}, which holds a value rather than a table")
        cursor = child
    try:
        cursor[parts[-1]] = json.loads(value)
    except json.JSONDecodeError:
        cursor[parts[-1]] = value


def _split(assignment: str) -> tuple[str, str]:
    """Split one ``path=value`` argument.

    :param assignment: The argument as typed.
    :raises ValueError: There is no equals sign.
    :returns: The path and the value.
    """
    path, separator, value = assignment.partition("=")
    if not separator:
        raise ValueError(f"--set takes PATH=VALUE, and {assignment!r} has no equals sign")
    return path.strip(), value


def _validation_message(exc: Any) -> str:
    """Render a pydantic validation error as one line per field.

    :param exc: The error.
    :returns: The message.
    """
    lines = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error.get("loc", ()))
        lines.append(f"{location or 'project'}: {error.get('msg', 'invalid')}")
    return "; ".join(lines)


def _print_projects(projects: list[ProjectConfig], output_format: str) -> int:
    """Print one row per project.

    :param projects: The projects, in id order.
    :param output_format: ``text`` or ``json``.
    :returns: A process exit code.
    """
    if output_format == "json":
        _dump([_public(config) for config in projects])
        return EXIT_OK
    if not projects:
        print("The store holds no project. Run sodbreak project seed to write the first one.")
        return EXIT_OK
    width = max(len("PROJECT"), *(len(config.id) for config in projects))
    print(f"{'PROJECT':<{width}}  STATUS    JIRA        REPOSITORY             MEMBERS")
    for config in projects:
        repo = f"{config.forge.org}/{config.forge.repo}" if config.forge.repo else "(none)"
        print(
            f"{config.id:<{width}}  {config.status:<8}  {config.jira.project_key or '(none)':<10}  "
            f"{repo:<21}  {len(config.acl)}"
        )
    print()
    print(f"{len(projects)} projects.")
    return EXIT_OK


def _print_project(config: ProjectConfig, catalog: ProjectCatalog, output_format: str) -> int:
    """Print one project in full.

    :param config: The project.
    :param catalog: The catalog, which supplies the override list.
    :param output_format: ``text`` or ``json``.
    :returns: A process exit code.
    """
    overrides = [override.target_id for override in catalog.target_overrides(config.id)]
    if output_format == "json":
        _dump({"project": _public(config), "target_overrides": overrides})
        return EXIT_OK
    print(f"{config.id}  ({config.title()})")
    print()
    print(f"status          {config.status}")
    print(f"jira            {config.jira.url or '(none)'} {config.jira.project_key}")
    print(f"epic            {config.jira.epic or '(none)'}")
    print(f"forge           {config.forge.kind} {config.forge.org}/{config.forge.repo}")
    print(f"maturity        {config.rules.maturity}, pass level {config.rules.pass_level}")
    print(f"can run         {'yes' if config.can_run() else 'no'}")
    print(f"updated         {config.updated_at or '(not recorded)'} by {config.updated_by or '-'}")
    print()
    print("Members")
    for user_id, role in sorted(config.acl.items()):
        print(f"  {user_id:<40} {role.value}")
    if not config.acl:
        print("  (none. A platform admin can still open it)")
    print()
    print("Model overrides")
    for role, model in sorted(config.models.items()):
        print(f"  {role:<20} {model}")
    if not config.models:
        print("  (none. The global [models] table applies)")
    print()
    print("Budget overrides")
    for key, value in sorted(config.budget.items()):
        print(f"  {key:<28} {value}")
    if not config.budget:
        print("  (none. The global [budget] table applies)")
    print()
    print(f"Target overrides  {', '.join(overrides) or '(none)'}")
    print(f"Disabled targets  {', '.join(config.disabled_targets) or '(none)'}")
    return EXIT_OK


def _public(config: ProjectConfig) -> dict[str, Any]:
    """Dump one project for printing.

    A project record holds no secret value, so the whole record prints. The method exists so
    that stays true in one place if a field ever changes that.

    :param config: The project.
    :returns: The JSON ready mapping.
    """
    return config.model_dump(mode="json")


def _dump(payload: Any) -> None:
    """Print one JSON document.

    :param payload: What to print.
    """
    json.dump(payload, sys.stdout, indent=2, sort_keys=True, default=str)
    print()
