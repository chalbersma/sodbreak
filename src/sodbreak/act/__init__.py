"""The Act stage: the one place sodbreak gives a model tools.

:mod:`sodbreak.act.protocol` holds the contract. :mod:`sodbreak.act.harness` holds the
``pydantic-ai-harness`` implementation, and :mod:`sodbreak.act.dry_run` holds the one that
calls no model. :func:`executor_for` picks between them.

The contract is the blast wall. ``pydantic-ai-harness`` is Alpha, and its own documentation
says the API may move between minor releases. The cycle engine imports
:class:`~sodbreak.act.protocol.ActExecutor` and never the harness, so a breaking release
changes one module.

:mod:`sodbreak.act.conversations` keeps the message history, so a person can re-open a run
and tell it what to fix. :mod:`sodbreak.act.checks` finds the ``make`` targets the run has
to pass before the stage commits anything.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sodbreak.act.conversations import BlobConversationStore, ConversationStores
from sodbreak.act.dry_run import NOTE_DIR, DryRunExecutor
from sodbreak.act.harness import (
    ACTOR_ROLE,
    REPAIRER_ROLE,
    ActReport,
    HarnessExecutor,
    RepairReport,
    StepReport,
)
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
    "REPAIRER_ROLE",
    "ActError",
    "ActEvent",
    "ActExecutor",
    "ActQuestion",
    "ActReport",
    "ActRequest",
    "ActResult",
    "ActStepOutcome",
    "ActStepStatus",
    "BlobConversationStore",
    "ConversationStores",
    "DryRunExecutor",
    "HarnessExecutor",
    "RepairReport",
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
    conversations: ConversationStores | None = None,
) -> ActExecutor:
    """Build the executor one cycle uses.

    :param settings: The resolved settings.
    :param registry: The role to model mapping.
    :param dry_run: Return the executor that calls no model.
    :param deny_unanswered: Refuse an approval request rather than deferring it. An
        unattended worker sets this.
    :param step_store_dir: Where to persist the steps, for a resumable run.
    :param conversations: Where to keep the message history, so a person can re-open the
        run with ``sodbreak cycle say``. ``None`` keeps none. The dry run executor makes
        no model call, so it has no history to keep and ignores this.
    :returns: The executor.
    """
    if dry_run:
        return DryRunExecutor()
    return HarnessExecutor(
        settings=settings,
        registry=registry,
        deny_unanswered=deny_unanswered,
        step_store_dir=step_store_dir,
        conversations=conversations,
    )
