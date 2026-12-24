"""Ceilings on what one cycle may spend.

Two layers hold the spend down, and they do not overlap.

pydantic-ai owns one run
    ``UsageLimits`` stops a single agent run on requests, tool calls, tokens, or dollars.
    The provider enforces it, so nothing here counts a token by hand.

sodbreak owns the cycle
    A cycle makes many runs. No single ``UsageLimits`` sees the total, so
    :class:`CycleBudget` adds up what the stages reported and refuses to start another run
    once a cycle ceiling is reached.

The second layer feeds the first. :meth:`CycleBudget.act_limits` passes the smaller of the
per run ceiling and what the cycle has left. So the last Act run of an expensive cycle gets
a tight limit rather than a full one, and the cycle total stays inside
``budget.max_cycle_usd`` without this module polling a counter mid run.

One default bites, so this module always sets it. ``UsageLimits.request_limit`` is 50 even
when a caller passes nothing. A council of five members over two rounds plus an election is
already close to that, so an unset limit would stop a legitimate council.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from pydantic_ai.usage import UsageLimits

from sodbreak.config import BudgetSettings, Settings
from sodbreak.models.cycle import Cycle, Stage
from sodbreak.models.usage import Usage

__all__ = [
    "BudgetExceededError",
    "CycleBudget",
    "act_limits",
    "council_limits",
]


class BudgetExceededError(RuntimeError):
    """One cycle ceiling is reached, so no further run may start.

    This is not a failure of the work. A cycle that stops here has done what the budget
    allowed, and the engine records the reason on the stage rather than raising to the
    worker.
    """


def council_limits(settings: Settings, *, test_models: bool = False) -> UsageLimits:
    """Build the limits one council member inherits.

    A test run carries no cost ceiling on purpose. pydantic-ai holds no price for
    ``TestModel``, so a ``cost_limit`` it cannot enforce warns on every single run and
    buries the real output. The request limit still applies, which is the ceiling that
    catches a runaway loop.

    :param settings: The resolved settings.
    :param test_models: The run answers with ``TestModel`` rather than a provider.
    :returns: The limits to pass to every member of one council.
    """
    if test_models:
        return UsageLimits(request_limit=settings.budget.act_request_limit)
    return UsageLimits(
        request_limit=settings.budget.act_request_limit,
        cost_limit=Decimal(str(settings.budget.council_run_usd)),
    )


def act_limits(
    settings: Settings,
    *,
    usd: float | None = None,
    tokens: int | None = None,
    test_models: bool = False,
) -> UsageLimits:
    """Build the limits one Act run carries.

    The four values map straight onto harness options, which is why the ``[budget]`` table
    names them the way it does. See the Act stage documentation for the full table.

    :param settings: The resolved settings.
    :param usd: Dollars this run may spend. ``None`` uses ``budget.act_run_usd``. A value
        at or below zero raises, because a non-positive ceiling is a stopped cycle rather
        than a cheap run.
    :param tokens: Tokens this run may use. ``None`` sets no token ceiling, because the
        dollar ceiling already bounds a priced model.
    :param test_models: The run answers with ``TestModel`` rather than a provider.
    :raises BudgetExceededError: ``usd`` is at or below zero.
    :returns: The limits to pass to the executor.
    """
    budget = settings.budget
    allowance = budget.act_run_usd if usd is None else min(usd, budget.act_run_usd)
    if usd is not None and allowance <= 0.0:
        raise BudgetExceededError("the cycle has no dollars left, so no Act run may start")
    limits = UsageLimits(
        request_limit=budget.act_request_limit,
        tool_calls_limit=budget.act_tool_calls_limit,
        total_tokens_limit=tokens,
    )
    if test_models:
        return limits
    return UsageLimits(
        request_limit=limits.request_limit,
        tool_calls_limit=limits.tool_calls_limit,
        total_tokens_limit=limits.total_tokens_limit,
        cost_limit=Decimal(str(allowance)),
    )


@dataclass(slots=True)
class CycleBudget:
    """What one cycle has spent, and what it may still spend.

    Build this with :meth:`from_cycle` rather than by hand when a cycle already exists. A
    resumed cycle then recovers its spend from its own stage records, so a restart cannot
    reset the ceiling.

    :ivar settings: The ``[budget]`` table.
    :ivar spent: Everything the cycle has reported so far.
    :ivar act_runs: How many Act runs have started.
    """

    settings: BudgetSettings
    spent: Usage = field(default_factory=Usage)
    act_runs: int = 0

    @classmethod
    def from_cycle(cls, cycle: Cycle, settings: BudgetSettings) -> CycleBudget:
        """Rebuild the budget from the usage the stage records hold.

        A worker that picks up an interrupted cycle calls this. The stage records are the
        only durable account of the spend, so reading them is what makes a resume honest.

        The Act run count comes from the Act stage records rather than from a counter,
        because one cycle may run Act several times and each attempt writes its own record.

        :param cycle: The cycle to read.
        :param settings: The ``[budget]`` table.
        :returns: The budget, already charged for the recorded spend.
        """
        total = Usage()
        act_runs = 0
        for record in cycle.stages:
            total = total + record.usage
            if record.stage is Stage.ACT:
                act_runs += 1
        return cls(settings=settings, spent=total, act_runs=act_runs)

    def record(self, usage: Usage) -> None:
        """Charge the budget for one stage or one run.

        :param usage: What the run reported.
        """
        self.spent = self.spent + usage

    def start_act_run(self) -> None:
        """Count one Act run against ``max_act_runs``.

        :raises BudgetExceededError: The run count is already at the ceiling.
        """
        if self.act_runs >= self.settings.max_act_runs:
            raise BudgetExceededError(
                f"act ran {self.act_runs} times, and max_act_runs is {self.settings.max_act_runs}"
            )
        self.act_runs += 1

    def remaining_usd(self) -> float:
        """Report the dollars the cycle has left.

        :returns: The remainder, floored at zero.
        """
        return max(0.0, self.settings.max_cycle_usd - self.spent.usd)

    def remaining_tokens(self) -> int:
        """Report the tokens the cycle has left.

        :returns: The remainder, floored at zero.
        """
        return max(0, self.settings.max_cycle_tokens - self.spent.total_tokens)

    def overspend(self) -> str | None:
        """Name the ceiling the cycle has reached.

        The engine writes this line onto the stage record, so a dashboard reader learns
        why a cycle stopped without opening a transcript.

        :returns: One line naming the ceiling, or ``None`` while the cycle has room.
        """
        if self.remaining_usd() <= 0.0:
            return (
                f"the cycle spent {self.spent.usd:.4f} usd, and max_cycle_usd is "
                f"{self.settings.max_cycle_usd}"
            )
        if self.remaining_tokens() <= 0:
            return (
                f"the cycle used {self.spent.total_tokens} tokens, and max_cycle_tokens is "
                f"{self.settings.max_cycle_tokens}"
            )
        return None

    def require_room(self) -> None:
        """Refuse to start another run once a ceiling is reached.

        :raises BudgetExceededError: A cycle ceiling is reached.
        """
        reason = self.overspend()
        if reason is not None:
            raise BudgetExceededError(reason)

    def act_limits(self, settings: Settings, *, test_models: bool = False) -> UsageLimits:
        """Build the limits for the next Act run, inside what the cycle has left.

        :param settings: The resolved settings. The ``[budget]`` table inside it has to be
            the one this budget was built from, and nothing checks that.
        :param test_models: The run answers with ``TestModel`` rather than a provider.
        :raises BudgetExceededError: The cycle has no dollars left.
        :returns: The limits to pass to the executor.
        """
        return act_limits(
            settings,
            usd=self.remaining_usd(),
            tokens=self.remaining_tokens(),
            test_models=test_models,
        )
