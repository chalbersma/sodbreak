"""The ``sodbreak council`` command.

Two actions. ``run`` scores one target with one council. ``sweep`` runs a grid of council
shapes against the labeled golden set and prints the comparison table.

``sweep`` is the action this project exists for. The right member count, the right model
mix, and the right discussion depth are all unknown. A sweep against labeled cases turns
that question into a table a person can read, because every column scores against an answer
a person wrote rather than against another council.

``--models test`` answers every role with the pydantic-ai ``TestModel``. It needs no API key
and it opens no socket, so both actions run in CI as a smoke test. Under ``TestModel`` the
numbers are meaningless. The point of the smoke run is that every column computes.

The review gate guards the result file. While any golden case carries ``reviewed: false``
the sweep prints its table with a banner and ``--out`` refuses to write. One model's judgment
must not quietly become the benchmark. ``--allow-unreviewed`` waives the gate for a local
experiment.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import ValidationError
from pydantic_ai.usage import UsageLimits

from sodbreak.cli.common import (
    EXIT_OK,
    EXIT_POLICY,
    EXIT_USAGE,
    UnreachableRolesError,
    add_global_arguments,
    refuse_unreachable_roles,
    settings_from_args,
)
from sodbreak.config import Aggregator, ElectionStrategy
from sodbreak.councils.assessment import Assessor
from sodbreak.councils.sweep import ReviewGateError, Sweep, SweepResult, shape_grid
from sodbreak.golden import GoldenFileError, GoldenSet, load_golden_set
from sodbreak.llm.registry import ModelRegistry
from sodbreak.loop.budget import council_limits
from sodbreak.models.score import ComplianceStatus
from sodbreak.storage import blob_store, record_store
from sodbreak.targets.loader import TargetFileError
from sodbreak.targets.registry import UnknownTargetError, load_registry

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.config import Settings
    from sodbreak.councils.assessment import AssessmentResult
    from sodbreak.councils.sweep import ShapeSpec
    from sodbreak.targets.registry import TargetRegistry

__all__ = ["ACTIONS", "FORMATS", "TEST_MODELS", "add_arguments", "get_argparse", "run"]

#: The actions the command accepts.
ACTIONS = ("run", "sweep")

#: The output formats the command accepts.
FORMATS = ("text", "json")

#: The ``--models`` value that selects the pydantic-ai ``TestModel`` for every role.
TEST_MODELS = "test"


def get_argparse(
    color: bool = False,
    prog: str = "sodbreak council",
) -> argparse.ArgumentParser:
    """Build the parser for the council command.

    :param color: Color the help output. `sphinx-argparse` relies on the ``False`` default.
    :param prog: The program name that the help output shows.
    :returns: The configured parser.
    """
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Run councils of language models against the target library. A council scores "
            "one target. Each member reads one evidence pack, writes one ballot alone, then "
            "reads the other ballots with the author names removed. The members elect a "
            "president, and the president writes the rationale. The recorded level is the "
            "median of the final ballots, and the president's own level sits beside it."
        ),
        epilog=(
            "Pass --models test to answer every role with the pydantic-ai TestModel. That "
            "needs no API key and opens no socket, so it is the right smoke test for CI. "
            "The sweep writes no result file while any golden case carries reviewed: false."
        ),
        color=color,
    )
    add_arguments(parser)
    return parser


def add_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Add the council command arguments to a parser.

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
            "run scores one target with one council. sweep runs a grid of shapes against "
            "the labeled golden set and prints the comparison table."
        ),
    )
    parser.add_argument(
        "--target",
        default=None,
        metavar="TARGET_ID",
        help="The target to score. run requires this. sweep reads the target from each case.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        metavar="PATH",
        help=(
            "Gather evidence from this tree instead of the working directory. "
            "run reads it. sweep writes each case tree to a temporary directory instead."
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
        "--shape",
        default="default",
        metavar="NAME",
        help=(
            "The council shape to start from, as a key under [council] in the "
            "configuration. The flags below override one axis of it at a time."
        ),
    )
    shape_group = parser.add_argument_group(
        "shape options",
        (
            "Override one axis of the configured shape. run accepts one value per axis. "
            "sweep accepts a comma separated list and runs every combination."
        ),
    )
    shape_group.add_argument(
        "--members",
        type=_int_list,
        default=None,
        metavar="N[,N...]",
        help=(
            "How many members the council holds. A one member council holds no discussion, "
            "so the control member turns off for that shape alone."
        ),
    )
    shape_group.add_argument(
        "--rounds",
        type=_int_list,
        default=None,
        metavar="N[,N...]",
        help=(
            "How many rounds the council runs. Round one is independent. A later round "
            "lets a member read the other ballots and revise its level with a reason."
        ),
    )
    shape_group.add_argument(
        "--election",
        type=_election_list,
        default=None,
        metavar="NAME[,NAME...]",
        help=(
            "How the council picks the president that writes the rationale. One of: "
            f"{', '.join(str(item) for item in ElectionStrategy)}."
        ),
    )
    shape_group.add_argument(
        "--aggregator",
        type=_aggregator_list,
        default=None,
        metavar="NAME[,NAME...]",
        help=(
            "Which number the verdict records as its level. median takes the median of the "
            "final ballots. president takes the president's own level. The other number is "
            "recorded either way, so neither choice loses data."
        ),
    )
    shape_group.add_argument(
        "--mix",
        type=_role_list,
        action="append",
        default=None,
        metavar="ROLE[,ROLE...]",
        help=(
            "The role names from the [models] table, as one comma separated mix. The list "
            "cycles to fill the member count. Repeat the flag to sweep several mixes."
        ),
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
    run_group = parser.add_argument_group("run options", "Flags the run action reads.")
    run_group.add_argument(
        "--no-cache",
        action="store_true",
        help=(
            "Run the council even when the evidence hash matches the last verdict. "
            "A sweep always does this, because a cached verdict rests on no fresh judgment."
        ),
    )
    run_group.add_argument(
        "--store",
        action="store_true",
        help=(
            "Write the run record, every ballot, the verdict, the transcript, and the "
            "evidence pack to the configured stores. Without this flag the run keeps "
            "everything in memory and prints it."
        ),
    )
    run_group.add_argument(
        "--strict",
        action="store_true",
        help="Exit 3 when the verdict is not a pass. Use this to fail a CI job on a target.",
    )
    sweep_group = parser.add_argument_group("sweep options", "Flags the sweep action reads.")
    sweep_group.add_argument(
        "--golden",
        type=Path,
        default=None,
        metavar="PATH",
        help="Load the labeled cases from this directory instead of the configured one.",
    )
    sweep_group.add_argument(
        "--case",
        action="append",
        default=None,
        metavar="CASE_ID",
        help="Run this case only. Repeat the flag to run several of them.",
    )
    sweep_group.add_argument(
        "--repeats",
        type=int,
        default=1,
        metavar="N",
        help=(
            "Run each case this many times under each shape. Above one this measures the "
            "council's own noise. A shape whose repeats vary as much as two shapes differ "
            "cannot be ranked against another shape."
        ),
    )
    sweep_group.add_argument(
        "--out",
        type=Path,
        default=None,
        metavar="PATH",
        help=(
            "Write the full result as JSON to this path. The review gate refuses while any "
            "case carries reviewed: false."
        ),
    )
    sweep_group.add_argument(
        "--allow-unreviewed",
        action="store_true",
        help=(
            "Waive the review gate and write a result that rests on unreviewed labels. "
            "The file records that it is unreviewed. Use this for a local experiment only."
        ),
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        default="text",
        choices=list(FORMATS),
        help="text prints a readable page or table. json prints the models another tool reads.",
    )
    parser.set_defaults(handler=run)
    return parser


def run(args: argparse.Namespace) -> int:
    """Run the council command.

    :param args: The parsed arguments.
    :returns: A process exit code. 2 means a bad argument or a bad library. 3 means a
        policy refusal, such as a failing target under ``--strict`` or a closed review gate.
    """
    if args.action == "run" and not args.target:
        print(
            "run needs a target id. Run sodbreak targets list to see them.",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if args.repeats < 1:
        print("--repeats needs at least 1.", file=sys.stderr)
        return EXIT_USAGE

    settings = settings_from_args(args)
    try:
        targets = _load_targets(args, settings)
        specs = _specs(args, settings)
    except (TargetFileError, ValueError, KeyError) as exc:
        print(f"council error: {_message(exc)}", file=sys.stderr)
        return EXIT_USAGE

    try:
        if args.action == "sweep":
            return _sweep(args, settings, targets, specs)
        return _run_one(args, settings, targets, specs[0])
    except UnreachableRolesError as exc:
        # The gate fires before the first model call, so nothing has been spent here.
        print(f"council error: {exc}", file=sys.stderr)
        return EXIT_USAGE


def _run_one(
    args: argparse.Namespace,
    settings: Settings,
    targets: TargetRegistry,
    spec: ShapeSpec,
) -> int:
    """Score one target with one council.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :param targets: The loaded target library.
    :param spec: The shape to run.
    :returns: A process exit code.
    """
    try:
        target = targets.get(args.target)
    except UnknownTargetError as exc:
        print(f"unknown target: {exc.args[0]}", file=sys.stderr)
        return EXIT_USAGE

    registry = _registry(args, settings, [spec])
    records = record_store(settings) if args.store else None
    blobs = blob_store(settings) if args.store else None
    assessor = Assessor(
        shape=spec.shape,
        registry=registry,
        records=records,
        blobs=blobs,
        project_id=settings.project.id,
        shape_name=args.shape,
        pass_level=settings.project.pass_level,
        use_cache=not args.no_cache,
        usage_limits=_limits(settings, args),
    )
    root = args.root if args.root is not None else Path.cwd()
    result = asyncio.run(assessor.assess(target, root))

    if args.output_format == "json":
        print(result.verdict.model_dump_json(indent=2))
    else:
        _print_run(result, spec, root)

    if args.strict and result.verdict.status is not ComplianceStatus.PASS:
        return EXIT_POLICY
    return EXIT_OK


def _print_run(result: AssessmentResult, spec: ShapeSpec, root: Path) -> int:
    """Print one council run as a readable page.

    :param result: What the assessor produced.
    :param spec: The shape that ran.
    :param root: The tree the evidence came from.
    :returns: Always :data:`~sodbreak.cli.common.EXIT_OK`.
    """
    verdict = result.verdict
    print(f"target     {verdict.target_id}")
    print(f"shape      {spec.name}")
    print(f"root       {root}")
    print(f"evidence   {len(result.pack.files)} files, digest {result.pack.digest()[:12]}")
    if verdict.cached:
        print()
        print("This verdict came from the cache. No council ran, and no model was called.")
        print("Pass --no-cache to force a fresh judgment.")
    outcome = result.outcome
    if outcome is not None:
        print()
        print("ROUND  MEMBER  ROLE                  LEVEL  CONF   DIR     REVISED")
        for ballot in outcome.ballots:
            revised = "-" if ballot.revised_from is None else str(ballot.revised_from)
            control = " (control)" if ballot.is_control else ""
            print(
                f"{ballot.round:>5}  {ballot.member_id:<6}  {ballot.role:<20}  "
                f"{ballot.level:>5}  {ballot.confidence:>4.2f}  "
                f"{ballot.direction!s:<6}  {revised}{control}"
            )
        if outcome.election is not None:
            print()
            print(f"president  {outcome.election.president_id} by {outcome.election.strategy}")
            print(f"           {outcome.election.reason}")
        for failure in outcome.failures:
            print(f"FAILED     {failure}")
    print()
    print(f"level      {verdict.level} of 5, score {verdict.council_score}")
    print(f"status     {verdict.status}")
    print(f"direction  {verdict.direction}")
    print(f"spread     {verdict.spread_r1:.3f} in round one, {verdict.spread_final:.3f} final")
    if verdict.control_delta is not None:
        print(f"control    {verdict.control_delta:+.1f} levels from the final level")
    if verdict.reason:
        print()
        print(verdict.reason)
    if verdict.recommendations:
        print()
        print("Recommendations")
        for item in verdict.recommendations:
            print(f"  - {item}")
    if verdict.citations:
        print()
        print("Citations")
        for citation in verdict.citations:
            print(f"  {citation.locator()}  {citation.quote}")
    if verdict.dissents:
        print()
        print("Dissents")
        for dissent in verdict.dissents:
            print(f"  {dissent.member_id} at level {dissent.level}: {dissent.reason}")
    print()
    print(f"usage      {verdict.usage.requests} requests, {verdict.usage.usd:.4f} usd")
    if result.transcript_key:
        print(f"transcript {result.transcript_key}")
        print(f"evidence   {result.evidence_key}")
    return EXIT_OK


def _sweep(
    args: argparse.Namespace,
    settings: Settings,
    targets: TargetRegistry,
    specs: list[ShapeSpec],
) -> int:
    """Run the grid against the golden set.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :param targets: The loaded target library.
    :param specs: The grid to run.
    :returns: A process exit code. 3 means the review gate refused the result file.
    """
    root = args.golden if args.golden is not None else settings.golden.root
    try:
        golden = load_golden_set(root)
    except GoldenFileError as exc:
        print(f"golden set error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if args.case:
        try:
            golden = GoldenSet([golden.get(case_id) for case_id in args.case])
        except KeyError as exc:
            print(f"unknown case: {_message(exc)}", file=sys.stderr)
            return EXIT_USAGE

    sweep = Sweep(
        golden=golden,
        targets=targets,
        registry=_registry(args, settings, specs),
        pass_level=settings.project.pass_level,
        repeats=args.repeats,
        usage_limits=_limits(settings, args),
        require_reviewed=settings.golden.require_reviewed and not args.allow_unreviewed,
    )
    result = asyncio.run(sweep.run(specs))

    if args.output_format == "json":
        print(result.to_json())
    else:
        print(result.to_table(), end="")
    return _write_result(args, result)


def _write_result(args: argparse.Namespace, result: SweepResult) -> int:
    """Write the result file, and report a refusal as a policy exit.

    Both lines go to standard error. The table and the JSON own standard output, so a
    caller that pipes ``--format json`` into another tool reads valid JSON and nothing else.

    :param args: The parsed arguments.
    :param result: What the sweep produced.
    :returns: A process exit code. 3 means the review gate refused.
    """
    if args.out is None:
        return EXIT_OK
    try:
        written = result.write(args.out)
    except ReviewGateError as exc:
        print(f"review gate: {exc}", file=sys.stderr)
        return EXIT_POLICY
    print(f"wrote {written}", file=sys.stderr)
    return EXIT_OK


def _load_targets(args: argparse.Namespace, settings: Settings) -> TargetRegistry:
    """Load the target library the councils score against.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :raises TargetFileError: A file in the library fails to parse.
    :returns: The loaded registry.
    """
    root = args.library if args.library is not None else settings.targets_root
    return load_registry(root)


def _specs(args: argparse.Namespace, settings: Settings) -> list[ShapeSpec]:
    """Build the grid of shapes the action runs.

    Both actions build their shapes through :func:`~sodbreak.councils.sweep.shape_grid`,
    so one place validates a shape and one place names it. A ``run`` passes one value per
    axis, which produces exactly one row.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :raises KeyError: The configuration holds no shape under ``--shape``.
    :raises ValueError: The requested shape fails validation, or ``run`` asked for a grid.
    :returns: The grid, in a deterministic order.
    """
    base = settings.council_shape(args.shape)
    try:
        specs = shape_grid(
            base,
            members=args.members,
            rounds=args.rounds,
            elections=args.election,
            aggregators=args.aggregator,
            mixes=args.mix,
        )
    except ValidationError as exc:
        raise ValueError(f"that shape is not valid: {exc.errors()[0]['msg']}") from exc
    if args.action == "run" and len(specs) > 1:
        raise ValueError(
            f"run scores one target with one council, and these flags describe "
            f"{len(specs)} shapes. Pass one value per flag, or run the sweep action"
        )
    return specs


def _registry(
    args: argparse.Namespace,
    settings: Settings,
    specs: list[ShapeSpec],
) -> ModelRegistry:
    """Build the role to model mapping.

    ``--models test`` answers every role the grid names with one ``TestModel`` instance.
    The roles come from the grid rather than from the configuration, so a mix named on the
    command line resolves without a matching ``[models]`` entry.

    A real run passes the preflight first. A sweep runs one council per case per shape, so
    an unset credential found on case 19 of 25 has already spent the money on the first 18.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :param specs: The grid about to run.
    :raises UnreachableRolesError: A configured role cannot reach its backend.
    :returns: The registry.
    """
    if args.models == TEST_MODELS:
        roles = sorted({role for spec in specs for role in spec.shape.roles()})
        return ModelRegistry.for_testing(roles)
    registry = ModelRegistry.from_settings(settings)
    refuse_unreachable_roles(registry)
    return registry


def _limits(settings: Settings, args: argparse.Namespace) -> UsageLimits:
    """Build the per call ceiling every council member inherits.

    ``request_limit`` defaults to 50 even when a caller passes nothing, so this sets it on
    purpose. The cross cycle total is a different job, and :mod:`sodbreak.loop.budget` owns
    it, because the harness and pydantic-ai both see one run at a time.

    A ``TestModel`` run carries no cost ceiling. pydantic-ai holds no price for that model,
    so a ceiling it cannot enforce raises a warning on every run and guards nothing.

    :param settings: The resolved settings.
    :param args: The parsed arguments, read for ``--models``.
    :returns: The limits.
    """
    return council_limits(settings, test_models=args.models == TEST_MODELS)


def _int_list(value: str) -> list[int]:
    """Parse a comma separated list of positive integers.

    :param value: The flag value.
    :raises argparse.ArgumentTypeError: An entry is not a positive integer.
    :returns: The parsed values, in the order given.
    """
    numbers: list[int] = []
    for chunk in _split(value):
        try:
            number = int(chunk)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"{chunk!r} is not a whole number") from exc
        if number < 1:
            raise argparse.ArgumentTypeError(f"{number} is not at least 1")
        numbers.append(number)
    if not numbers:
        raise argparse.ArgumentTypeError("the list is empty")
    return numbers


def _election_list(value: str) -> list[ElectionStrategy]:
    """Parse a comma separated list of election strategies.

    :param value: The flag value.
    :raises argparse.ArgumentTypeError: An entry names no strategy.
    :returns: The parsed strategies, in the order given.
    """
    return [_one_of(chunk, ElectionStrategy, "election strategy") for chunk in _split(value)]


def _aggregator_list(value: str) -> list[Aggregator]:
    """Parse a comma separated list of aggregators.

    :param value: The flag value.
    :raises argparse.ArgumentTypeError: An entry names no aggregator.
    :returns: The parsed aggregators, in the order given.
    """
    return [_one_of(chunk, Aggregator, "aggregator") for chunk in _split(value)]


def _role_list(value: str) -> list[str]:
    """Parse a comma separated model mix.

    :param value: The flag value.
    :raises argparse.ArgumentTypeError: The mix is empty.
    :returns: The role names, in the order given.
    """
    roles = _split(value)
    if not roles:
        raise argparse.ArgumentTypeError("a model mix names at least one role")
    return roles


def _one_of[EnumT: ElectionStrategy | Aggregator](
    chunk: str,
    choices: type[EnumT],
    label: str,
) -> EnumT:
    """Resolve one string against a configuration enum.

    :param chunk: The value a user typed.
    :param choices: The enum to resolve against.
    :param label: What the enum means, for the error message.
    :raises argparse.ArgumentTypeError: The value names no member.
    :returns: The enum member.
    """
    try:
        return choices(chunk)
    except ValueError as exc:
        known = ", ".join(str(item) for item in choices)
        raise argparse.ArgumentTypeError(
            f"{chunk!r} is not an {label}. Use one of: {known}"
        ) from exc


def _split(value: str) -> list[str]:
    """Split a comma separated flag value, dropping an empty entry.

    :param value: The flag value.
    :returns: The entries, stripped.
    """
    return [chunk.strip() for chunk in value.split(",") if chunk.strip()]


def _message(exc: Exception) -> str:
    """Render an exception as one line, with no quoting from ``KeyError``.

    ``KeyError`` renders its argument with ``repr``, which wraps a whole sentence in
    quotation marks. The registry and the golden set both raise a ``KeyError`` subclass
    carrying a sentence, so this unwraps it.

    :param exc: The raised exception.
    :returns: The message.
    """
    if isinstance(exc, KeyError) and exc.args:
        return str(exc.args[0])
    return str(exc)
