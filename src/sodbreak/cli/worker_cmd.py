"""The ``sodbreak worker`` command.

The worker polls the Jira queue of every enabled project and runs one cycle per claimed
issue. It is the unattended half of the platform. ``sodbreak cycle run`` is the half a
person drives.

One process serves every project. The command builds a :class:`~sodbreak.worker.fleet.Worker`
over the project catalog, and the fleet builds one
:class:`~sodbreak.worker.runner.ProjectWorker` per project from that project's own settings,
so a project's model overrides, budget, targets, and secrets all reach its cycles. The
global ``--project`` flag pins the fleet to one project. The TOML ``[jira]`` and ``[forge]``
tables seed the first project when the store holds none, and the catalog is the truth after
that.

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
from sodbreak.forges.access import ForgeAccess
from sodbreak.jira.client import JiraClient, JiraError
from sodbreak.jira.feedback import FeedbackChannel
from sodbreak.jira.queue import WorkQueue, worker_id
from sodbreak.llm.registry import ModelRegistry
from sodbreak.projects.catalog import ProjectCatalog, ProjectError
from sodbreak.storage import StorageError, blob_store, record_store
from sodbreak.targets.loader import TargetFileError
from sodbreak.targets.registry import load_registry
from sodbreak.worker import ProjectWorker, UnitKind, Worker, WorkerStop, WorkUnit
from sodbreak.worker.dispatch import scrub_environment

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.act.protocol import ActExecutor
    from sodbreak.config import Settings
    from sodbreak.models.project import ProjectConfig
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
    unit = parser.add_argument_group(
        "one unit",
        "Run exactly one named unit of work and exit, which is what an ephemeral job does. "
        "Each flag needs --project, and the unit is claimed through the normal lease, so two "
        "jobs started for one unit leave one of them with nothing to do.",
    )
    unit.add_argument(
        "--issue",
        default=None,
        metavar="KEY",
        help="Claim and run this Jira issue, such as SOD-412.",
    )
    unit.add_argument(
        "--ask",
        default=None,
        metavar="ID",
        help="Claim and run this ask, by its id.",
    )
    unit.add_argument(
        "--score",
        default=None,
        metavar="TARGET",
        help="Claim and run this requested score, by its target id, or ALL for a sweep.",
    )
    unit.add_argument(
        "--groom",
        action="store_true",
        help="Run the framework groom for the project once, filing what fails.",
    )
    unit.add_argument(
        "--ephemeral",
        action="store_true",
        help=(
            "This process lives for one unit. On a clean exit it removes its own heartbeat, "
            "so the dashboard reads the dispatcher rather than a stopped job."
        ),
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
    try:
        library = load_registry(args.library if args.library is not None else settings.targets_root)
    except TargetFileError as exc:
        print(f"target library error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    test_models = args.models == TEST_MODELS
    records = record_store(settings)
    try:
        worker = _worker(args, settings, records, library, test_models=test_models)
    except (
        ForgeError,
        GitError,
        JiraError,
        ProjectError,
        SandboxUnavailableError,
        StorageError,
        UnreachableRolesError,
    ) as exc:
        print(f"worker setup error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if args.poll_seconds is not None:
        worker.poll_seconds = args.poll_seconds

    max_cycles = args.max_cycles if args.max_cycles is not None else settings.worker.max_cycles
    unit = _unit(args)
    try:
        if unit is not None:
            # One unit, one project, one exit. The fleet built the member, so the project is
            # the pinned one and the member carries its queues.
            member = worker.members[args.project]
            if args.ephemeral and settings.dispatch.scrub_environment:
                # Every client holds its credential by now. The Act agent runs in this pod
                # with the local sandbox, so what stays in the environment is what it reads.
                removed = scrub_environment()
                if removed:
                    print(
                        f"dropped {len(removed)} credentials from the environment", file=sys.stderr
                    )
            report = asyncio.run(member.run(unit=unit, ephemeral=args.ephemeral, jql=args.jql))
        else:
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


def _unit(args: argparse.Namespace) -> WorkUnit | None:
    """Read the one unit the flags name, or ``None`` for the polling loop.

    :param args: The parsed arguments.
    :raises ProjectError: A unit flag is given with no ``--project``, or two unit flags
        are given.
    :returns: The unit, or ``None``.
    """
    named = [
        (UnitKind.ISSUE, args.issue),
        (UnitKind.ASK, args.ask),
        (UnitKind.SCORE, args.score),
        (UnitKind.GROOM, "groom" if args.groom else None),
    ]
    chosen = [(kind, value) for kind, value in named if value]
    if not chosen:
        if args.ephemeral:
            raise ProjectError(
                "--ephemeral goes with one unit flag: --issue, --ask, --score, or --groom"
            )
        return None
    if len(chosen) > 1:
        raise ProjectError("name one unit: --issue, --ask, --score, or --groom, not several")
    if not args.project:
        raise ProjectError("a unit flag needs --project, because the unit belongs to one project")
    kind, value = chosen[0]
    return WorkUnit(kind=kind, id=str(value))


def _worker(
    args: argparse.Namespace,
    settings: Settings,
    records: RecordStore,
    library: TargetRegistry,
    *,
    test_models: bool,
) -> Worker:
    """Build the fleet, seed the catalog, and build one worker per project it can serve.

    The fleet builds its members on its first poll, and rebuilds them as the catalog
    changes. This builds them once here as well, so a project that cannot be served is a
    line on the terminal before the loop starts rather than a log entry a minute in. A
    fleet that ends up with nothing to serve is a configuration problem, and this refuses
    it, because a worker with no queue would otherwise sleep in a loop and look healthy.

    :param args: The parsed arguments.
    :param settings: The process settings.
    :param records: The record store.
    :param library: The shipped target library, which every project overlays.
    :param test_models: Every role answers with a test model.
    :raises ProjectError: No enabled project can be served, and the message says why.
    :raises SandboxUnavailableError: The Act sandbox image is absent from this host.
    :raises StorageError: The catalog cannot be read.
    :returns: The fleet, with its members built.
    """
    catalog = ProjectCatalog(records=records, settings=settings, library=library)
    if not args.project:
        # The TOML seeds the first project. A pinned run names a project that should
        # already exist, and seeding under the pinned id would invent one from a typo.
        catalog.seed_from_settings(by="worker")
    blobs = blob_store(settings)
    owner = args.owner or worker_id()
    root = args.root if args.root is not None else Path.cwd()

    def build(config: ProjectConfig, project_settings: Settings) -> ProjectWorker:
        return _project_worker(
            args,
            config,
            project_settings,
            catalog,
            records,
            blobs,
            owner=owner,
            root=root,
            test_models=test_models,
        )

    fleet = Worker.from_settings(
        settings,
        catalog=catalog,
        build=build,
        records=records,
        owner=owner,
        only=args.project or None,
    )
    # The order below is deliberate. A fleet with no project to poll is the first refusal,
    # because it needs no image and no credential to find out. The sandbox check comes next,
    # ahead of the build, because the build reaches Jira, a forge, and a git mirror.
    if not fleet.eligible():
        raise ProjectError(_nothing_to_serve(args, catalog, fleet))
    _refuse_absent_sandbox(args, settings, test_models=test_models)
    fleet.refresh()
    if not fleet.members:
        raise ProjectError(_nothing_to_serve(args, catalog, fleet))
    return fleet


def _nothing_to_serve(args: argparse.Namespace, catalog: ProjectCatalog, fleet: Worker) -> str:
    """Say why the fleet has no project to poll.

    :param args: The parsed arguments.
    :param catalog: The project catalog.
    :param fleet: The fleet, after its first refresh.
    :returns: One sentence an operator can act on.
    """
    if fleet.failures:
        return "; ".join(
            f"project {project_id} cannot be served: {reason}"
            for project_id, reason in sorted(fleet.failures.items())
        )
    if args.project:
        config = catalog.get(args.project)
        if config is None:
            return f"no project {args.project!r} exists. Run `sodbreak project list` to see them."
        if not config.enabled:
            return f"project {args.project} is disabled, so the worker has no queue to poll."
        return (
            f"project {args.project} names no Jira site, so the worker has no queue to poll. "
            "Set jira.url and jira.epic on it."
        )
    return (
        "the worker needs a Jira site, and no enabled project names one. Set jira.url and "
        "jira.epic on a project, or run one cycle with `sodbreak cycle run`."
    )


def _project_worker(
    args: argparse.Namespace,
    config: ProjectConfig,
    settings: Settings,
    catalog: ProjectCatalog,
    records: RecordStore,
    blobs: BlobStore,
    *,
    owner: str,
    root: Path,
    test_models: bool,
) -> ProjectWorker:
    """Build one project's worker and everything it runs on.

    Every collaborator reads the project's own settings, which the catalog derived from its
    record and its secrets. The target registry is the shipped library with the project's
    overrides laid over it. The Jira client, the workspace manager, and the forge all run on
    the host with the project's credentials, and none of them reaches the Act sandbox.

    :param args: The parsed arguments.
    :param config: The project.
    :param settings: The settings the project runs under.
    :param catalog: The project catalog, which supplies the target registry.
    :param records: The record store.
    :param blobs: The blob store.
    :param owner: This worker's id, shared by every project the fleet serves.
    :param root: The tree to score when there is no workspace.
    :param test_models: Every role answers with a test model.
    :raises ForgeError: ``forge.kind`` names no implementation, or its token is absent.
    :raises GitError: The mirror directory is unusable.
    :raises JiraError: The Jira credential is absent.
    :raises ProjectError: A target override no longer parses.
    :raises UnreachableRolesError: A configured role has no credential.
    :returns: The project worker.
    """
    if not args.no_git:
        # A deploy key beside an HTTPS URL, or on Bitbucket Cloud, fails at the first fetch
        # or the first push with a message that reads like a bad key. Refuse it here with
        # the sentence instead, so the fleet sets the project aside and the heartbeat says why.
        held = {secret.name for secret in catalog.secrets(config).names()}
        ForgeAccess.resolve(settings, held).require()
    client = JiraClient.from_settings(settings)
    registry = _registry(args, settings)
    return ProjectWorker.from_settings(
        settings,
        queue=WorkQueue.from_settings(settings, client=client, records=records, owner=owner),
        registry=registry,
        targets=catalog.registry_for(config),
        root=root,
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
