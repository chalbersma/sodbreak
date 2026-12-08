"""The ``sodbreak serve`` command.

The command runs the dashboard and the API. It uses the Werkzeug development server, which
is the right server for one developer and the wrong server for a cluster. A container runs
``gunicorn sodbreak.web.wsgi:application`` instead, and the help text says so.

``--check`` builds the application, prints its routes, and exits. That is what a deployment
runs to prove the image can import every blueprint before a pod starts serving.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import TYPE_CHECKING

from sodbreak.cli.common import (
    EXIT_OK,
    EXIT_USAGE,
    add_global_arguments,
    settings_from_args,
)
from sodbreak.storage import StorageError

if TYPE_CHECKING:  # pragma: no cover - the annotation needs it, the run does not
    from flask import Flask

__all__ = ["add_arguments", "get_argparse", "run"]


def get_argparse(
    color: bool = False,
    prog: str = "sodbreak serve",
) -> argparse.ArgumentParser:
    """Build the parser for the serve command.

    :param color: Color the help output. `sphinx-argparse` relies on the ``False`` default.
    :param prog: The program name that the help output shows.
    :returns: The configured parser.
    """
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Serve the dashboard and the JSON API. The dashboard shows the maturity bands, "
            "the cycles, the council transcripts, the work queue, and the question queue. "
            "The API serves the same reads, and it publishes an OpenAPI document at the "
            "api prefix. Every endpoint is a read. A person answers a question and decides "
            "a maturity change through the HTML forms."
        ),
        epilog=(
            "This command runs the Werkzeug development server, which serves one developer "
            "well and a cluster badly. Run gunicorn sodbreak.web.wsgi:application in a "
            "container instead. Pass --check to build the application and exit, which is "
            "how a deployment proves the image imports."
        ),
        color=color,
    )
    add_arguments(parser)
    return parser


def add_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Add the serve command arguments to a parser.

    :param parser: The parser or subparser to extend.
    :returns: The same parser.
    """
    add_global_arguments(parser)
    parser.add_argument(
        "--host",
        default=None,
        metavar="ADDRESS",
        help=(
            "Bind to this address. The configured value applies when this flag is absent, "
            "and it defaults to 127.0.0.1, which refuses a connection from another host."
        ),
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        metavar="PORT",
        help="Listen on this port. The configured value applies when this flag is absent.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help=(
            "Reload on a source change and show a traceback in the browser. "
            "Never pass this where anyone else can reach the port. The debugger runs code."
        ),
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help=(
            "Build the application, print every route as JSON, and exit. "
            "It serves nothing, so a deployment can run it as a readiness check."
        ),
    )
    parser.set_defaults(handler=run)
    return parser


def run(args: argparse.Namespace) -> int:
    """Run the serve command.

    :param args: The parsed arguments.
    :returns: A process exit code. 2 means the application could not start.
    """
    settings = settings_from_args(args)
    web = settings.web.model_copy(
        update={
            "host": args.host or settings.web.host,
            "port": args.port or settings.web.port,
            "debug": args.debug or settings.web.debug,
        }
    )
    settings = settings.model_copy(update={"web": web})

    from sodbreak.web.app import create_app

    try:
        app = create_app(settings)
    except StorageError as exc:
        print(f"storage error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    if args.check:
        json.dump(_routes(app), sys.stdout, indent=2)
        print()
        return EXIT_OK

    app.run(host=web.host, port=web.port, debug=web.debug)
    return EXIT_OK


def _routes(app: Flask) -> list[dict[str, object]]:
    """List every registered route.

    :param app: The built application.
    :returns: One entry per route, sorted by the rule text.
    """
    rules = sorted(app.url_map.iter_rules(), key=str)
    return [
        {
            "rule": str(rule),
            "endpoint": rule.endpoint,
            "methods": sorted((rule.methods or set()) - {"HEAD", "OPTIONS"}),
        }
        for rule in rules
    ]
