"""The ``sodbreak storage`` command.

Three actions. ``init`` creates the record table and the blob bucket. ``describe`` reports
what exists. ``migrate`` stamps the configured project onto the work, question, turn, and
council records an older build wrote without one, so the project-bound pages show them. The
Helm chart runs ``init`` once as a hook Job, and the health endpoint calls the same code
``describe`` calls.

The command passes no endpoint URL. boto3 reads ``AWS_ENDPOINT_URL_DYNAMODB`` and
``AWS_ENDPOINT_URL_S3`` from the environment. So the same command reaches DynamoDB Local and
real AWS, and only the environment differs.
"""

from __future__ import annotations

import argparse
import json
import sys

from sodbreak.cli.common import (
    EXIT_OK,
    EXIT_USAGE,
    ProjectChoiceError,
    add_global_arguments,
    project_settings,
    settings_from_args,
)
from sodbreak.storage import StorageError, blob_store, record_store


def get_argparse(
    color: bool = False,
    prog: str = "sodbreak storage",
) -> argparse.ArgumentParser:
    """Build the parser for the storage command.

    :param color: Color the help output. `sphinx-argparse` relies on the ``False`` default.
    :param prog: The program name that the help output shows.
    :returns: The configured parser.
    """
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Create or inspect the two stores sodbreak writes to. The record store is one "
            "DynamoDB table holding projects, cycles, verdicts, ballots, and work items. "
            "The blob store is one bucket holding council transcripts, evidence packs, and "
            "diffs. Both actions are safe to repeat, so a deployment hook can run init on "
            "every upgrade."
        ),
        epilog=(
            "Point the command at a local stack by setting AWS_ENDPOINT_URL_DYNAMODB and "
            "AWS_ENDPOINT_URL_S3. The command itself needs no flag for that, which is why "
            "the same image runs locally and in the cloud."
        ),
        color=color,
    )
    add_arguments(parser)
    return parser


def add_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Add the storage command arguments to a parser.

    :param parser: The parser or subparser to extend.
    :returns: The same parser.
    """
    add_global_arguments(parser)
    parser.add_argument(
        "action",
        nargs="?",
        default="describe",
        choices=["init", "describe", "migrate"],
        help=(
            "init creates the table, the status index, and the bucket if any is absent. "
            "describe reports what exists, and it fails when a store is missing. migrate "
            "stamps the configured project (or --project) onto the records an older build "
            "wrote without one. It is safe to repeat."
        ),
    )
    parser.add_argument(
        "--backend",
        default=None,
        choices=["dynamo", "memory"],
        help=(
            "Override the configured backend. "
            "memory creates nothing and holds nothing between runs, so it is only useful "
            "for checking that the command itself works."
        ),
    )
    parser.add_argument(
        "--records-only",
        action="store_true",
        help="Act on the record store alone. Use this when the bucket is managed elsewhere.",
    )
    parser.add_argument(
        "--blobs-only",
        action="store_true",
        help="Act on the blob store alone. Use this when the table is managed elsewhere.",
    )
    parser.set_defaults(handler=run)
    return parser


def run(args: argparse.Namespace) -> int:
    """Run the storage command.

    :param args: The parsed arguments.
    :returns: A process exit code. 2 means a store was missing or AWS refused a call.
    """
    if args.records_only and args.blobs_only:
        print(
            "--records-only and --blobs-only exclude each other. Pass neither to act on both.",
            file=sys.stderr,
        )
        return EXIT_USAGE

    settings = settings_from_args(args)
    if args.backend:
        settings = settings.model_copy(
            update={"storage": settings.storage.model_copy(update={"backend": args.backend})}
        )

    want_records = not args.blobs_only
    want_blobs = not args.records_only
    report: dict[str, object] = {"action": args.action, "backend": settings.storage.backend}

    try:
        if args.action == "init":
            if want_records:
                report["records_created"] = record_store(settings).ensure()
            if want_blobs:
                report["blobs_created"] = blob_store(settings).ensure()
        elif args.action == "migrate":
            from sodbreak.storage.migrate import stamp_project

            records = record_store(settings)
            project_id = project_settings(args, settings, records).project.id
            report["project"] = project_id
            report.update(stamp_project(records, project_id).as_dict())
        else:
            if want_records:
                report["records"] = record_store(settings).describe()
            if want_blobs:
                report["blobs"] = blob_store(settings).describe()
    except StorageError as exc:
        print(f"storage error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except ProjectChoiceError as exc:
        print(f"project error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    json.dump(report, sys.stdout, indent=2, sort_keys=True, default=str)
    print()
    return EXIT_OK
