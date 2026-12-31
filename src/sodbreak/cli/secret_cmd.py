"""The ``sodbreak secret`` command.

A project secret is a value the project's runs need and nobody should read back: a Jira
token, a forge token, an API key for a tool the Act sandbox calls. The store holds it
encrypted with the platform key in ``SODBREAK_SECRETS_KEY``, and this command is the terminal
side of the secrets tab.

The value never travels as an argument. A command line lands in the shell history and in
the process table, so ``set`` reads the value from standard input, or from an environment
variable named with ``--from-env``, or prompts when standard input is a terminal.

``list`` prints names, kinds, and write times and never a value. ``rotate-key`` re-encrypts
every secret with the first key in ``SODBREAK_SECRETS_KEY`` after an operator put a new key at
the front, so the old key can then leave the variable.

:var ACTIONS: The actions the command accepts.
:var FORMATS: The output formats the command accepts.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from typing import TYPE_CHECKING, Any

from sodbreak.cli.common import (
    EXIT_OK,
    EXIT_USAGE,
    ProjectChoiceError,
    add_global_arguments,
    cli_actor,
    project_settings,
    settings_from_args,
)

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.models.project import ProjectSecret
    from sodbreak.projects.catalog import ProjectCatalog

__all__ = ["ACTIONS", "FORMATS", "add_arguments", "get_argparse", "run"]

#: The actions the command accepts.
ACTIONS = ("list", "set", "delete", "rotate-key", "new-key")

#: The output formats the command accepts.
FORMATS = ("text", "json")


def get_argparse(
    color: bool = False,
    prog: str = "sodbreak secret",
) -> argparse.ArgumentParser:
    """Build the parser for the secret command.

    :param color: Color the help output. `sphinx-argparse` relies on the ``False`` default.
    :param prog: The program name that the help output shows.
    :returns: The configured parser.
    """
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Set, list, and delete the secrets of one project. The store holds each value "
            "encrypted with the platform key in SODBREAK_SECRETS_KEY, and nothing reads a "
            "value back. A project's runs read them in place of the global credentials, and "
            "a secret marked for the sandbox reaches the Act container as an environment "
            "variable."
        ),
        epilog=(
            "set reads the value from standard input, from the variable --from-env names, "
            "or from a prompt at a terminal. It never takes the value as an argument, "
            "because an argument lands in the shell history. The project comes from the "
            "global --project flag, or from the catalog when it holds exactly one."
        ),
        color=color,
    )
    add_arguments(parser)
    return parser


def add_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Add the secret command arguments to a parser.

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
            "list prints the names and never a value. set NAME writes one. delete NAME "
            "removes one. rotate-key re-encrypts every secret with the first configured key. "
            "new-key prints a fresh platform key for SODBREAK_SECRETS_KEY and touches no store."
        ),
    )
    parser.add_argument(
        "name",
        nargs="?",
        default=None,
        metavar="NAME",
        help=(
            "The secret name, in environment variable shape. Six names replace a platform "
            "credential for this project: JIRA_USER, JIRA_TOKEN, GITHUB_TOKEN, "
            "BITBUCKET_TOKEN, FORGE_DEPLOY_KEY for git over SSH, and FORGE_KNOWN_HOSTS for a "
            "self hosted forge's SSH host keys."
        ),
    )
    parser.add_argument(
        "--from-env",
        default=None,
        metavar="VAR",
        help="set only. Read the value from this environment variable rather than stdin.",
    )
    parser.add_argument(
        "--kind",
        default="other",
        choices=["credential", "api_key", "other"],
        help="set only. What the secret is for. A page groups by it.",
    )
    parser.add_argument(
        "--expose-to-sandbox",
        action="store_true",
        help=(
            "set only. Hand the value to the Act container as an environment variable of the "
            "same name. Leave this off for a Jira or forge token, which runs on the host."
        ),
    )
    parser.add_argument(
        "--use",
        dest="uses",
        action="append",
        default=None,
        choices=["cycle", "ops", "planning"],
        help=(
            "set only, with --expose-to-sandbox. Which kinds of run may read the value in "
            "their sandbox. Repeat the flag for several. cycle is the Act stage, its repair "
            "pass, a turn, and a rebase. ops is an ops errand. planning is a report or "
            "tickets errand. No flag means every kind. An ops tool's key given --use ops "
            "alone never enters an Act cycle's container, so a pull request cannot carry it."
        ),
    )
    parser.add_argument(
        "--note",
        default="",
        metavar="TEXT",
        help="set only. One line saying what the value is for.",
    )
    parser.add_argument(
        "--all",
        dest="every_project",
        action="store_true",
        help="rotate-key only. Rotate every project rather than the one --project names.",
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        default="text",
        choices=list(FORMATS),
        help="text prints a table. json prints the stored records, with the ciphertext.",
    )
    parser.set_defaults(handler=run)
    return parser


def run(args: argparse.Namespace) -> int:
    """Run the secret command.

    :param args: The parsed arguments.
    :returns: A process exit code. 2 means a missing argument, no key, an unknown project,
        a storage fault, or a refused write.
    """
    if args.action in ("set", "delete") and not args.name:
        print(f"{args.action} needs a secret name, such as JIRA_TOKEN.", file=sys.stderr)
        return EXIT_USAGE

    from sodbreak.projects.catalog import ProjectCatalog, ProjectError
    from sodbreak.projects.secrets import SecretStoreError, generate_key
    from sodbreak.storage import StorageError, record_store

    if args.action == "new-key":
        # No store and no settings. An operator runs this before the first deployment, on a
        # machine that may hold neither.
        print(generate_key())
        return EXIT_OK

    settings = settings_from_args(args)
    try:
        records = record_store(settings)
        catalog = ProjectCatalog(records=records, settings=settings)
        if args.action == "rotate-key":
            return _rotate(args, catalog)
        project_id = project_settings(args, settings, records).project.id
        catalog.require(project_id)
        return _dispatch(args, catalog, project_id)
    except (ProjectChoiceError, ProjectError) as exc:
        print(f"project error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except SecretStoreError as exc:
        print(f"secret error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except ValueError as exc:
        print(f"secret error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except StorageError as exc:
        print(f"storage error: {exc}", file=sys.stderr)
        print("Run sodbreak storage describe to check the table.", file=sys.stderr)
        return EXIT_USAGE


def _dispatch(args: argparse.Namespace, catalog: ProjectCatalog, project_id: str) -> int:
    """Run one action against one project's secret store.

    :param args: The parsed arguments.
    :param catalog: The project catalog.
    :param project_id: The project.
    :raises SecretStoreError: The store refused.
    :returns: A process exit code.
    """
    from sodbreak.models.project import SecretKind

    store = catalog.secrets(project_id)
    if args.action == "list":
        return _print_secrets(
            project_id, store.names(), args.output_format, has_key=store.has_key()
        )
    if args.action == "delete":
        if not store.delete(args.name, by=cli_actor()):
            print(f"project {project_id} holds no secret {args.name}.", file=sys.stderr)
            return EXIT_USAGE
        print(f"project {project_id} no longer holds {args.name}.")
        return EXIT_OK
    if not store.has_key():
        print(
            "no platform key is configured, so no secret can be written. Set "
            "SODBREAK_SECRETS_KEY. `sodbreak config` prints whether it is set.",
            file=sys.stderr,
        )
        return EXIT_USAGE
    value = _read_value(args)
    secret = store.set(
        args.name,
        value,
        by=cli_actor(),
        kind=SecretKind(args.kind),
        expose_to_sandbox=args.expose_to_sandbox,
        note=args.note,
        uses=args.uses,
    )
    if secret.expose_to_sandbox:
        runs = ", ".join(use.value for use in secret.uses) or "every run"
        where = f"and reaches the sandbox of {runs}"
    else:
        where = "on the host alone"
    print(f"project {project_id} holds {secret.name} ({secret.kind.value}, {where}).")
    return EXIT_OK


def _read_value(args: argparse.Namespace) -> str:
    """Read the secret value without it ever being an argument.

    :param args: The parsed arguments.
    :raises ValueError: The named variable is unset, or the value is empty.
    :returns: The value, with one trailing newline removed.
    """
    if args.from_env:
        value = os.environ.get(args.from_env)
        if value is None:
            raise ValueError(f"the environment holds no {args.from_env}")
        return value
    prompt = f"value for {args.name}: "
    value = getpass.getpass(prompt) if sys.stdin.isatty() else sys.stdin.read()
    value = value.removesuffix("\n").removesuffix("\r")
    if not value:
        raise ValueError(f"{args.name} got an empty value. Pipe it on stdin or pass --from-env VAR")
    return value


def _rotate(args: argparse.Namespace, catalog: ProjectCatalog) -> int:
    """Re-encrypt the secrets of one project, or of every project.

    :param args: The parsed arguments.
    :param catalog: The project catalog.
    :raises SecretStoreError: A value no configured key decrypts.
    :raises ProjectChoiceError: No project is named and the catalog holds several.
    :returns: A process exit code.
    """
    if args.every_project:
        projects = [config.id for config in catalog.list(enabled_only=False)]
    else:
        projects = [project_settings(args, catalog.settings, catalog.records).project.id]
    total = 0
    for project_id in projects:
        count = catalog.secrets(project_id).rotate()
        total += count
        print(f"project {project_id}: {count} secrets re-encrypted.")
    print(f"{total} secrets now use the first configured key. Older keys can leave the variable.")
    return EXIT_OK


def _print_secrets(
    project_id: str,
    secrets: list[ProjectSecret],
    output_format: str,
    *,
    has_key: bool,
) -> int:
    """Print one row per secret, and never a value.

    :param project_id: The project.
    :param secrets: The secrets, in name order.
    :param output_format: ``text`` or ``json``.
    :param has_key: Whether this process could decrypt them, for the footer.
    :returns: A process exit code.
    """
    if output_format == "json":
        payload: Any = [
            secret.model_dump(mode="json", exclude={"ciphertext"}) for secret in secrets
        ]
        json.dump(payload, sys.stdout, indent=2, sort_keys=True, default=str)
        print()
        return EXIT_OK
    if not secrets:
        print(f"project {project_id} holds no secret.")
    else:
        width = max(len("NAME"), *(len(secret.name) for secret in secrets))
        print(f"{'NAME':<{width}}  KIND        SANDBOX                 UPDATED           BY")
        for secret in secrets:
            when = secret.updated_at.strftime("%Y-%m-%d %H:%M") if secret.updated_at else "-"
            if secret.expose_to_sandbox:
                reach = ",".join(use.value for use in secret.uses) or "every run"
            else:
                reach = "no"
            print(
                f"{secret.name:<{width}}  {secret.kind.value:<10}  "
                f"{reach:<22}  {when:<16}  {secret.set_by}"
            )
        print()
        print(f"{len(secrets)} secrets. Values never print.")
    if not has_key:
        print("SODBREAK_SECRETS_KEY is unset here, so this process can neither read nor write one.")
    return EXIT_OK
