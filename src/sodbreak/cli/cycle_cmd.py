"""The ``sodbreak cycle`` command.

Three actions. ``run`` runs one cycle. ``show`` prints one stored cycle. ``report`` renders
the verdicts of one cycle for a person or for another tool.

``report --format sarif`` is the one that closes the loop. The Act stage opens a pull
request, and both GitHub and Bitbucket read SARIF 2.1.0. So the council findings land in
the review a person was going to do anyway. See :mod:`sodbreak.sarif` for the mapping.

Two flags keep an unattended run safe, and they do different jobs.

``--dry-run``
    The cycle pushes nothing and opens no pull request. It still scores, plans, and writes
    every record, so a scratch repository exercises the whole loop.
``--models test``
    Every role answers with the pydantic-ai ``TestModel``. No key is needed and no socket
    opens. The numbers are meaningless, and the point is that every stage computes.

``--executor`` picks what the Act stage runs. ``auto`` reads the two flags above: a dry run
or a test model run gets the executor that calls no model, and anything else gets the
harness. ``none`` skips the Act stage, which suits a scoring only run.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from sodbreak.act import ACTOR_ROLE, ConversationStores, executor_for
from sodbreak.cli.common import (
    EXIT_OK,
    EXIT_POLICY,
    EXIT_USAGE,
    ProjectChoiceError,
    UnreachableRolesError,
    add_global_arguments,
    cli_actor,
    project_settings,
    refuse_unreachable_roles,
    settings_from_args,
)
from sodbreak.forges import ForgeError, GitError, WorkspaceManager, forge_for
from sodbreak.jira.client import JiraClient, JiraError
from sodbreak.jira.feedback import FeedbackChannel
from sodbreak.llm.registry import ModelRegistry
from sodbreak.loop.engine import CycleEngine
from sodbreak.loop.stages import scorecard_from, scoring_cycle_id
from sodbreak.models.council import Verdict
from sodbreak.models.cycle import AskKind, Cycle, Stage, StageRecord
from sodbreak.models.score import ComplianceStatus
from sodbreak.models.work import WorkItem
from sodbreak.sarif import sarif_log
from sodbreak.storage import blob_store, record_store
from sodbreak.storage.keys import cycle_key, stage_prefix, verdict_prefix
from sodbreak.storage.memory import MemoryBlobStore, MemoryRecordStore
from sodbreak.targets.loader import TargetFileError
from sodbreak.targets.registry import load_registry

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.act.protocol import ActExecutor
    from sodbreak.config import Settings
    from sodbreak.loop.engine import CycleResult
    from sodbreak.models.score import Scorecard
    from sodbreak.storage.base import BlobStore, RecordStore
    from sodbreak.targets.registry import TargetRegistry

__all__ = [
    "ACTIONS",
    "EXECUTORS",
    "FORMATS",
    "TEST_MODELS",
    "add_arguments",
    "get_argparse",
    "run",
]

#: The actions the command accepts.
ACTIONS = ("run", "show", "report", "say", "ask")

#: The output formats the command accepts. ``table`` is a spelling of ``text``.
FORMATS = ("text", "table", "json", "sarif")

#: What ``--executor`` accepts.
EXECUTORS = ("auto", "harness", "dry-run", "none")

#: The ``--models`` value that selects the pydantic-ai ``TestModel`` for every role.
TEST_MODELS = "test"


def get_argparse(
    color: bool = False,
    prog: str = "sodbreak cycle",
) -> argparse.ArgumentParser:
    """Build the parser for the cycle command.

    :param color: Color the help output. `sphinx-argparse` relies on the ``False`` default.
    :param prog: The program name that the help output shows.
    :returns: The configured parser.
    """
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Run one cycle of the loop, or read one back. A cycle runs Improve, then Plan, "
            "then Act, then Observe. Improve scores the project against every active "
            "target. The meta council turns that scorecard into one ordered plan. The Act "
            "stage runs the plan inside a sandboxed workspace and commits to a work "
            "branch. Observe scores again and decides whether to propose a maturity move."
        ),
        epilog=(
            "Pass --dry-run to push nothing and open no pull request. Pass --models test to "
            "answer every role with the pydantic-ai TestModel, which needs no API key and "
            "opens no socket. Both together run the whole loop against a scratch "
            "repository. report --format sarif writes the findings a forge can ingest."
        ),
        color=color,
    )
    add_arguments(parser)
    return parser


def add_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Add the cycle command arguments to a parser.

    :param parser: The parser or subparser to extend.
    :returns: The same parser.
    """
    add_global_arguments(parser)
    parser.add_argument(
        "action",
        nargs="?",
        default="run",
        choices=list(ACTIONS),
        help=(
            "run runs one cycle. show prints one stored cycle and its stage records. "
            "report renders the verdicts of one cycle as a table, as JSON, or as SARIF. "
            "say runs one more Act turn on a stored cycle, from what you tell it."
        ),
    )
    parser.add_argument(
        "--cycle",
        default=None,
        metavar="CYCLE_ID",
        help=(
            "The cycle to act on. show and report require it. run resumes that cycle from "
            "the stage it did not finish, which is what a restarted worker needs."
        ),
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        metavar="PATH",
        help=(
            "Score and work in this tree instead of the working directory. A workspace "
            "overrides it, because the cycle then works in the worktree git created."
        ),
    )
    parser.add_argument(
        "--library",
        type=Path,
        default=None,
        metavar="PATH",
        help="Load targets from this directory instead of the shipped library.",
    )
    run_group = parser.add_argument_group("run options", "Flags the run action reads.")
    run_group.add_argument(
        "--work-item",
        default=None,
        metavar="ISSUE_KEY",
        help=(
            "The Jira issue that supplies the work. A configured Jira site is read for the "
            "issue text. With no configured site the key stands alone, and --summary "
            "supplies the intent, which is how a local scratch run works."
        ),
    )
    run_group.add_argument(
        "--summary",
        default="",
        metavar="TEXT",
        help=(
            "The intent the meta council plans against, for a run with no Jira site. "
            "Without it the plan rests on the scorecard alone."
        ),
    )
    run_group.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Push nothing and open no pull request. The cycle still scores, plans, and "
            "records, so a scratch repository exercises the whole loop."
        ),
    )
    run_group.add_argument(
        "--executor",
        default="auto",
        choices=list(EXECUTORS),
        help=(
            "What the Act stage runs. auto reads --dry-run and --models. harness runs the "
            "pydantic-ai-harness agent in a sandbox. dry-run writes a note and calls no "
            "model. none skips the Act stage, for a scoring only run."
        ),
    )
    run_group.add_argument(
        "--no-git",
        action="store_true",
        help=(
            "Create no worktree and commit nothing. The cycle then reads --root directly. "
            "Use this to score a tree that is not a git repository."
        ),
    )
    run_group.add_argument(
        "--no-cache",
        action="store_true",
        help=(
            "Score every target afresh, even when the evidence hash matches the last "
            "verdict. A promotion already ignores a cached verdict."
        ),
    )
    run_group.add_argument(
        "--store",
        action="store_true",
        help=(
            "Write every record and every transcript to the configured stores. Without "
            "this flag the cycle keeps them in memory and prints the result."
        ),
    )
    run_group.add_argument(
        "--models",
        default=None,
        metavar="NAME",
        help=(
            "Pass test to answer every role with the pydantic-ai TestModel. That needs no "
            "API key and opens no socket. Leave this out to use the configured [models] "
            "table, which does call a provider and does cost money."
        ),
    )
    say_group = parser.add_argument_group(
        "say and ask options", "Flags the say and ask actions read."
    )
    say_group.add_argument(
        "--kind",
        default="turn",
        choices=[kind.value for kind in AskKind],
        help=(
            "ask only. What to ask the cycle for. turn runs another Act turn. pr finishes "
            "the work and delivers a pull request. report, tickets, and ops run an errand "
            "over the cycle's issue, narrowed to the message. rebase moves the branch onto "
            "the default branch. The worker runs it on its next poll."
        ),
    )
    say_group.add_argument(
        "--message",
        default="",
        metavar="TEXT",
        help=(
            "What to tell the Act run. The turn continues the conversation the last Act "
            "run saved, so the agent reads what it already wrote and what already failed. "
            "This replaces the built prompt, because the history carries the plan already. "
            "The turn runs under budget.turn_tokens, so a cycle that spent its whole token "
            "ceiling still answers, and the cycle keeps the status it already had."
        ),
    )
    report_group = parser.add_argument_group("report options", "Flags the report action reads.")
    report_group.add_argument(
        "--out",
        type=Path,
        default=None,
        metavar="PATH",
        help="Write the report to this path instead of standard output.",
    )
    report_group.add_argument(
        "--observe",
        action="store_true",
        help=(
            "Report the Observe verdicts rather than the Improve ones. Observe scores the "
            "project after the Act stage, so its verdicts describe the pull request."
        ),
    )
    report_group.add_argument(
        "--strict",
        action="store_true",
        help="Exit 3 when any target sits in outright failure. Use this to fail a CI job.",
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        default="text",
        choices=list(FORMATS),
        help=(
            "text and table print a readable page. json prints the models another tool "
            "reads. sarif prints a SARIF 2.1.0 document, and the report action alone "
            "accepts it."
        ),
    )
    parser.set_defaults(handler=run)
    return parser


def run(args: argparse.Namespace) -> int:
    """Run the cycle command.

    :param args: The parsed arguments.
    :returns: A process exit code. 2 means a bad argument or a missing cycle. 3 means a
        policy refusal, such as a failing target under ``--strict``.
    """
    if args.action in ("show", "report", "say", "ask") and not args.cycle:
        print(f"{args.action} needs --cycle with a cycle id.", file=sys.stderr)
        return EXIT_USAGE
    if args.action in ("say", "ask") and not args.message.strip():
        print(f"{args.action} needs --message with what to tell the run.", file=sys.stderr)
        return EXIT_USAGE
    if args.output_format == "sarif" and args.action != "report":
        print("--format sarif belongs to the report action.", file=sys.stderr)
        return EXIT_USAGE

    settings = settings_from_args(args)
    try:
        if args.action == "show":
            return _show(args, settings)
        if args.action == "report":
            return _report(args, settings)
        if args.action == "say":
            return _say(args, settings)
        if args.action == "ask":
            return _ask(args, settings)
        return _run_one(args, settings)
    except ProjectChoiceError as exc:
        # Every action opens the store and then asks the catalog which project it acts
        # on. The catalog is the truth once a project exists in it, so a command that ran
        # against the TOML alone would run against a project an owner may have changed.
        print(f"project error: {exc}", file=sys.stderr)
        return EXIT_USAGE


# --- run ---------------------------------------------------------------------------------


def _run_one(args: argparse.Namespace, settings: Settings) -> int:
    """Run one cycle and print what it produced.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :returns: A process exit code.
    """
    try:
        targets = load_registry(args.library if args.library is not None else settings.targets_root)
    except TargetFileError as exc:
        print(f"target library error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    test_models = args.models == TEST_MODELS
    records, blobs = _stores(args, settings)
    settings = project_settings(args, settings, records)
    try:
        engine = _engine(args, settings, targets, records, blobs, test_models=test_models)
    except (ForgeError, GitError, JiraError, UnreachableRolesError) as exc:
        print(f"cycle setup error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    cycle = engine.load_cycle(args.cycle) if args.cycle else None
    if args.cycle and cycle is None:
        print(f"no cycle {args.cycle!r} in the store.", file=sys.stderr)
        return EXIT_USAGE
    try:
        work_item = _work_item(args, settings, cycle)
    except JiraError as exc:
        print(f"work item error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    try:
        result = asyncio.run(engine.run(cycle=cycle, work_item=work_item, dry_run=args.dry_run))
    except (ForgeError, GitError, JiraError) as exc:
        # The setup above builds the clients and reaches nothing. A wrong credential or a
        # wrong product guess fails here, on the first request. So it prints one line and
        # exits 2, because a traceback would name requests rather than the setting.
        print(f"cycle error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    if args.output_format == "json":
        print(result.cycle.model_dump_json(indent=2))
    else:
        _print_cycle(result)
    return EXIT_OK


def _engine(
    args: argparse.Namespace,
    settings: Settings,
    targets: TargetRegistry,
    records: RecordStore,
    blobs: BlobStore,
    *,
    test_models: bool,
) -> CycleEngine:
    """Build the engine one command drives.

    ``run`` and ``say`` both need the whole engine, because a turn runs the Act stage and
    the Act stage commits, pushes, and opens a pull request.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :param targets: The loaded target library.
    :param records: The record store.
    :param blobs: The blob store.
    :param test_models: Every role answers with a test model.
    :raises ForgeError: The forge is configured wrongly.
    :raises GitError: The mirror or the worktree root is unusable.
    :raises JiraError: Jira is configured and the credential is absent.
    :raises UnreachableRolesError: A configured role has no credential.
    :returns: The engine.
    """
    registry = _registry(args, settings)
    return CycleEngine(
        settings=settings,
        registry=registry,
        targets=targets,
        root=args.root if args.root is not None else Path.cwd(),
        records=records,
        blobs=blobs,
        executor=_executor(args, settings, registry, records, blobs, test_models=test_models),
        git=None if args.no_git else WorkspaceManager.from_settings(settings),
        forge=None if args.dry_run else forge_for(settings),
        feedback=_feedback(args, settings, records),
        use_cache=not args.no_cache,
        test_models=test_models,
    )


def _stores(args: argparse.Namespace, settings: Settings) -> tuple[RecordStore, BlobStore]:
    """Build the stores one run writes to.

    A run with no ``--store`` still records. It records in memory, so the printed result
    and the report action work inside one process without touching a real table.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :returns: The record store and the blob store.
    """
    if args.store:
        return record_store(settings), blob_store(settings)
    return MemoryRecordStore(), MemoryBlobStore()


def _registry(args: argparse.Namespace, settings: Settings) -> ModelRegistry:
    """Build the role to model mapping.

    ``--models test`` answers every council role and the actor role with one ``TestModel``.
    The roles come from the configured shapes, so a mix the file names resolves without a
    matching ``[models]`` entry.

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

    The caller passes the registry the engine already holds. One run then builds one role
    table, so :func:`~sodbreak.cli.common.refuse_unreachable_roles` runs once.

    The two stores become the conversation store, so the run saves its message history and
    ``sodbreak cycle say`` can re-open it. A run with no ``--store`` saves to the memory
    stores, which one process can still read inside one command.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :param registry: The role to model mapping.
    :param records: Where the conversation records go.
    :param blobs: Where the conversation entries go.
    :param test_models: Every role answers with a test model.
    :returns: The executor, or None to skip the Act stage.
    """
    choice = args.executor
    if choice == "auto":
        choice = "dry-run" if args.dry_run or test_models else "harness"
    if choice == "none":
        return None
    return executor_for(
        settings,
        registry,
        dry_run=choice == "dry-run",
        deny_unanswered=False,
        conversations=ConversationStores(records, blobs),
    )


def _feedback(
    args: argparse.Namespace,
    settings: Settings,
    records: RecordStore,
) -> FeedbackChannel | None:
    """Build the question channel, when a Jira site is configured.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :param records: The record store that holds the question.
    :raises JiraError: The site is configured and the credential is absent.
    :returns: The channel, or None when no site is configured.
    """
    if not settings.jira.url:
        return None
    channel = FeedbackChannel.from_settings(
        settings, client=JiraClient.from_settings(settings), records=records
    )
    if args.dry_run:
        channel.comment_on_question = False
    return channel


def _work_item(
    args: argparse.Namespace,
    settings: Settings,
    cycle: Cycle | None,
) -> WorkItem | None:
    """Work out which issue supplies the work.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :param cycle: The cycle being resumed, when one is.
    :raises JiraError: Jira refused the lookup.
    :returns: The work item, or None when the cycle plans from the scorecard alone.
    """
    key = args.work_item or (None if cycle is None else cycle.work_item_key)
    if not key:
        return None
    if settings.jira.url:
        client = JiraClient.from_settings(settings)
        return client.work_item(client.get_issue(key))
    return WorkItem(key=key, summary=args.summary or f"Local run for {key}")


def _print_cycle(result: CycleResult) -> None:
    """Print one finished cycle as a readable page.

    :param result: What the cycle produced.
    """
    cycle = result.cycle
    print(f"cycle      {cycle.id}")
    print(f"project    {cycle.project_id} at maturity {cycle.maturity}")
    print(f"status     {cycle.status}")
    print(f"branch     {cycle.branch}")
    if cycle.dry_run:
        print("dry run    nothing was pushed, and no pull request was opened")
    print()
    _print_stages(cycle)
    card = result.state.observed or result.state.scorecard
    if card is not None:
        print()
        _print_scores(card)
    plan = result.state.plan
    if plan is not None:
        print()
        print(f"plan       {len(plan.steps)} steps")
        for step in plan.steps:
            print(f"  {step.id:<10} {step.intent}")
    if cycle.pull_request_url:
        print()
        print(f"pull req   {cycle.pull_request_url}")
    proposal = result.project.proposal
    if proposal is not None:
        print()
        print(
            f"proposal   {proposal.move} from {proposal.from_maturity} to "
            f"{proposal.to_maturity}, applied={proposal.applied}"
        )
        print(f"           {proposal.reason}")


def _print_stages(cycle: Cycle) -> None:
    """Print one line per stage record.

    :param cycle: The cycle to print.
    """
    print("STAGE    STATUS    REQ   USD      SUMMARY")
    for record in cycle.stages:
        print(
            f"{record.stage!s:<8} {record.status!s:<9} {record.usage.requests:>3}   "
            f"{record.usage.usd:<7.4f}  {record.summary}"
        )
        if record.error:
            print(f"         error: {record.error}")
        for name, key in sorted(record.blob_keys.items()):
            print(f"         {name}: {key}")


def _print_scores(card: Scorecard) -> None:
    """Print one scorecard as a table.

    :param card: The scorecard to print.
    """
    print("TARGET                              LEVEL  STATUS   DIRECTION  CACHED")
    for score in card.scores:
        print(
            f"{score.target_id:<35} {score.level:>5}  {score.status!s:<8} "
            f"{score.direction!s:<10} {'yes' if score.cached else 'no'}"
        )
    print()
    print(f"mean score {card.mean_score():.1f} across {len(card.scores)} targets")


# --- say ---------------------------------------------------------------------------------


def _say(args: argparse.Namespace, settings: Settings) -> int:
    """Run one more Act turn on a stored cycle, from what a person said.

    The turn reads the configured stores rather than the memory ones. A conversation needs
    the conversation the last run saved, and only the configured store holds it.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :returns: A process exit code.
    """
    try:
        targets = load_registry(args.library if args.library is not None else settings.targets_root)
    except TargetFileError as exc:
        print(f"target library error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    test_models = args.models == TEST_MODELS
    records, blobs = record_store(settings), blob_store(settings)
    settings = project_settings(args, settings, records)
    try:
        engine = _engine(args, settings, targets, records, blobs, test_models=test_models)
    except (ForgeError, GitError, JiraError, UnreachableRolesError) as exc:
        print(f"cycle setup error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if engine.executor is None:
        print("say needs an executor, so --executor none cannot run a turn.", file=sys.stderr)
        return EXIT_USAGE

    cycle = engine.load_cycle(args.cycle)
    if cycle is None:
        print(f"no cycle {args.cycle!r} in the store.", file=sys.stderr)
        return EXIT_USAGE
    try:
        work_item = _work_item(args, settings, cycle)
        result = asyncio.run(
            engine.continue_act(cycle, instruction=args.message, work_item=work_item)
        )
    except (ForgeError, GitError, JiraError) as exc:
        print(f"cycle error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    if args.output_format == "json":
        print(result.cycle.model_dump_json(indent=2))
    else:
        _print_cycle(result)
    return EXIT_OK


# --- ask ---------------------------------------------------------------------------------


def _ask(args: argparse.Namespace, settings: Settings) -> int:
    """Queue one ask on a stored cycle, for the worker to run.

    ``say`` runs a turn in this process. ``ask`` writes the same record the web form writes
    and leaves the run to the worker, which is the only process that can run an errand or a
    rebase, because it holds the Jira client and the mirror. The command prints the ask id,
    and the cycle page shows what came of it.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :returns: A process exit code. 2 means no such cycle, or an ask already waits.
    """
    from sodbreak.loop.continuations import ContinuationError
    from sodbreak.web.writer import StoreWriter

    records = record_store(settings)
    settings = project_settings(args, settings, records)
    writer = StoreWriter(records=records, project_id=settings.project.id)
    if _load(records, args.cycle, settings.project.id) is None:
        print(f"no cycle {args.cycle!r} in the store.", file=sys.stderr)
        return EXIT_USAGE
    try:
        ask = writer.say(args.cycle, args.message, by=cli_actor(), kind=AskKind(args.kind))
    except ContinuationError as exc:
        print(f"ask error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    print(f"{ask.kind} ask {ask.id} is queued on {ask.cycle_id}. The worker takes it next poll.")
    return EXIT_OK


# --- show --------------------------------------------------------------------------------


def _show(args: argparse.Namespace, settings: Settings) -> int:
    """Print one stored cycle.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :returns: A process exit code.
    """
    records = record_store(settings)
    settings = project_settings(args, settings, records)
    cycle = _load(records, args.cycle, settings.project.id)
    if cycle is None:
        print(f"no cycle {args.cycle!r} in the store.", file=sys.stderr)
        return EXIT_USAGE
    if args.output_format == "json":
        print(cycle.model_dump_json(indent=2))
        return EXIT_OK
    print(f"cycle      {cycle.id}")
    print(f"project    {cycle.project_id} at maturity {cycle.maturity}")
    print(f"status     {cycle.status}")
    print(f"branch     {cycle.branch}")
    print(f"work item  {cycle.work_item_key or '-'}")
    print(f"created    {cycle.created_at}")
    print(f"finished   {cycle.finished_at}")
    if cycle.pull_request_url:
        print(f"pull req   {cycle.pull_request_url}")
    print()
    _print_stages(cycle)
    return EXIT_OK


def _load(records: RecordStore, cycle_id: str, project_id: str) -> Cycle | None:
    """Read one cycle and its stage records.

    This repeats what :meth:`~sodbreak.loop.engine.CycleEngine.load_cycle` does, because
    ``show`` needs no engine and building one would need the target library and a model
    table it never reads. A cycle of another project reads as absent, as it does on every
    page, so one command cannot print work its project does not own.

    :param records: The record store.
    :param cycle_id: The cycle id.
    :param project_id: The project the command acts on.
    :returns: The cycle, or None when the store holds none for this project.
    """
    pk, sk = cycle_key(cycle_id)
    found = records.get(pk, sk)
    if found is None:
        return None
    cycle = Cycle.model_validate(found.data)
    if cycle.project_id != project_id:
        return None
    cycle.stages = [
        StageRecord.model_validate(record.data)
        for record in records.query(pk, sk_prefix=stage_prefix())
    ]
    return cycle


# --- report ------------------------------------------------------------------------------


def _report(args: argparse.Namespace, settings: Settings) -> int:
    """Render the verdicts of one cycle.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :returns: A process exit code. 3 means ``--strict`` found a blocking failure.
    """
    records = record_store(settings)
    settings = project_settings(args, settings, records)
    cycle = _load(records, args.cycle, settings.project.id)
    if cycle is None:
        print(f"no cycle {args.cycle!r} in the store.", file=sys.stderr)
        return EXIT_USAGE
    stage = Stage.OBSERVE if args.observe else Stage.IMPROVE
    verdicts = _verdicts(records, cycle.id, stage)
    if not verdicts:
        print(f"cycle {cycle.id} holds no {stage} verdict.", file=sys.stderr)
        return EXIT_USAGE

    card = scorecard_from(
        verdicts,
        cycle_id=cycle.id,
        project_id=cycle.project_id,
        maturity=cycle.maturity,
    )
    document = _render(args, settings, cycle, verdicts, card)
    if args.out is None:
        print(document, end="" if document.endswith("\n") else "\n")
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(document, encoding="utf-8")
        print(f"wrote {args.out}", file=sys.stderr)

    if args.strict and card.blocking_failures():
        return EXIT_POLICY
    return EXIT_OK


def _render(
    args: argparse.Namespace,
    settings: Settings,
    cycle: Cycle,
    verdicts: list[Verdict],
    card: Scorecard,
) -> str:
    """Build the report document in the requested format.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :param cycle: The cycle the verdicts came from.
    :param verdicts: The verdicts to report.
    :param card: The scorecard behind them.
    :returns: The document text.
    """
    if args.output_format == "json":
        return card.model_dump_json(indent=2)
    if args.output_format == "sarif":
        targets = load_registry(args.library if args.library is not None else settings.targets_root)
        return json.dumps(
            sarif_log(
                verdicts,
                targets=targets,
                pass_level=settings.project.pass_level,
                cycle_id=cycle.id,
                repository_uri=settings.forge.repo_url,
                revision=cycle.branch or "",
            ),
            indent=2,
        )
    return _table(settings, cycle, verdicts, card)


def _table(
    settings: Settings,
    cycle: Cycle,
    verdicts: list[Verdict],
    card: Scorecard,
) -> str:
    """Render the report as a readable table.

    :param settings: The resolved settings.
    :param cycle: The cycle the verdicts came from.
    :param verdicts: The verdicts to report.
    :param card: The scorecard behind them.
    :returns: The table text.
    """
    pass_level = settings.project.pass_level
    lines = [
        f"cycle      {cycle.id}",
        f"project    {cycle.project_id} at maturity {cycle.maturity}",
        f"quorum     {card.quorum(pass_level):.2f} at pass level {pass_level}",
        f"blocking   {len(card.blocking_failures())} targets in failure",
        "",
        "TARGET                              LEVEL  STATUS   CITATION",
    ]
    for verdict in verdicts:
        citation = verdict.citations[0].locator() if verdict.citations else "-"
        lines.append(
            f"{verdict.target_id:<35} {verdict.level:>5}  {verdict.status!s:<8} {citation}"
        )
    exempt = [verdict for verdict in verdicts if verdict.status is ComplianceStatus.EXEMPT]
    if exempt:
        lines += ["", "Exemptions"]
        lines += [
            f"  {verdict.target_id}: {verdict.exemption.reason}"
            for verdict in exempt
            if verdict.exemption is not None
        ]
    recommendations = [item for verdict in verdicts for item in verdict.recommendations]
    if recommendations:
        lines += ["", "Recommendations"]
        lines += [f"  - {item}" for item in recommendations]
    return "\n".join(lines)


def _verdicts(records: RecordStore, cycle_id: str, stage: Stage) -> list[Verdict]:
    """Read the verdicts one scoring stage wrote.

    Improve and Observe record under different cycle ids, because a council id carries the
    cycle id and both stages score the same targets. See
    :func:`~sodbreak.loop.stages.scoring_cycle_id`.

    :param records: The record store.
    :param cycle_id: The cycle id.
    :param stage: Which scoring stage to read.
    :returns: The verdicts, in target id order.
    """
    pk, _ = cycle_key(scoring_cycle_id(cycle_id, stage))
    return [
        Verdict.model_validate(record.data)
        for record in records.query(pk, sk_prefix=verdict_prefix())
    ]
