"""The Act stage: the one place sodbreak gives a model tools.

:mod:`sodbreak.act.protocol` holds the contract. :mod:`sodbreak.act.harness` holds the
``pydantic-ai-harness`` implementation, and :mod:`sodbreak.act.dry_run` holds the one that
calls no model. :func:`executor_for` picks between them.

The contract is the blast wall. ``pydantic-ai-harness`` is Alpha, and its own documentation
says the API may move between minor releases. The cycle engine imports
:class:`~sodbreak.act.protocol.ActExecutor` and never the harness, so a breaking release
changes one module.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sodbreak.act.dry_run import NOTE_DIR, DryRunExecutor
from sodbreak.act.harness import ACTOR_ROLE, ActReport, HarnessExecutor, StepReport
from sodbreak.act.protocol import (
    ALL_STEPS,
    ActError,
    ActEvent,
    ActExecutor,
    ActQuestion,
    ActRequest,
    ActResult,
    ActStepOutcome,
    ActStepStatus,
    SandboxUnavailableError,
    StopReason,
)

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from pathlib import Path

    from sodbreak.config import Settings
    from sodbreak.llm.registry import ModelRegistry

__all__ = [
    "ACTOR_ROLE",
    "ALL_STEPS",
    "NOTE_DIR",
    "ActError",
    "ActEvent",
    "ActExecutor",
    "ActQuestion",
    "ActReport",
    "ActRequest",
    "ActResult",
    "ActStepOutcome",
    "ActStepStatus",
    "DryRunExecutor",
    "HarnessExecutor",
    "SandboxUnavailableError",
    "StepReport",
    "StopReason",
    "executor_for",
]


def executor_for(
    settings: Settings,
    registry: ModelRegistry,
    *,
    dry_run: bool = False,
    deny_unanswered: bool = False,
    step_store_dir: Path | None = None,
) -> ActExecutor:
    """Build the executor one cycle uses.

    :param settings: The resolved settings.
    :param registry: The role to model mapping.
    :param dry_run: Return the executor that calls no model.
    :param deny_unanswered: Refuse an approval request rather than deferring it. An
        unattended worker sets this.
    :param step_store_dir: Where to persist the steps, for a resumable run.
    :returns: The executor.
    """
    if dry_run:
        return DryRunExecutor()
    return HarnessExecutor(
        settings=settings,
        registry=registry,
        deny_unanswered=deny_unanswered,
        step_store_dir=step_store_dir,
    )
