"""The ``sodbreak`` dispatcher.

One console script holds every command. :data:`SUBCOMMANDS` lists them, and each entry
names the module that owns one. A later phase adds its command by adding one entry here
and one module beside this file.

Each subcommand module exposes two functions.

``add_arguments(parser)``
    Adds that command's arguments to a parser the dispatcher built. It also calls
    ``parser.set_defaults(handler=...)`` so the dispatcher knows what to run.

``get_argparse(color=False, prog=...)``
    Builds a standalone parser for that command. `sphinx-argparse` reads this, so every
    command gets its own documentation page with its own help text.

The dispatcher imports every subcommand module when it builds the parser, because each
module owns its own arguments. So a subcommand module must keep its own imports cheap. A
heavy import, such as Flask or the harness, belongs inside the ``run`` function rather than
at the top of the module. That keeps ``sodbreak --help`` fast.

:var SUBCOMMANDS: The registered commands, in the order the help output lists them.
"""

from __future__ import annotations

import argparse
import importlib
import sys
from collections.abc import Sequence
from typing import NamedTuple

from sodbreak import __version__
from sodbreak.cli.common import EXIT_USAGE


class Subcommand(NamedTuple):
    """One registered command.

    :ivar name: The word a user types after ``sodbreak``.
    :ivar module: The module that owns the command, relative to :mod:`sodbreak.cli`.
    :ivar help: One line shown in the dispatcher help output.
    """

    name: str
    module: str
    help: str


#: Every command the dispatcher offers. A phase adds its entry here.
SUBCOMMANDS: tuple[Subcommand, ...] = (
    Subcommand(
        name="config",
        module="config_cmd",
        help="Show the configuration this process resolved, with every secret masked.",
    ),
    Subcommand(
        name="council",
        module="council_cmd",
        help="Score one target with a council, or sweep a grid of council shapes.",
    ),
    Subcommand(
        name="cycle",
        module="cycle_cmd",
        help="Run one cycle of the loop, read one back, or report its verdicts as SARIF.",
    ),
    Subcommand(
        name="dispatch",
        module="dispatch_cmd",
        help="Start one ephemeral worker Job per unit of outstanding work, once.",
    ),
    Subcommand(
        name="llm",
        module="llm_cmd",
        help="List the model backends sodbreak can reach, and check that a run can start.",
    ),
    Subcommand(
        name="project",
        module="project_cmd",
        help="List, create, and change the projects one deployment serves.",
    ),
    Subcommand(
        name="secret",
        module="secret_cmd",
        help="Set, list, and delete the encrypted secrets of one project.",
    ),
    Subcommand(
        name="serve",
        module="serve_cmd",
        help="Serve the dashboard and the JSON API.",
    ),
    Subcommand(
        name="storage",
        module="storage_cmd",
        help="Create or inspect the record table and the blob bucket.",
    ),
    Subcommand(
        name="targets",
        module="targets_cmd",
        help="List, show, or validate the markdown policy files councils score against.",
    ),
    Subcommand(
        name="user",
        module="user_cmd",
        help="Grant platform admins, disable accounts, and mint API tokens.",
    ),
    Subcommand(
        name="work",
        module="work_cmd",
        help="Read the Jira work queue, and start one held issue before its delay elapses.",
    ),
    Subcommand(
        name="worker",
        module="worker_cmd",
        help="Poll every enabled project's Jira queue and run one cycle per claimed issue.",
    ),
)


def _load(subcommand: Subcommand) -> object:
    """Import the module that owns one command.

    :param subcommand: The registry entry.
    :returns: The imported module.
    """
    return importlib.import_module(f"sodbreak.cli.{subcommand.module}")


def get_argparse(color: bool = False, prog: str = "sodbreak") -> argparse.ArgumentParser:
    """Build the dispatcher parser, with every subcommand attached.

    :param color: Color the help output. `sphinx-argparse` relies on the ``False`` default.
    :param prog: The program name that the help output shows.
    :returns: The configured parser.
    """
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "sodbreak runs a governed agent loop. Jira supplies work. A library of "
            "markdown policy files, called targets, says what good means. Councils of "
            "language models score the project against those targets, and the scores "
            "steer the next cycle. Run a subcommand with --help for its own options."
        ),
        epilog=(
            "Secrets come from the environment, which direnv populates from an "
            "uncommitted .envrc file. See .envrc.example for every variable sodbreak reads."
        ),
        color=color,
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"sodbreak {__version__}",
        help="Print the sodbreak version and exit.",
    )
    subparsers = parser.add_subparsers(
        dest="command",
        metavar="COMMAND",
        help="The command to run.",
    )
    for subcommand in SUBCOMMANDS:
        module = _load(subcommand)
        child = subparsers.add_parser(
            subcommand.name,
            help=subcommand.help,
            description=subcommand.help,
            color=color,
        )
        module.add_arguments(child)  # type: ignore[attr-defined]
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the dispatcher.

    :param argv: Arguments to parse. ``None`` reads :data:`sys.argv`.
    :returns: A process exit code.
    """
    parser = get_argparse(color=True)
    args = parser.parse_args(argv)

    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return EXIT_USAGE
    return int(handler(args))


if __name__ == "__main__":  # pragma: no cover - exercised through the console script
    sys.exit(main())
