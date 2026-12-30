"""Tests for the cycle ceilings.

Two properties carry the weight.

1. **A per run limit never exceeds what the cycle has left.** The harness enforces one run.
   Nothing enforces the cycle total except the number this module computes, so a run that
   gets a full ceiling on an almost spent cycle is how a budget leaks.
2. **A resumed cycle keeps its spend.** :meth:`CycleBudget.from_cycle` reads the stage
   records, because a restart that resets the counter turns one ceiling into many.

One pydantic-ai behavior shapes these tests. A ``cost_limit`` on a ``TestModel`` run raises
``CostNotFoundWarning`` on every request, because no price table holds that model. So the
test path sets no cost ceiling, and :class:`TestTheTestPath` checks that.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from pydantic_ai.usage import RunUsage, UsageLimits

from sodbreak.config import Settings, load_settings
from sodbreak.loop.budget import (
    BudgetExceededError,
    CycleBudget,
    act_limits,
    council_limits,
    rebase_limits,
    repair_limits,
    summary_limits,
    turn_limits,
)
from sodbreak.models.cycle import CONTINUE_LABEL, Cycle, Stage, StageRecord
from sodbreak.models.usage import Usage


@pytest.fixture
def settings(no_config_file: Path) -> Settings:
    """Load the code defaults, with no configuration file in the way.

    :param no_config_file: The temporary working directory, holding no configuration.
    :returns: The resolved settings.
    """
    return load_settings(None)


def cycle_with(*stages: StageRecord) -> Cycle:
    """Build a cycle holding the given stage records.

    :param stages: The records to attach.
    :returns: The cycle.
    """
    return Cycle(id="c-1", project_id="sodbreak", maturity=1, stages=list(stages))


def stage(
    name: Stage,
    *,
    usd: float = 0.0,
    tokens: int = 0,
    index: int = 0,
    turn: int = 0,
) -> StageRecord:
    """Build one stage record with the given spend.

    :param name: Which stage.
    :param usd: Dollars the stage reported.
    :param tokens: Input tokens the stage reported.
    :param index: Position in the cycle.
    :param turn: Which conversational turn wrote it. Zero is an ordinary engine run.
    :returns: The record.
    """
    label = f"{CONTINUE_LABEL}{turn}" if turn else "transcript"
    return StageRecord(
        cycle_id="c-1",
        index=index,
        stage=name,
        usage=Usage(usd=usd, input_tokens=tokens),
        blob_keys={label: f"transcripts/c-1/{index}.jsonl"},
    )


class TestTheCouncilLimits:
    """Every council member inherits one limit object."""

    def test_the_request_limit_is_set_on_purpose(self, settings: Settings) -> None:
        """``request_limit`` defaults to 50, which a five member council nearly reaches."""
        limits = council_limits(settings)
        assert limits.request_limit == settings.budget.act_request_limit

    def test_a_real_run_carries_the_configured_cost_ceiling(self, settings: Settings) -> None:
        limits = council_limits(settings)
        assert limits.cost_limit == Decimal(str(settings.budget.council_run_usd))

    def test_the_cost_ceiling_is_a_decimal(self, settings: Settings) -> None:
        """``UsageLimits.cost_limit`` is a ``Decimal``, and a float silently loses money."""
        assert isinstance(council_limits(settings).cost_limit, Decimal)


class TestTheActLimits:
    """The four values map straight onto harness options."""

    def test_every_ceiling_comes_from_the_budget_table(self, settings: Settings) -> None:
        limits = act_limits(settings)
        assert limits.request_limit == settings.budget.act_request_limit
        assert limits.tool_calls_limit == settings.budget.act_tool_calls_limit
        assert limits.cost_limit == Decimal(str(settings.budget.act_run_usd))

    def test_no_token_ceiling_without_one_asked_for(self, settings: Settings) -> None:
        """The dollar ceiling already bounds a priced model, so this stays off by default."""
        assert act_limits(settings).total_tokens_limit is None

    def test_a_token_ceiling_passes_through(self, settings: Settings) -> None:
        assert act_limits(settings, tokens=1234).total_tokens_limit == 1234

    def test_the_cycle_remainder_wins_when_it_is_smaller(self, settings: Settings) -> None:
        """This is the rule that keeps the cycle total inside ``max_cycle_usd``."""
        limits = act_limits(settings, usd=0.25)
        assert limits.cost_limit == Decimal("0.25")

    def test_the_per_run_ceiling_wins_when_it_is_smaller(self, settings: Settings) -> None:
        """A cycle with plenty left must not hand one run the whole remainder."""
        limits = act_limits(settings, usd=1000.0)
        assert limits.cost_limit == Decimal(str(settings.budget.act_run_usd))

    def test_a_spent_cycle_refuses_to_start_a_run(self, settings: Settings) -> None:
        with pytest.raises(BudgetExceededError, match="no dollars left"):
            act_limits(settings, usd=0.0)

    def test_a_negative_remainder_refuses_too(self, settings: Settings) -> None:
        """Nothing should produce one, and a negative cost limit would read as unlimited."""
        with pytest.raises(BudgetExceededError, match="no dollars left"):
            act_limits(settings, usd=-1.0)


class TestTheRepairLimits:
    """The repair pass reads its own three values, and no cycle remainder."""

    def test_every_ceiling_comes_from_the_repair_values(self, settings: Settings) -> None:
        limits = repair_limits(settings)
        assert limits is not None
        assert limits.request_limit == settings.budget.repair_request_limit
        assert limits.tool_calls_limit == settings.budget.repair_tool_calls_limit
        assert limits.cost_limit == Decimal(str(settings.budget.repair_run_usd))

    def test_the_pass_is_cheaper_than_one_act_run(self, settings: Settings) -> None:
        """The job is smaller, so the defaults say so. This guards an edit to either one."""
        assert settings.budget.repair_run_usd < settings.budget.act_run_usd
        assert settings.budget.repair_request_limit < settings.budget.act_request_limit

    def test_zero_dollars_turns_the_pass_off(self, settings: Settings) -> None:
        """The documented off switch. ``None`` is what the executor reads as "do not run"."""
        settings.budget.repair_run_usd = 0.0
        assert repair_limits(settings) is None

    def test_a_negative_value_turns_it_off_too(self, settings: Settings) -> None:
        """Nothing should produce one, and a negative cost limit would read as unlimited."""
        settings.budget.repair_run_usd = -1.0
        assert repair_limits(settings) is None

    def test_no_token_ceiling_is_set(self, settings: Settings) -> None:
        """No cycle remainder reaches this.

        A token limited Act run always ends unverified, so a remainder would refuse the pass
        in the one case it most wants to serve.
        """
        limits = repair_limits(settings)
        assert limits is not None
        assert limits.total_tokens_limit is None


class TestTheSummaryLimits:
    """The weekly summary paragraph is the smallest model call in the project."""

    def test_both_ceilings_come_from_the_summary_values(self, settings: Settings) -> None:
        limits = summary_limits(settings)
        assert limits is not None
        assert limits.request_limit == settings.budget.summary_request_limit
        assert limits.cost_limit == Decimal(str(settings.budget.summary_run_usd))

    def test_the_paragraph_is_cheaper_than_one_repair_pass(self, settings: Settings) -> None:
        """The job is smaller again, so the defaults say so. This guards an edit to either one."""
        assert settings.budget.summary_run_usd < settings.budget.repair_run_usd
        assert settings.budget.summary_request_limit < settings.budget.repair_request_limit

    def test_zero_dollars_turns_the_model_call_off(self, settings: Settings) -> None:
        """The documented off switch. The comment still goes out with the commit subject."""
        settings.budget.summary_run_usd = 0.0
        assert summary_limits(settings) is None

    def test_a_negative_value_turns_it_off_too(self, settings: Settings) -> None:
        """Nothing should produce one, and a negative cost limit would read as unlimited."""
        settings.budget.summary_run_usd = -1.0
        assert summary_limits(settings) is None

    def test_no_tool_ceiling_is_set(self, settings: Settings) -> None:
        """The summarizer gets no tool, so it cannot run away through one."""
        limits = summary_limits(settings)
        assert limits is not None
        assert limits.tool_calls_limit is None


class TestTheTestPath:
    """A ceiling pydantic-ai cannot enforce is noise, not a guard."""

    def test_a_test_council_carries_no_cost_ceiling(self, settings: Settings) -> None:
        assert council_limits(settings, test_models=True).cost_limit is None

    def test_a_test_act_run_carries_no_cost_ceiling(self, settings: Settings) -> None:
        assert act_limits(settings, test_models=True).cost_limit is None

    def test_a_test_repair_pass_carries_no_cost_ceiling(self, settings: Settings) -> None:
        limits = repair_limits(settings, test_models=True)
        assert limits is not None
        assert limits.cost_limit is None
        assert limits.request_limit == settings.budget.repair_request_limit

    def test_a_test_summary_carries_no_cost_ceiling(self, settings: Settings) -> None:
        limits = summary_limits(settings, test_models=True)
        assert limits is not None
        assert limits.cost_limit is None
        assert limits.request_limit == settings.budget.summary_request_limit

    def test_a_test_act_run_keeps_every_other_ceiling(self, settings: Settings) -> None:
        """Only the price lookup is missing. The loop guard still has to work."""
        limits = act_limits(settings, tokens=99, test_models=True)
        assert limits.request_limit == settings.budget.act_request_limit
        assert limits.tool_calls_limit == settings.budget.act_tool_calls_limit
        assert limits.total_tokens_limit == 99


class TestTheCycleBudget:
    """The layer no single ``UsageLimits`` can see."""

    def test_a_fresh_budget_has_the_whole_allowance(self, settings: Settings) -> None:
        budget = CycleBudget(settings=settings.budget)
        assert budget.remaining_usd() == pytest.approx(settings.budget.max_cycle_usd)
        assert budget.remaining_tokens() == settings.budget.max_cycle_tokens
        assert budget.overspend() is None

    def test_recording_usage_reduces_the_remainder(self, settings: Settings) -> None:
        budget = CycleBudget(settings=settings.budget)
        budget.record(Usage(usd=1.5, input_tokens=100, output_tokens=50))
        assert budget.remaining_usd() == pytest.approx(settings.budget.max_cycle_usd - 1.5)
        assert budget.remaining_tokens() == settings.budget.max_cycle_tokens - 150

    def test_two_records_add_up(self, settings: Settings) -> None:
        budget = CycleBudget(settings=settings.budget)
        budget.record(Usage(usd=1.0))
        budget.record(Usage(usd=2.0))
        assert budget.spent.usd == pytest.approx(3.0)

    def test_the_remainder_floors_at_zero(self, settings: Settings) -> None:
        """A negative remainder would read as an unlimited ceiling downstream."""
        budget = CycleBudget(settings=settings.budget)
        budget.record(Usage(usd=settings.budget.max_cycle_usd * 2))
        assert budget.remaining_usd() == 0.0

    def test_the_dollar_ceiling_names_itself(self, settings: Settings) -> None:
        budget = CycleBudget(settings=settings.budget)
        budget.record(Usage(usd=settings.budget.max_cycle_usd))
        reason = budget.overspend()
        assert reason is not None
        assert "max_cycle_usd" in reason

    def test_the_token_ceiling_names_itself(self, settings: Settings) -> None:
        budget = CycleBudget(settings=settings.budget)
        budget.record(Usage(input_tokens=settings.budget.max_cycle_tokens))
        reason = budget.overspend()
        assert reason is not None
        assert "max_cycle_tokens" in reason

    def test_require_room_raises_the_same_reason(self, settings: Settings) -> None:
        budget = CycleBudget(settings=settings.budget)
        budget.record(Usage(usd=settings.budget.max_cycle_usd))
        with pytest.raises(BudgetExceededError, match="max_cycle_usd"):
            budget.require_room()

    def test_require_room_passes_while_the_cycle_has_room(self, settings: Settings) -> None:
        assert CycleBudget(settings=settings.budget).require_room() is None


class TestTheActRunCount:
    """``max_act_runs`` is a ceiling the harness cannot see, because it spans runs."""

    def test_each_start_counts(self, settings: Settings) -> None:
        budget = CycleBudget(settings=settings.budget)
        budget.start_act_run()
        assert budget.act_runs == 1

    def test_the_ceiling_stops_the_next_run(self, settings: Settings) -> None:
        budget = CycleBudget(settings=settings.budget)
        for _ in range(settings.budget.max_act_runs):
            budget.start_act_run()
        with pytest.raises(BudgetExceededError, match="max_act_runs"):
            budget.start_act_run()

    def test_the_refusal_names_both_numbers(self, settings: Settings) -> None:
        budget = CycleBudget(settings=settings.budget, act_runs=settings.budget.max_act_runs)
        with pytest.raises(BudgetExceededError) as failure:
            budget.start_act_run()
        assert str(settings.budget.max_act_runs) in str(failure.value)


class TestResumingACycle:
    """A restart that resets the counter turns one ceiling into many."""

    def test_the_spend_comes_back_from_the_stage_records(self, settings: Settings) -> None:
        cycle = cycle_with(
            stage(Stage.IMPROVE, usd=2.0, tokens=100),
            stage(Stage.PLAN, usd=3.0, tokens=200, index=1),
        )
        budget = CycleBudget.from_cycle(cycle, settings.budget)
        assert budget.spent.usd == pytest.approx(5.0)
        assert budget.spent.total_tokens == 300

    def test_the_act_run_count_comes_back_too(self, settings: Settings) -> None:
        """One cycle may run Act several times, and each attempt writes its own record."""
        cycle = cycle_with(
            stage(Stage.IMPROVE),
            stage(Stage.PLAN, index=1),
            stage(Stage.ACT, index=2),
            stage(Stage.ACT, index=3),
        )
        assert CycleBudget.from_cycle(cycle, settings.budget).act_runs == 2

    def test_a_cycle_with_no_stage_starts_clean(self, settings: Settings) -> None:
        budget = CycleBudget.from_cycle(cycle_with(), settings.budget)
        assert budget.spent == Usage()
        assert budget.act_runs == 0

    def test_a_turn_does_not_count_as_a_retry(self, settings: Settings) -> None:
        """``max_act_runs`` bounds an autonomous loop, and a person is not a loop."""
        cycle = cycle_with(
            stage(Stage.ACT, index=0),
            stage(Stage.ACT, index=1, turn=1),
            stage(Stage.ACT, index=2, turn=2),
        )
        assert CycleBudget.from_cycle(cycle, settings.budget).act_runs == 1

    def test_a_turn_still_charges_its_spend(self, settings: Settings) -> None:
        """The turn spent the money, so the dollar ceiling still has to see it."""
        cycle = cycle_with(stage(Stage.ACT, usd=4.0, tokens=500, index=0, turn=1))
        budget = CycleBudget.from_cycle(cycle, settings.budget)
        assert budget.spent.usd == pytest.approx(4.0)
        assert budget.spent.total_tokens == 500


class TestTheBudgetForOneTurn:
    """A person's turn reads its own ceiling, because the cycle ceiling refused it.

    ``max_cycle_tokens`` bounds the unattended loop. A cycle that stopped at that ceiling is
    the one a person most wants to continue, so reading it would refuse exactly the turn
    that matters. :meth:`CycleBudget.for_turn` reads ``turn_tokens`` instead.

    The turn is still bounded. ``turn_tokens`` caps it, ``act_run_usd`` caps the run inside
    it, and nothing starts a turn except a person asking for one.
    """

    def test_a_spent_cycle_leaves_the_turn_room(self, settings: Settings) -> None:
        """This is the whole point. A cycle at its ceiling still answers a turn."""
        cycle = cycle_with(stage(Stage.ACT, tokens=settings.budget.max_cycle_tokens))
        budget = CycleBudget.for_turn(cycle, settings.budget)
        assert budget.overspend() is None
        assert budget.remaining_tokens() == settings.budget.turn_tokens

    def test_the_turn_ceiling_replaces_the_cycle_ceiling(self, settings: Settings) -> None:
        """A turn gets ``turn_tokens``, not ``max_cycle_tokens``, on a clean cycle too."""
        budget = CycleBudget.for_turn(cycle_with(), settings.budget)
        assert budget.settings.max_cycle_tokens == settings.budget.turn_tokens

    def test_the_earlier_spend_does_not_count(self, settings: Settings) -> None:
        """Counting it would mean the ceiling covered every turn together."""
        cycle = cycle_with(stage(Stage.ACT, usd=4.0, tokens=500))
        assert CycleBudget.for_turn(cycle, settings.budget).spent == Usage()

    def test_a_spent_cycle_leaves_the_turn_dollars(self, settings: Settings) -> None:
        """A dollar ceiling reached by the loop would refuse the turn at the second wall."""
        cycle = cycle_with(stage(Stage.ACT, usd=settings.budget.max_cycle_usd))
        budget = CycleBudget.for_turn(cycle, settings.budget)
        assert budget.overspend() is None
        assert budget.remaining_usd() == pytest.approx(settings.budget.max_cycle_usd)

    def test_the_run_inside_the_turn_stays_capped(self, settings: Settings) -> None:
        """``act_run_usd`` is what actually bounds the dollars one turn may spend."""
        limits = CycleBudget.for_turn(cycle_with(), settings.budget).act_limits(settings)
        assert limits.cost_limit == Decimal(str(settings.budget.act_run_usd))
        assert limits.total_tokens_limit == settings.budget.turn_tokens

    def test_the_act_run_count_still_comes_across(self, settings: Settings) -> None:
        """A turn runs Act, so the count has to stay right for a later retry."""
        cycle = cycle_with(stage(Stage.ACT), stage(Stage.ACT, index=1))
        assert CycleBudget.for_turn(cycle, settings.budget).act_runs == 2

    def test_a_turn_does_not_count_toward_the_retries(self, settings: Settings) -> None:
        """It reads :meth:`from_cycle`, so the continuation rule holds here too."""
        cycle = cycle_with(stage(Stage.ACT), stage(Stage.ACT, index=1, turn=1))
        assert CycleBudget.for_turn(cycle, settings.budget).act_runs == 1


class TestTheTurnLimits:
    """A carried conversation counts on from its own usage, so a ceiling has to rise.

    Without this the second turn of a long conversation stops before its first request, and
    the run reports a limit it never reached.
    """

    def limits(self) -> UsageLimits:
        """Build one run's ceilings, with every dimension set.

        :returns: The ceilings.
        """
        return UsageLimits(
            request_limit=10,
            tool_calls_limit=20,
            total_tokens_limit=1_000,
            input_tokens_limit=800,
            output_tokens_limit=200,
            cost_limit=Decimal("1.50"),
        )

    def carried(self) -> RunUsage:
        """Build the usage a conversation already holds.

        :returns: The usage.
        """
        return RunUsage(requests=3, tool_calls=4, input_tokens=100, output_tokens=20)

    def test_every_ceiling_rises_by_the_carried_count(self) -> None:
        raised = turn_limits(self.limits(), self.carried())
        assert raised is not None
        assert raised.request_limit == 13
        assert raised.tool_calls_limit == 24
        assert raised.total_tokens_limit == 1_120
        assert raised.input_tokens_limit == 900
        assert raised.output_tokens_limit == 220

    def test_the_cost_ceiling_rises_too(self) -> None:
        """A conversation with no price holds no cost, so the ceiling keeps its value."""
        raised = turn_limits(self.limits(), self.carried())
        assert raised is not None
        assert raised.cost_limit == Decimal("1.50")

    def test_a_carried_cost_adds_on(self) -> None:
        carried = self.carried()
        carried.cost = Decimal("0.25")
        raised = turn_limits(self.limits(), carried)
        assert raised is not None
        assert raised.cost_limit == Decimal("1.75")

    def test_an_unlimited_dimension_stays_unlimited(self) -> None:
        """Adding a count to nothing would invent a ceiling the budget never set."""
        raised = turn_limits(UsageLimits(request_limit=10), self.carried())
        assert raised is not None
        assert raised.total_tokens_limit is None
        assert raised.cost_limit is None

    def test_a_fresh_conversation_changes_nothing(self) -> None:
        limits = self.limits()
        assert turn_limits(limits, RunUsage()) is limits

    def test_no_carried_usage_changes_nothing(self) -> None:
        limits = self.limits()
        assert turn_limits(limits, None) is limits

    def test_an_unlimited_run_stays_unlimited(self) -> None:
        assert turn_limits(None, self.carried()) is None


class TestTheLimitsForTheNextActRun:
    """The join between the two layers."""

    def test_an_almost_spent_cycle_hands_out_its_remainder(self, settings: Settings) -> None:
        budget = CycleBudget(settings=settings.budget)
        budget.record(Usage(usd=settings.budget.max_cycle_usd - 0.5))
        limits = budget.act_limits(settings)
        assert limits.cost_limit == Decimal("0.5")

    def test_the_token_remainder_rides_along(self, settings: Settings) -> None:
        budget = CycleBudget(settings=settings.budget)
        budget.record(Usage(input_tokens=1_000))
        limits = budget.act_limits(settings)
        assert limits.total_tokens_limit == settings.budget.max_cycle_tokens - 1_000

    def test_a_spent_cycle_refuses(self, settings: Settings) -> None:
        budget = CycleBudget(settings=settings.budget)
        budget.record(Usage(usd=settings.budget.max_cycle_usd))
        with pytest.raises(BudgetExceededError):
            budget.act_limits(settings)

    def test_the_test_path_still_drops_the_cost_ceiling(self, settings: Settings) -> None:
        budget = CycleBudget(settings=settings.budget)
        assert budget.act_limits(settings, test_models=True).cost_limit is None


class TestTheRebaseLimits:
    """One conflict resolving round reads its own three values, and no cycle remainder."""

    def test_every_ceiling_comes_from_the_rebase_values(self, settings: Settings) -> None:
        limits = rebase_limits(settings)
        assert limits is not None
        assert limits.request_limit == settings.budget.rebase_request_limit
        assert limits.tool_calls_limit == settings.budget.rebase_tool_calls_limit
        assert limits.cost_limit == Decimal(str(settings.budget.rebase_run_usd))

    def test_zero_dollars_refuses_a_conflict(self, settings: Settings) -> None:
        settings.budget.rebase_run_usd = 0.0
        assert rebase_limits(settings) is None

    def test_a_test_round_carries_no_cost_ceiling(self, settings: Settings) -> None:
        limits = rebase_limits(settings, test_models=True)
        assert limits is not None
        assert limits.cost_limit is None
