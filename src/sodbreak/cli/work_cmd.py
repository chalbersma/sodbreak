"""The ``sodbreak work`` command.

Three actions read and write the work queue. ``list`` prints a table. ``show`` prints one
issue in full. ``start`` drops the start delay on one issue.

``start`` is the action that earns its place. A new issue waits ``jira.start_delay_seconds``
after Jira created it, because a person often keeps editing an issue after writing it. A
cycle that starts at once plans against half an issue. This command says the writing is
finished, and the worker claims the issue on its next poll.

``list`` and ``show`` print the wait, so a person reads why nothing is running before
reaching for the override.

Note that ``sodbreak cycle run --work-item KEY`` never waits. It reads the issue straight
from Jira and takes no lease, so the delay does not apply to it.

:var ACTIONS: The actions the command accepts.
:var FORMATS: The output formats the command accepts.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from typing import TYPE_CHECKING

from sodbreak.cli.common import (
    EXIT_OK,
    EXIT_USAGE,
    add_global_arguments,
    settings_from_args,
)
from sodbreak.models.work import WorkItemStatus

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.models.work import WorkItem
    from sodbreak.web.writer import StoreWriter

#: The actions the command accepts.
ACTIONS = ("list", "show", "start")

#: The output formats the command accepts.
FORMATS = ("text", "json")


def get_argparse(
    color: bool = False,
    prog: str = "sodbreak work",
) -> argparse.ArgumentParser:
    """Build the parser for the work command.

    :param color: Color the help output. `sphinx-argparse` relies on the ``False`` default.
    :param prog: The program name that the help output shows.
    :returns: The configured parser.
    """
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Read the work queue, and start one held issue early. Jira supplies the work "
            "and the record store holds the claim. A new issue waits six hours by default, "
            "because a person often keeps editing an issue after writing it. The clock "
            "runs from the time Jira created the issue, so an edit does not extend the "
            "wait."
        ),
        epilog=(
            "start sets one flag and nothing else. It runs no cycle, and the worker claims "
            "the issue on its next poll. The flag never clears, which makes a repeated "
            "call safe. Set jira.start_delay_seconds to 0 to turn the wait off for every "
            "issue."
        ),
        color=color,
    )
    add_arguments(parser)
    return parser


def add_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Add the work command arguments to a parser.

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
            "list prints one row per issue. show prints one issue in full, including its "
            "lease and its cycles. start drops the start delay on one issue, so the worker "
            "takes it on the next poll."
        ),
    )
    parser.add_argument(
        "issue_key",
        nargs="?",
        default=None,
        metavar="ISSUE_KEY",
        help="The Jira issue key, such as SOD-412. show and start require this.",
    )
    parser.add_argument(
        "--status",
        default=None,
        choices=[status.value for status in WorkItemStatus],
        help="List the issues with this sodbreak status. A held issue reads queued.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=25,
        metavar="N",
        help="Stop after this many issues. The newest come first.",
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        default="text",
        choices=list(FORMATS),
        help=(
            "text prints a table or a readable page. json prints the stored models, which "
            "is the form another tool should read."
        ),
    )
    parser.set_defaults(handler=run)
    return parser


def run(args: argparse.Namespace) -> int:
    """Run the work command.

    The storage imports sit inside this function rather than at the top of the module. The
    dispatcher imports every command module to build its parser, so a top level boto3
    import would slow ``sodbreak --help``.

    :param args: The parsed arguments.
    :returns: A process exit code. 2 means a missing argument, an unknown issue, a storage
        fault, or a refused start.
    """
    if args.action in ("show", "start") and not args.issue_key:
        print(
            f"{args.action} needs an issue key. Run sodbreak work list to see them.",
            file=sys.stderr,
        )
        return EXIT_USAGE

    from sodbreak.storage import StorageError, blob_store, record_store
    from sodbreak.web.reader import StoreReader
    from sodbreak.web.writer import StoreWriter

    settings = settings_from_args(args)
    delay = settings.jira.start_delay_seconds
    try:
        records = record_store(settings)
        if args.action == "start":
            writer = StoreWriter(records=records, project_id=settings.project.id)
            return _start(writer, args.issue_key, delay)
        # The reader owns the status index query already, so the command reuses it rather
        # than writing a second copy. The blob store answers nothing a work item needs.
        reader = StoreReader.from_settings(settings, records=records, blobs=blob_store(settings))
        if args.action == "show":
            found = reader.work_item(args.issue_key)
            return _show(found, args.issue_key, delay, args.output_format)
        status = WorkItemStatus(args.status) if args.status else None
        items = reader.work_items(status=status, limit=args.limit)
    except StorageError as exc:
        print(f"storage error: {exc}", file=sys.stderr)
        print("Run sodbreak storage describe to check the table.", file=sys.stderr)
        return EXIT_USAGE
    return _list(items, delay, args.output_format)


def _start(writer: StoreWriter, issue_key: str, delay: int) -> int:
    """Drop the start delay on one issue.

    :param writer: The store writer.
    :param issue_key: The Jira issue key.
    :param delay: The configured wait, for the message this prints.
    :returns: A process exit code. 2 means the writer refused.
    """
    from sodbreak.web.writer import StartNowError

    try:
        item = writer.start_now(issue_key, by="cli")
    except StartNowError as exc:
        print(f"cannot start {issue_key}: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if delay <= 0:
        print("jira.start_delay_seconds reads 0, so this issue waited on nothing.")
    print(f"{item.key} no longer waits. The worker takes it on the next poll.")
    return EXIT_OK


def _list(items: list[WorkItem], delay: int, output_format: str) -> int:
    """Print one row per work item.

    :param items: The items, newest first.
    :param delay: The configured wait.
    :param output_format: ``text`` or ``json``.
    :returns: A process exit code. An empty result is not an error.
    """
    if output_format == "json":
        json.dump(
            [item.model_dump(mode="json") for item in items],
            sys.stdout,
            indent=2,
            sort_keys=True,
            default=str,
        )
        print()
        return EXIT_OK

    if not items:
        print("The queue holds no item with that status.")
        return EXIT_OK

    now = dt.datetime.now(tz=dt.UTC)
    key_width = max(len("ISSUE"), *(len(item.key) for item in items))
    status_width = max(len("STATUS"), *(len(item.status.value) for item in items))
    print(f"{'ISSUE':<{key_width}}  {'STATUS':<{status_width}}  {'HELD':<4}  SUMMARY")
    held_count = 0
    for item in items:
        held = item.is_held(now, delay)
        held_count += int(held)
        print(
            f"{item.key:<{key_width}}  {item.status.value:<{status_width}}  "
            f"{'yes' if held else 'no':<4}  {item.summary}"
        )
    print()
    print(f"{len(items)} items. {held_count} wait on the start delay.")
    return EXIT_OK


def _show(item: WorkItem | None, issue_key: str, delay: int, output_format: str) -> int:
    """Print one work item in full.

    :param item: The item, or ``None`` when the store holds none.
    :param issue_key: The key that was asked for, for the error message.
    :param delay: The configured wait.
    :param output_format: ``text`` or ``json``.
    :returns: A process exit code. 2 means the store holds no such item.
    """
    if item is None:
        print(f"no work item exists for {issue_key}", file=sys.stderr)
        return EXIT_USAGE

    if output_format == "json":
        json.dump(item.model_dump(mode="json"), sys.stdout, indent=2, sort_keys=True, default=str)
        print()
        return EXIT_OK

    now = dt.datetime.now(tz=dt.UTC)
    print(f"{item.key}  ({item.summary})")
    print()
    print(f"status        {item.status.value}")
    print(f"jira status   {item.jira_status or '(not recorded)'}")
    print(f"type          {item.issue_type or '(not recorded)'}")
    print(f"priority      {item.priority or '(not recorded)'}")
    print(f"labels        {', '.join(item.labels) or '(none)'}")
    print(f"url           {item.url or '(not recorded)'}")
    print(f"branch        {item.branch or '(none yet)'}")
    print(f"created       {item.jira_created_at or '(not recorded)'}")
    print(f"start delay   {_delay_line(item, now, delay)}")
    if item.lease:
        print(f"lease         {item.lease.owner} until {item.lease.expires_at}")
    else:
        print("lease         free")
    print(f"claimable     {'yes' if item.is_claimable(now) else 'no'}")
    print()
    print("Cycles")
    for cycle_id in item.recent_cycle_ids():
        print(f"  {cycle_id}")
    if not item.cycle_ids:
        print("  (none has run against this issue)")
    print()
    print("Description")
    print(item.description or "  (empty)")
    return EXIT_OK


def _delay_line(item: WorkItem, now: dt.datetime, delay: int) -> str:
    """Render the start delay in one line.

    :param item: The work item.
    :param now: The current time.
    :param delay: The configured wait.
    :returns: The line.
    """
    ends = item.held_until(delay)
    if item.is_held(now, delay) and ends is not None:
        seconds = (ends - now).total_seconds()
        return f"held until {ends} ({seconds / 3600:.1f} hours remain)"
    if item.skip_start_delay:
        return "a person already started this issue"
    if delay <= 0:
        return "off. jira.start_delay_seconds reads 0"
    if item.jira_created_at is None:
        return "nothing holds this issue. Jira recorded no create time"
    return f"elapsed at {ends}"
