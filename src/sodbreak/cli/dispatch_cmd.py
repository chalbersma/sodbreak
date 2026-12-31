"""The ``sodbreak dispatch`` command.

One run of the dispatcher: refresh every enabled project's queue, list what is outstanding,
and start one ephemeral worker Job per unit, bounded by the caps in ``[dispatch]``. A
CronJob runs it every few minutes. See :mod:`sodbreak.worker.dispatch`.

``--dry-run`` reaches no cluster. It lists the Jobs the run would start and exits, which is
how an operator reads what the dispatcher sees from a laptop.
"""

from __future__ import annotations

import argparse
import sys
from typing import TYPE_CHECKING

from sodbreak.cli.common import (
    EXIT_OK,
    EXIT_USAGE,
    add_global_arguments,
    settings_from_args,
)
from sodbreak.projects.catalog import ProjectCatalog, ProjectError
from sodbreak.storage import StorageError, record_store
from sodbreak.targets.loader import TargetFileError
from sodbreak.targets.registry import load_registry
from sodbreak.worker.dispatch import (
    Dispatcher,
    JobLauncher,
    KubernetesLauncher,
    RecordingLauncher,
    load_template,
)

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.config import Settings

__all__ = ["add_arguments", "get_argparse", "run"]


def get_argparse(color: bool = False, prog: str = "sodbreak dispatch") -> argparse.ArgumentParser:
    """Build the parser for the dispatch command.

    :param color: Color the help output. `sphinx-argparse` relies on the ``False`` default.
    :param prog: The program name that the help output shows.
    :returns: The configured parser.
    """
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Start one ephemeral worker Job per unit of outstanding work, once. Every enabled "
            "project's queue is refreshed, the waiting asks, claimable issues, and requested "
            "scores are listed, and one Kubernetes Job is created per unit up to the caps in "
            "[dispatch]. A CronJob runs this every few minutes."
        ),
        epilog=(
            "The exit code is 0 for a clean run and 2 for a configuration problem. A project "
            "that cannot be served is skipped with the reason in the dispatcher heartbeat, so "
            "one owner's mistake stops nobody else."
        ),
        color=color,
    )
    add_arguments(parser)
    return parser


def add_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Add the dispatch command arguments to a parser.

    :param parser: The parser or subparser to extend.
    :returns: The same parser.
    """
    add_global_arguments(parser)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Reach no cluster. Print the Jobs this run would start and exit.",
    )
    parser.add_argument(
        "--max-jobs",
        type=int,
        default=None,
        metavar="N",
        help=(
            "Jobs in flight across every project. The configured dispatch.max_jobs applies "
            "otherwise."
        ),
    )
    parser.add_argument(
        "--namespace",
        default=None,
        metavar="NAME",
        help="Where the Jobs run. The configured dispatch.namespace applies otherwise.",
    )
    parser.set_defaults(handler=run)
    return parser


def run(args: argparse.Namespace) -> int:
    """Run the dispatcher once.

    :param args: The parsed arguments.
    :returns: A process exit code.
    """
    settings = settings_from_args(args)
    if args.max_jobs is not None:
        settings = settings.model_copy(
            update={"dispatch": settings.dispatch.model_copy(update={"max_jobs": args.max_jobs})}
        )
    if args.namespace is not None:
        settings = settings.model_copy(
            update={"dispatch": settings.dispatch.model_copy(update={"namespace": args.namespace})}
        )
    try:
        library = load_registry(settings.targets_root)
    except TargetFileError as exc:
        print(f"target library error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    try:
        launcher = _launcher(args, settings)
    except (RuntimeError, ValueError) as exc:
        print(f"dispatch setup error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    records = record_store(settings)
    catalog = ProjectCatalog(records=records, settings=settings, library=library)
    try:
        report = Dispatcher(
            catalog=catalog, settings=settings, launcher=launcher, records=records
        ).run_once()
    except (ProjectError, StorageError) as exc:
        print(f"dispatch error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    print(report.summary())
    for spec in report.launched:
        print(f"  {spec.name}  {spec.project_id}  {spec.unit.label()}")
    return EXIT_OK


def _launcher(args: argparse.Namespace, settings: Settings) -> JobLauncher:
    """Build the launcher the run uses.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :raises RuntimeError: The cluster client is not installed.
    :raises ValueError: The Job template is not a JSON object, or is empty for a real run.
    :returns: The launcher.
    """
    if args.dry_run:
        return RecordingLauncher(printer=print)
    template = load_template(settings.dispatch.job_template)
    if not template:
        raise ValueError(
            "dispatch.job_template is empty, so no Job can be built. The Helm chart renders "
            "it as SODBREAK_DISPATCH__JOB_TEMPLATE in cronjob mode."
        )
    namespace = settings.dispatch.namespace or _pod_namespace()
    return KubernetesLauncher(
        namespace=namespace,
        template=template,
        deadline_seconds=settings.dispatch.job_deadline_seconds,
        ttl_seconds=settings.dispatch.keep_finished_seconds,
    )


def _pod_namespace() -> str:
    """Read the namespace this pod runs in, or ``default``.

    :returns: The namespace.
    """
    from pathlib import Path

    path = Path("/var/run/secrets/kubernetes.io/serviceaccount/namespace")
    try:
        return path.read_text(encoding="utf-8").strip() or "default"
    except OSError:
        return "default"
