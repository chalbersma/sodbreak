"""The cycle loop: Improve, Plan, Act, and Observe.

One cycle runs the four stages in order. :mod:`sodbreak.loop.engine` owns the order and the
records. :mod:`sodbreak.loop.stages` holds what each stage does.
:mod:`sodbreak.loop.budget` holds the ceilings, because a loop with no spend limit is not a
loop a person can leave alone.
"""

from __future__ import annotations

from sodbreak.loop.budget import (
    BudgetExceededError,
    CycleBudget,
    act_limits,
    council_limits,
    turn_limits,
)
from sodbreak.loop.continuations import (
    ContinuationError,
    ContinuationQueue,
    continuation_record,
)
from sodbreak.loop.engine import (
    CycleEngine,
    CycleResult,
    advance_project,
    apply_proposal,
    needs_fresh_scoring,
    new_cycle_id,
)
from sodbreak.loop.stages import (
    ActStage,
    CycleState,
    ImproveStage,
    ObserveStage,
    PlanStage,
    StageContext,
    StageOutcome,
    StageRunner,
    commit_subject,
    runner_for,
    scorecard_from,
    scoring_cycle_id,
)

__all__ = [
    "ActStage",
    "BudgetExceededError",
    "ContinuationError",
    "ContinuationQueue",
    "CycleBudget",
    "CycleEngine",
    "CycleResult",
    "CycleState",
    "ImproveStage",
    "ObserveStage",
    "PlanStage",
    "StageContext",
    "StageOutcome",
    "StageRunner",
    "act_limits",
    "advance_project",
    "apply_proposal",
    "commit_subject",
    "continuation_record",
    "council_limits",
    "needs_fresh_scoring",
    "new_cycle_id",
    "runner_for",
    "scorecard_from",
    "scoring_cycle_id",
    "turn_limits",
]
