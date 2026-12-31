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

A re-opened Act run needs two more adjustments, and they fix two different failures.

:func:`turn_limits` raises the per run ceilings. A run that carries a conversation counts on
from the usage that conversation already holds, so an unadjusted ceiling would cover the
whole conversation rather than the turn. The second turn of a long conversation would then
stop before its first request. See
:class:`~sodbreak.act.conversations.BlobConversationStore`.

:meth:`CycleBudget.for_turn` replaces the cycle token ceiling. A cycle that stopped at
``max_cycle_tokens`` has nothing left, so :meth:`CycleBudget.from_cycle` would refuse the
turn before it started. That is the one case a person most wants to continue, so a turn
reads ``budget.turn_tokens`` instead.

:func:`repair_limits` is the third exception, and it reads no cycle remainder at all. Its
own docstring says why. :func:`summary_limits` is the fourth, for the same reason.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from pydantic_ai.usage import RunUsage, UsageLimits

from sodbreak.config import BudgetSettings, Settings
from sodbreak.models.cycle import Cycle, Stage
from sodbreak.models.usage import Usage

__all__ = [
    "BudgetExceededError",
    "CycleBudget",
    "act_limits",
    "council_limits",
    "rebase_limits",
    "repair_limits",
    "summary_limits",
    "turn_limits",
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


def repair_limits(settings: Settings, *, test_models: bool = False) -> UsageLimits | None:
    """Build the limits one repair pass carries, or refuse the pass outright.

    This reads the ``repair_*`` ceilings alone. It takes no cycle remainder, and that is
    deliberate rather than an oversight.

    Every token limited Act run ends unverified. ``WrapUpAtLimits`` makes the final request
    answer with no tools, so no check can run after it. A cycle that stopped at its ceiling
    is therefore the exact case the repair pass most wants to serve, and a remainder of zero
    would refuse it. One observed Act run spent 1.95M tokens, so one bounded dollar spent
    saving it is a better trade than throwing it away over a lint error.

    The pass stays bounded three ways. ``repair_run_usd`` caps the dollars, the two limits
    cap the requests and the tool calls, and the executor runs the pass once per Act run.

    :param settings: The resolved settings.
    :param test_models: The run answers with ``TestModel`` rather than a provider.
    :returns: The limits, or ``None`` when ``repair_run_usd`` is zero and the pass is off.
    """
    budget = settings.budget
    if budget.repair_run_usd <= 0.0:
        return None
    limits = UsageLimits(
        request_limit=budget.repair_request_limit,
        tool_calls_limit=budget.repair_tool_calls_limit,
    )
    if test_models:
        return limits
    return UsageLimits(
        request_limit=limits.request_limit,
        tool_calls_limit=limits.tool_calls_limit,
        cost_limit=Decimal(str(budget.repair_run_usd)),
    )


def rebase_limits(settings: Settings, *, test_models: bool = False) -> UsageLimits | None:
    """Build the limits one conflict resolving round of a rebase carries, or refuse it.

    This reads the ``rebase_*`` ceilings alone, for the reason :func:`repair_limits` does.
    A rebase a person asked for belongs to no cycle budget, and a cycle that spent its whole
    ceiling is still a branch worth rebasing.

    A rebase that conflicts on several commits runs one round per commit, and each round
    carries these limits again. :data:`sodbreak.loop.rebase.MAX_ROUNDS` bounds the count.

    :param settings: The resolved settings.
    :param test_models: The run answers with ``TestModel`` rather than a provider.
    :returns: The limits, or ``None`` when ``rebase_run_usd`` is zero and a conflict aborts
        the rebase rather than reaching a model.
    """
    budget = settings.budget
    if budget.rebase_run_usd <= 0.0:
        return None
    limits = UsageLimits(
        request_limit=budget.rebase_request_limit,
        tool_calls_limit=budget.rebase_tool_calls_limit,
    )
    if test_models:
        return limits
    return UsageLimits(
        request_limit=limits.request_limit,
        tool_calls_limit=limits.tool_calls_limit,
        cost_limit=Decimal(str(budget.rebase_run_usd)),
    )


def summary_limits(settings: Settings, *, test_models: bool = False) -> UsageLimits | None:
    """Build the limits one summary paragraph carries, or refuse the call outright.

    This reads the ``summary_*`` ceilings alone, for the same reason
    :func:`repair_limits` does. The call runs after the work shipped, so a cycle that spent
    its whole ceiling is still a cycle worth reporting.

    No tool call limit appears here. The summarizer runs with no tools at all, so the
    request limit is the only shape a runaway could take.

    :param settings: The resolved settings.
    :param test_models: The run answers with ``TestModel`` rather than a provider.
    :returns: The limits, or ``None`` when ``summary_run_usd`` is zero and the call is off.
    """
    budget = settings.budget
    if budget.summary_run_usd <= 0.0:
        return None
    if test_models:
        return UsageLimits(request_limit=budget.summary_request_limit)
    return UsageLimits(
        request_limit=budget.summary_request_limit,
        cost_limit=Decimal(str(budget.summary_run_usd)),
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


def turn_limits(limits: UsageLimits | None, carried: RunUsage | None) -> UsageLimits | None:
    """Raise one run's ceilings by the usage a carried conversation already holds.

    pydantic-ai counts on from the conversation's usage, so an unadjusted ceiling covers
    every turn together. A second turn would then stop before its first request, and the
    run would report a limit it never reached. Adding the carried counts back makes the
    ceiling cover this turn alone, which is what ``[budget]`` describes.

    The cycle ceiling still holds. :meth:`CycleBudget.act_limits` sets the dollar allowance
    from what the cycle has left, and this function raises it by what the conversation
    already spent, so the two agree on the same total.

    :param limits: The per run ceilings, or ``None`` for an unlimited run.
    :param carried: The usage the conversation carries, or ``None`` for a fresh one.
    :returns: The adjusted ceilings. The argument comes back unchanged when there is
        nothing to adjust.
    """
    if limits is None or carried is None or not carried.has_values():
        return limits
    return UsageLimits(
        request_limit=_raised(limits.request_limit, carried.requests),
        tool_calls_limit=_raised(limits.tool_calls_limit, carried.tool_calls),
        total_tokens_limit=_raised(limits.total_tokens_limit, carried.total_tokens),
        input_tokens_limit=_raised(limits.input_tokens_limit, carried.input_tokens),
        output_tokens_limit=_raised(limits.output_tokens_limit, carried.output_tokens),
        cost_limit=(
            None
            if limits.cost_limit is None
            else limits.cost_limit + (carried.cost or Decimal("0"))
        ),
        per_request_input_tokens_limit=limits.per_request_input_tokens_limit,
        count_tokens_before_request=limits.count_tokens_before_request,
    )


def _raised(limit: int | None, carried: int) -> int | None:
    """Add a carried count to one ceiling.

    :param limit: The ceiling, or ``None`` when that dimension is unlimited.
    :param carried: What the conversation already used.
    :returns: The raised ceiling, or ``None``.
    """
    return None if limit is None else limit + carried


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

        A turn a person started does not count. ``max_act_runs`` bounds an autonomous retry
        loop, and a conversation is the opposite of one. The spend still counts, because the
        turn spent it. See :meth:`~sodbreak.models.cycle.StageRecord.is_continuation`.

        :param cycle: The cycle to read.
        :param settings: The ``[budget]`` table.
        :returns: The budget, already charged for the recorded spend.
        """
        total = Usage()
        act_runs = 0
        for record in cycle.stages:
            total = total + record.usage
            if record.stage is Stage.ACT and not record.is_continuation():
                act_runs += 1
        return cls(settings=settings, spent=total, act_runs=act_runs)

    @classmethod
    def for_turn(cls, cycle: Cycle, settings: BudgetSettings) -> CycleBudget:
        """Build the budget for one Act turn a person asked for.

        A turn reads ``budget.turn_tokens`` in place of ``max_cycle_tokens``, and it counts
        no earlier spend against itself. :meth:`from_cycle` would refuse the turn outright,
        because a cycle that stopped at its token ceiling has nothing left by definition.
        That is the one case a person most wants to continue, so a turn that cannot start
        there is a turn that cannot do its job.

        This extends the reasoning :meth:`from_cycle` already applies to ``max_act_runs``.
        Those ceilings bound an unattended loop. A person who types an instruction is not a
        loop, and nothing spends a turn except a person asking for one.

        The turn is still bounded, in three ways.

        1. :attr:`BudgetSettings.turn_tokens` caps this turn.
        2. ``max_cycle_usd`` caps the dollars, counted fresh for the turn, and
           ``act_run_usd`` caps the run inside it. :meth:`act_limits` passes the smaller.
        3. Nothing starts a turn except a person. Ten turns need ten deliberate asks.

        The spend still lands on the cycle. :meth:`record` charges this budget, and the
        engine writes the usage onto the stage record, so the cycle total a dashboard reads
        stays honest. Only the ceiling this turn is measured against changes.

        :param cycle: The cycle to continue. Read for the Act run count alone.
        :param settings: The ``[budget]`` table.
        :returns: The budget for one turn, charged for nothing.
        """
        counted = cls.from_cycle(cycle, settings)
        return cls(
            settings=settings.model_copy(update={"max_cycle_tokens": settings.turn_tokens}),
            spent=Usage(),
            act_runs=counted.act_runs,
        )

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
