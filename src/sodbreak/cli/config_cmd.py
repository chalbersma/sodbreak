"""The ``sodbreak config`` command.

The module is ``config_cmd`` rather than ``config`` so a reader does not confuse it with
:mod:`sodbreak.config`, which holds the settings themselves.

The command answers one question an operator asks constantly: which value is this process
actually using? Three sources supply a value, so reading the TOML file is not an answer.
"""

from __future__ import annotations

import argparse
import json
import sys

from sodbreak.cli.common import EXIT_OK, add_global_arguments, settings_from_args
from sodbreak.config import Settings


def get_argparse(
    color: bool = False,
    prog: str = "sodbreak config",
) -> argparse.ArgumentParser:
    """Build the parser for the config command.

    :param color: Color the help output. `sphinx-argparse` relies on the ``False`` default.
    :param prog: The program name that the help output shows.
    :returns: The configured parser.
    """
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Show the configuration this process resolved, with every secret masked. "
            "Three sources supply a value: a TOML file holds the defaults, the "
            "environment overrides the file, and a command line flag overrides both. "
            "So reading the TOML file does not tell you what a process is using."
        ),
        color=color,
    )
    add_arguments(parser)
    return parser


def add_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Add the config command arguments to a parser.

    The dispatcher in :mod:`sodbreak.cli.main` calls this against a subparser, so the
    arguments stay defined in one place.

    :param parser: The parser or subparser to extend.
    :returns: The same parser.
    """
    add_global_arguments(parser)
    parser.add_argument(
        "action",
        nargs="?",
        default="show",
        choices=["show", "paths"],
        help=(
            "show prints the resolved configuration. "
            "paths prints the TOML files that were searched, and whether each one exists."
        ),
    )
    parser.add_argument(
        "--format",
        default="json",
        choices=["json", "toml-keys"],
        help=(
            "json prints the whole resolved tree. "
            "toml-keys prints one dotted key per line, which greps well."
        ),
    )
    parser.set_defaults(handler=run)
    return parser


def _flatten(data: object, prefix: str = "") -> list[str]:
    """Render a nested mapping as dotted ``key = value`` lines.

    :param data: The value to render. A mapping recurses. Anything else renders directly.
    :param prefix: The dotted key prefix for this level.
    :returns: One line per leaf value, sorted by key.
    """
    if isinstance(data, dict):
        lines: list[str] = []
        for key, value in data.items():
            child = f"{prefix}.{key}" if prefix else str(key)
            lines.extend(_flatten(value, child))
        return sorted(lines)
    return [f"{prefix} = {json.dumps(data, default=str)}"]


def run(args: argparse.Namespace) -> int:
    """Run the config command.

    :param args: The parsed arguments.
    :returns: A process exit code.
    """
    settings: Settings = settings_from_args(args)

    if args.action == "paths":
        from sodbreak.config import default_config_paths

        paths = (args.config,) if args.config else default_config_paths()
        for path in paths:
            state = "found" if path.is_file() else "missing"
            print(f"{state:8} {path}")
        return EXIT_OK

    payload = settings.redacted()
    if args.format == "toml-keys":
        for line in _flatten(payload):
            print(line)
    else:
        json.dump(payload, sys.stdout, indent=2, sort_keys=True, default=str)
        print()
    return EXIT_OK
