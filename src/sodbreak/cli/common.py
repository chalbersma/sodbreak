"""Arguments and helpers that every sodbreak command shares.

A subcommand module calls :func:`add_global_arguments` so one flag means one thing
everywhere. It then calls :func:`settings_from_args` to turn the parsed arguments into a
:class:`~sodbreak.config.Settings` instance with the logging already installed.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from sodbreak.config import Settings, load_settings
from sodbreak.logging import configure_logging

#: Exit code for a run that finished its work.
EXIT_OK = 0

#: Exit code for a run that a configuration or input problem stopped.
EXIT_USAGE = 2

#: Exit code for a run that a policy decision stopped, such as a failing target.
EXIT_POLICY = 3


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
