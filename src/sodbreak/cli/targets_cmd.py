"""The ``sodbreak targets`` command.

Three actions read the target library. ``list`` prints a table. ``show`` prints one target in
full. ``validate`` parses every file and reports every bad one.

``validate`` is the action that earns its place. A target file decides what a council scores,
so a typo in a rubric level is a silent change to the standard. The command runs in CI and
fails the build, which turns the library into a checked artifact rather than a folder of
prose.

The library loads from the shipped package data by default. ``--library`` points at another
directory, and ``targets_root`` in the configuration does the same for a whole deployment.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from sodbreak.cli.common import (
    EXIT_OK,
    EXIT_USAGE,
    add_global_arguments,
    settings_from_args,
)
from sodbreak.models.score import RUBRIC_LEVELS
from sodbreak.models.target import TargetStatus
from sodbreak.targets import library_path
from sodbreak.targets.loader import TargetFileError, validate_directory
from sodbreak.targets.registry import TargetRegistry, UnknownTargetError, load_registry

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.models.target import Target

#: The actions the command accepts.
ACTIONS = ("list", "show", "validate")

#: The output formats the command accepts.
FORMATS = ("text", "json")


def get_argparse(
    color: bool = False,
    prog: str = "sodbreak targets",
) -> argparse.ArgumentParser:
    """Build the parser for the targets command.

    :param color: Color the help output. `sphinx-argparse` relies on the ``False`` default.
    :param prog: The program name that the help output shows.
    :returns: The configured parser.
    """
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Read the target library. A target is one markdown file. The YAML frontmatter "
            "carries the id, the maturity value, the evidence declaration, and the five "
            "rubric anchors. The markdown body carries the guidance a council reads. "
            "A target becomes active when its maturity value is at or below the project "
            "maturity, so a project at maturity 1 scores against a handful of targets."
        ),
        epilog=(
            "Run validate in CI. It exits 2 when a file fails to parse, when an id does "
            "not match its file name, when a rubric level is missing, or when two files "
            "declare one id. The library ships inside the package, so the command needs "
            "no checkout."
        ),
        color=color,
    )
    add_arguments(parser)
    return parser


def add_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Add the targets command arguments to a parser.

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
            "list prints one row per target. show prints one target in full, including its "
            "rubric and its guidance. validate parses every file and reports every problem "
            "it finds rather than stopping at the first one."
        ),
    )
    parser.add_argument(
        "target_id",
        nargs="?",
        default=None,
        metavar="TARGET_ID",
        help="The target to print. show requires this. The other actions ignore it.",
    )
    parser.add_argument(
        "--library",
        type=Path,
        default=None,
        metavar="PATH",
        help=(
            "Load targets from this directory instead of the shipped library. "
            "The scan is shallow, and it reads every .md file except a README."
        ),
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        default="text",
        choices=list(FORMATS),
        help=(
            "text prints a table or a readable page. json prints the loaded models, which "
            "is the form another tool should read."
        ),
    )
    parser.add_argument(
        "--maturity",
        type=int,
        default=None,
        metavar="N",
        help=(
            "List the targets that are active at this project maturity, from 1 to 10. "
            "A target is active when its own maturity value is at or below N and its "
            "status is Enforced."
        ),
    )
    parser.add_argument(
        "--active",
        action="store_true",
        help=(
            "List the targets that are active at the configured project maturity. "
            "This is the set the next Improve stage scores."
        ),
    )
    parser.add_argument(
        "--tag",
        action="append",
        default=None,
        metavar="TAG",
        help=(
            "List the targets carrying this tag. Repeat the flag to match any one of "
            "several tags. The match is a union, not an intersection."
        ),
    )
    parser.add_argument(
        "--status",
        default=None,
        choices=[str(status) for status in TargetStatus],
        help="List the targets with this status. A Retired target never runs.",
    )
    parser.set_defaults(handler=run)
    return parser


def run(args: argparse.Namespace) -> int:
    """Run the targets command.

    :param args: The parsed arguments.
    :returns: A process exit code. 2 means a bad library, an unknown id, or a missing
        argument.
    """
    if args.action == "show" and not args.target_id:
        print("show needs a target id. Run sodbreak targets list to see them.", file=sys.stderr)
        return EXIT_USAGE
    if args.maturity is not None and args.active:
        print(
            "--maturity and --active exclude each other. --active reads the configured value.",
            file=sys.stderr,
        )
        return EXIT_USAGE

    settings = settings_from_args(args)
    root = args.library if args.library is not None else settings.targets_root

    if args.action == "validate":
        return _validate(root, args.output_format)

    try:
        registry = load_registry(root)
    except (TargetFileError, ValueError) as exc:
        print(f"target library error: {exc}", file=sys.stderr)
        print("Run sodbreak targets validate for a per file report.", file=sys.stderr)
        return EXIT_USAGE

    if args.action == "show":
        return _show(registry, args.target_id, args.output_format)

    maturity = settings.project.maturity if args.active else args.maturity
    return _list(registry, args.output_format, maturity, args.tag, args.status)


def _list(
    registry: TargetRegistry,
    output_format: str,
    maturity: int | None,
    tags: list[str] | None,
    status: str | None,
) -> int:
    """Print the targets the filters select.

    The filters compose as an intersection with each other, and the tag filter is a union
    within itself. So ``--tag security --tag owasp --maturity 5`` means "carries either tag
    and is active at maturity 5".

    :param registry: The loaded registry.
    :param output_format: ``text`` or ``json``.
    :param maturity: Keep the targets active at this project maturity. ``None`` keeps all.
    :param tags: Keep the targets carrying any one of these tags. ``None`` keeps all.
    :param status: Keep the targets with this status. ``None`` keeps all.
    :returns: A process exit code. An empty result is not an error.
    """
    selected = registry.active(maturity) if maturity is not None else list(registry)
    if tags:
        # Match on the id rather than on the model. A pydantic model is not hashable, so a
        # set of Target objects raises rather than filtering.
        wanted = {target.id for target in registry.by_tag(*tags)}
        selected = [target for target in selected if target.id in wanted]
    if status:
        selected = [target for target in selected if str(target.status) == status]

    if output_format == "json":
        json.dump(
            [_as_dict(target) for target in selected],
            sys.stdout,
            indent=2,
            sort_keys=True,
            default=str,
        )
        print()
        return EXIT_OK

    _print_table(selected, len(registry))
    return EXIT_OK


def _print_table(targets: list[Target], total: int) -> None:
    """Print one row per target, with a counting footer.

    :param targets: The selected targets, in id order.
    :param total: How many targets the registry holds, for the footer.
    """
    if not targets:
        print(f"No target matched. The library holds {total}.")
        return

    id_width = max(len("TARGET"), *(len(target.id) for target in targets))
    status_width = max(len("STATUS"), *(len(str(target.status)) for target in targets))
    print(f"{'TARGET':<{id_width}}  MAT  {'STATUS':<{status_width}}  TITLE")
    for target in targets:
        print(
            f"{target.id:<{id_width}}  {target.maturity:>3}  "
            f"{target.status!s:<{status_width}}  {target.title}"
        )
    print()
    print(f"{len(targets)} of {total} targets.")


def _show(registry: TargetRegistry, target_id: str, output_format: str) -> int:
    """Print one target in full.

    :param registry: The loaded registry.
    :param target_id: The id to print.
    :param output_format: ``text`` or ``json``.
    :returns: A process exit code. 2 means the id is unknown.
    """
    try:
        target = registry.get(target_id)
    except UnknownTargetError as exc:
        print(f"unknown target: {exc.args[0]}", file=sys.stderr)
        return EXIT_USAGE

    if output_format == "json":
        json.dump(_as_dict(target), sys.stdout, indent=2, sort_keys=True, default=str)
        print()
        return EXIT_OK

    print(f"{target.id}  ({target.title})")
    print()
    print(f"status     {target.status}")
    print(f"maturity   {target.maturity}")
    if target.edition:
        print(f"edition    {target.edition}")
    print(f"tags       {', '.join(target.tags) or '(none)'}")
    print()
    print(target.description)
    if target.references:
        print()
        print("References")
        for reference in target.references:
            print(f"  {reference}")
    print()
    print("Evidence")
    if target.evidence.is_empty():
        print("  (none declared. The pack builder reads the whole tree.)")
    else:
        for label, values in (
            ("globs", target.evidence.globs),
            ("greps", target.evidence.greps),
            ("commands", target.evidence.commands),
        ):
            for value in values:
                print(f"  {label:<9} {value}")
    print()
    print("Rubric")
    for level in RUBRIC_LEVELS:
        print(f"  {level}  {target.anchor(level)}")
    if target.body:
        print()
        print(target.body)
    return EXIT_OK


def _validate(root: Path | None, output_format: str) -> int:
    """Check every file in the library and report each result.

    The check runs in two parts. Each file validates on its own, and then the set loads as
    a registry, which is what catches a duplicate id. A duplicate is a property of the set,
    so no single file can carry the blame for it.

    :param root: The directory to check. ``None`` checks the shipped library.
    :param output_format: ``text`` or ``json``.
    :returns: A process exit code. 2 means at least one problem.
    """
    directory = root if root is not None else library_path()
    try:
        results = validate_directory(directory)
    except TargetFileError as exc:
        print(f"target library error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    problems = [(path, error) for path, _, error in results if error]
    summary: dict[str, object] | None = None
    set_error: str | None = None
    if not problems:
        try:
            registry = TargetRegistry(target for _, target, _ in results if target is not None)
        except ValueError as exc:
            set_error = str(exc)
        else:
            summary = registry.summary()

    report: dict[str, object] = {
        "directory": str(directory),
        "files": len(results),
        "ok": len(results) - len(problems),
        "problems": [{"file": str(path), "error": error} for path, error in problems],
    }
    if set_error:
        report["set_error"] = set_error
    if summary is not None:
        report["summary"] = summary

    if output_format == "json":
        json.dump(report, sys.stdout, indent=2, sort_keys=True, default=str)
        print()
    else:
        print(f"Checked {len(results)} files in {directory}")
        for path, error in problems:
            print(f"  FAIL  {path.name}: {error}")
        if set_error:
            print(f"  FAIL  the set: {set_error}")
        if summary is not None:
            print(f"  OK    {summary['targets']} targets, no problem found")
            print(f"  status    {summary['status']}")
            print(f"  maturity  {summary['maturity']}")

    if problems or set_error:
        return EXIT_USAGE
    return EXIT_OK


def _as_dict(target: Target) -> dict[str, object]:
    """Render one target as a JSON ready mapping.

    ``source_path`` becomes a string, because a path does not serialize. The body stays in,
    because a council reads it and a caller of this command may be a council.

    :param target: The target to render.
    :returns: The mapping.
    """
    return target.model_dump(mode="json")
