"""The ``sodbreak worker`` command.

The worker polls the Jira queue and runs one cycle per claimed issue. It is the unattended
half of the platform. ``sodbreak cycle run`` is the half a person drives.

Three flags bound an unattended run, and an operator should set at least one of them on a
first run. ``--max-cycles`` stops after a number of cycles. ``--max-polls`` stops after a
number of polls. ``--once`` drains the queue and stops on the first empty poll. Without any
of them the worker runs until a signal stops it, which is what a cluster wants.

The worker refuses an approval request rather than deferring it. A deferred request waits on
a person, and nobody is watching an unattended worker. See
:class:`~sodbreak.act.protocol.ActExecutor` and the ``deny_unanswered`` option.

Setup reads the Act sandbox image before the first poll. An absent image fails every Act
run, and it fails on the third stage, so a worker that starts anyway spends the Improve and
Plan budget to learn it. See :mod:`sodbreak.act.sandbox`.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from sodbreak.act import ACTOR_ROLE, ConversationStores, SandboxUnavailableError, executor_for
from sodbreak.act.sandbox import sandbox_problem
from sodbreak.cli.common import (
    EXIT_OK,
    EXIT_POLICY,
    EXIT_USAGE,
    UnreachableRolesError,
    add_global_arguments,
    refuse_unreachable_roles,
    settings_from_args,
)
from sodbreak.forges import ForgeError, GitError, WorkspaceManager, forge_for
from sodbreak.jira.client import JiraClient, JiraError
from sodbreak.jira.feedback import FeedbackChannel
from sodbreak.jira.queue import WorkQueue
from sodbreak.llm.registry import ModelRegistry
from sodbreak.storage import blob_store, record_store
from sodbreak.targets.loader import TargetFileError
from sodbreak.targets.registry import load_registry
from sodbreak.worker import Worker, WorkerStop

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.act.protocol import ActExecutor
    from sodbreak.config import Settings
    from sodbreak.storage.base import BlobStore, RecordStore
    from sodbreak.targets.registry import TargetRegistry
    from sodbreak.worker.runner import WorkerReport

__all__ = ["EXECUTORS", "TEST_MODELS", "add_arguments", "get_argparse", "run"]

#: What ``--executor`` accepts. See :mod:`sodbreak.cli.cycle_cmd` for the same list.
EXECUTORS = ("auto", "harness", "dry-run", "none")

#: The ``--models`` value that selects the pydantic-ai ``TestModel`` for every role.
TEST_MODELS = "test"


def get_argparse(
    color: bool = False,
    prog: str = "sodbreak worker",
) -> argparse.ArgumentParser:
    """Build the parser for the worker command.

    :param color: Color the help output. `sphinx-argparse` relies on the ``False`` default.
    :param prog: The program name that the help output shows.
    :returns: The configured parser.
    """
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Poll the Jira queue and run one cycle per claimed issue. The worker claims an "
            "issue with a lease, so two workers never work on one issue. It renews the "
            "lease while a cycle runs, because an Act run can outlive one lease period. A "
            "blocked cycle keeps its lease on purpose, and the lease expiry then acts as "
            "the retry delay."
        ),
        epilog=(
            "Bound a first run with --max-cycles, --max-polls, or --once. Add --dry-run to "
            "push nothing and open no pull request. Add --models test to answer every role "
            "with the pydantic-ai TestModel, which needs no API key. The exit code is 0 "
            "for a clean run, 2 for a configuration problem, and 3 when a cycle failed."
        ),
        color=color,
    )
    add_arguments(parser)
    return parser


def add_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Add the worker command arguments to a parser.

    :param parser: The parser or subparser to extend.
    :returns: The same parser.
    """
    add_global_arguments(parser)
    stop = parser.add_argument_group("stop conditions", "When the polling loop ends.")
    stop.add_argument(
        "--max-cycles",
        type=int,
        default=None,
        metavar="N",
        help=(
            "Stop after this many cycles. 0 means no limit. The configured "
            "worker.max_cycles value applies when this flag is absent."
        ),
    )
    stop.add_argument(
        "--max-polls",
        type=int,
        default=0,
        metavar="N",
        help="Stop after this many polls, whether they claimed work or not. 0 means no limit.",
    )
    stop.add_argument(
        "--once",
        action="store_true",
        help=(
            "Stop on the first poll that claims nothing, rather than waiting. Use this to "
            "drain the queue once from a scheduled job."
        ),
    )
    parser.add_argument(
        "--jql",
        default=None,
        metavar="QUERY",
        help="Poll this JQL query instead of the one composed from jira.epic.",
    )
    parser.add_argument(
        "--poll-seconds",
        type=float,
        default=None,
        metavar="SECONDS",
        help=(
            "Wait this long after a poll that claimed nothing. The configured "
            "worker.poll_seconds value applies when this flag is absent."
        ),
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        metavar="PATH",
        help=(
            "Score and work in this tree when no workspace exists. A cycle normally works "
            "in the worktree git created, so this applies with --no-git only."
        ),
    )
    parser.add_argument(
        "--library",
        type=Path,
        default=None,
        metavar="PATH",
        help="Load targets from this directory instead of the shipped library.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Push nothing and open no pull request. Every cycle still scores, plans, and "
            "records, and the queue still receives the outcome."
        ),
    )
    parser.add_argument(
        "--executor",
        default="auto",
        choices=list(EXECUTORS),
        help=(
            "What the Act stage runs. auto reads --dry-run and --models. harness runs the "
            "pydantic-ai-harness agent in a sandbox. dry-run writes a note and calls no "
            "model. none skips the Act stage."
        ),
    )
    parser.add_argument(
        "--no-git",
        action="store_true",
        help="Create no worktree and commit nothing. Every cycle then reads --root directly.",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Score every target afresh, even when the evidence hash matches the last verdict.",
    )
    parser.add_argument(
        "--models",
        default=None,
        metavar="NAME",
        help=(
            "Pass test to answer every role with the pydantic-ai TestModel. That needs no "
            "API key and opens no socket. Leave this out to use the configured [models] "
            "table, which does call a provider and does cost money."
        ),
    )
    parser.add_argument(
        "--owner",
        default="",
        metavar="ID",
        help=(
            "This worker's id, which the lease records. An empty value derives one from "
            "the host name and the process id."
        ),
    )
    parser.add_argument(
        "--skip-sandbox-check",
        action="store_true",
        help=(
            "Start even when the Act sandbox image is absent. The check reads the local "
            "daemon before the first poll, because an absent image fails every Act run "
            "after Improve and Plan have already spent their budget."
        ),
    )
    parser.set_defaults(handler=run)
    return parser


def run(args: argparse.Namespace) -> int:
    """Run the worker command.

    :param args: The parsed arguments.
    :returns: A process exit code. 2 means a configuration problem. 3 means at least one
        cycle failed, which a scheduled job should notice.
    """
    settings = settings_from_args(args)
    if not settings.jira.url:
        print(
            "the worker needs a Jira site. Set jira.url, or run one cycle with "
            "`sodbreak cycle run`.",
            file=sys.stderr,
        )
        return EXIT_USAGE

    try:
        targets = load_registry(args.library if args.library is not None else settings.targets_root)
    except TargetFileError as exc:
        print(f"target library error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    test_models = args.models == TEST_MODELS
    records = record_store(settings)
    try:
        worker = _worker(args, settings, records, targets, test_models=test_models)
    except (
        ForgeError,
        GitError,
        JiraError,
        SandboxUnavailableError,
        UnreachableRolesError,
    ) as exc:
        print(f"worker setup error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if args.poll_seconds is not None:
        worker.poll_seconds = args.poll_seconds

    max_cycles = args.max_cycles if args.max_cycles is not None else settings.worker.max_cycles
    try:
        report = asyncio.run(
            worker.run(
                max_cycles=max_cycles,
                max_polls=args.max_polls,
                stop_when_idle=args.once,
                jql=args.jql,
            )
        )
    except (ForgeError, GitError, JiraError) as exc:
        # The first poll reaches Jira, and a wrong credential or a wrong product guess fails
        # there rather than in the setup above. That is a configuration problem, so it prints
        # one line and exits 2. A traceback would name requests rather than the setting.
        print(f"worker error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    _print_report(report)
    if report.failed:
        return EXIT_POLICY
    return EXIT_OK


def _worker(
    args: argparse.Namespace,
    settings: Settings,
    records: RecordStore,
    targets: TargetRegistry,
    *,
    test_models: bool,
) -> Worker:
    """Build the worker and everything it runs on.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :param records: The record store.
    :param targets: The loaded target library.
    :param test_models: Every role answers with a test model.
    :raises ForgeError: ``forge.kind`` names no implementation, or its token is absent.
    :raises GitError: The mirror directory is unusable.
    :raises JiraError: The Jira credential is absent.
    :raises SandboxUnavailableError: The Act sandbox image is absent from this host.
    :returns: The worker.
    """
    _refuse_absent_sandbox(args, settings, test_models=test_models)
    client = JiraClient.from_settings(settings)
    registry = _registry(args, settings)
    blobs = blob_store(settings)
    return Worker.from_settings(
        settings,
        queue=WorkQueue.from_settings(settings, client=client, records=records, owner=args.owner),
        registry=registry,
        targets=targets,
        root=args.root if args.root is not None else Path.cwd(),
        records=records,
        blobs=blobs,
        executor=_executor(args, settings, registry, records, blobs, test_models=test_models),
        git=None if args.no_git else WorkspaceManager.from_settings(settings),
        forge=None if args.dry_run else forge_for(settings),
        feedback=FeedbackChannel.from_settings(settings, client=client, records=records),
        use_cache=not args.no_cache,
        test_models=test_models,
        dry_run=args.dry_run,
    )


def _registry(args: argparse.Namespace, settings: Settings) -> ModelRegistry:
    """Build the role to model mapping.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :returns: The registry.
    """
    if args.models != TEST_MODELS:
        registry = ModelRegistry.from_settings(settings)
        refuse_unreachable_roles(registry)
        return registry
    roles = {ACTOR_ROLE}
    for name in settings.council:
        roles.update(settings.council_shape(name).roles())
    return ModelRegistry.for_testing(sorted(roles))


def _executor_choice(args: argparse.Namespace, *, test_models: bool) -> str:
    """Resolve what the Act stage runs, before anything builds it.

    :func:`_refuse_absent_sandbox` and :func:`_executor` both read this. The sandbox check
    applies to the harness choice alone, so resolving the flags twice would let the check
    and the executor disagree about what is going to run.

    :param args: The parsed arguments.
    :param test_models: Every role answers with a test model.
    :returns: One of the ``EXECUTORS`` names, with ``auto`` already resolved.
    """
    if args.executor != "auto":
        return str(args.executor)
    return "dry-run" if args.dry_run or test_models else "harness"


def _refuse_absent_sandbox(
    args: argparse.Namespace, settings: Settings, *, test_models: bool
) -> None:
    """Refuse to start when the Act stage has no sandbox image to run in.

    The worker learns at boot rather than one cycle later. Act is the third stage, so a run
    that finds out for itself has already spent the Improve and Plan budget.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :param test_models: Every role answers with a test model.
    :raises SandboxUnavailableError: The sandbox cannot start, and the message says why.
    """
    if args.skip_sandbox_check or _executor_choice(args, test_models=test_models) != "harness":
        return
    problem = sandbox_problem(settings)
    if problem is not None:
        raise SandboxUnavailableError(problem)


def _executor(
    args: argparse.Namespace,
    settings: Settings,
    registry: ModelRegistry,
    records: RecordStore,
    blobs: BlobStore,
    *,
    test_models: bool,
) -> ActExecutor | None:
    """Pick what the Act stage runs.

    The worker always passes ``deny_unanswered``. A deferred approval request waits on a
    person, and nobody watches an unattended worker. A refusal shows up in the stage record
    instead, where the next cycle can read it.

    The two stores become the conversation store. An unattended run saves its history too,
    because the history is exactly what a person needs when they read a failed cycle in the
    morning and tell it what to fix.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :param registry: The role to model mapping.
    :param records: Where the conversation records go.
    :param blobs: Where the conversation entries go.
    :param test_models: Every role answers with a test model.
    :returns: The executor, or None to skip the Act stage.
    """
    choice = _executor_choice(args, test_models=test_models)
    if choice == "none":
        return None
    return executor_for(
        settings,
        registry,
        dry_run=choice == "dry-run",
        deny_unanswered=True,
        conversations=ConversationStores(records, blobs),
    )


def _print_report(report: WorkerReport) -> None:
    """Print what one worker run produced.

    :param report: The report the loop returned.
    """
    print(f"stopped on {report.stop}")
    print(f"polls      {report.polls}, of which {report.idle_polls} claimed nothing")
    print(f"cycles     {len(report.cycles)}")
    print(f"done       {report.done}")
    print(f"blocked    {report.blocked}")
    print(f"failed     {report.failed}")
    print(f"spend      {report.usd():.4f} usd")
    if report.cycles:
        print()
        print("CYCLE                      ITEM        STATUS   STAGES")
        for result in report.cycles:
            print(
                f"{result.cycle.id:<26} {result.cycle.work_item_key or '-':<11} "
                f"{result.cycle.status!s:<8} {result.stage_summary()}"
            )
    if report.stop is WorkerStop.INTERRUPT:
        print()
        print("An interrupt stopped the loop, so the counts above cover a partial run.")
