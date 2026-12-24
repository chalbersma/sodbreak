"""Cover the model layer.

No test here reaches a provider. Every agent run uses pydantic-ai ``TestModel``, which
answers from the output schema and costs nothing. The price tests call ``genai-prices``,
which ships a local price table and makes no request.

One behavior is worth stating before you read the assertions. A role on the test path
resolves to the bare string ``test``, and the price lookup returns ``None`` for it. So a
``TestModel`` run records zero dollars rather than a guess, and a sweep run in CI reports a
cost column of zeros instead of a fake number.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pytest
from pydantic import BaseModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage, UsageLimits

from sodbreak.config import Settings
from sodbreak.llm import (
    TEST_MODEL,
    AgentBuildError,
    ModelRegistry,
    UnknownRoleError,
    build_agent,
    price_for,
    run_agent,
    split_model_string,
    usage_from_run,
)
from sodbreak.llm import usage as usage_module
from sodbreak.llm.agents import AgentRun

#: A model the price table holds. The exact dollar figure is not asserted, because a price
#: table update would then fail the suite for no defect.
PRICED_MODEL = "anthropic:claude-sonnet-5"


class Ballot(BaseModel):
    """A minimal structured output, standing in for a real ballot."""

    level: int
    rationale: str


@dataclass
class FakeResult:
    """A stand-in for an ``AgentRunResult``.

    ``usage`` is a property on the real class, and a test that needs an exact token count
    cannot build a real run. This holds the same attributes the converter reads.
    """

    usage: Any
    messages: list[Any]

    def all_messages(self) -> list[Any]:
        """Return the message list.

        :returns: Every message in the run.
        """
        return self.messages


@dataclass
class FakeUsage:
    """A usage record with a cost the provider reported itself."""

    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost: Decimal | None = None


class TestSplitModelString:
    """Split a model string into a provider and a model reference."""

    def test_a_normal_string_splits(self) -> None:
        """The common case. The price lookup needs the two halves apart."""
        assert split_model_string(PRICED_MODEL) == ("anthropic", "claude-sonnet-5")

    def test_surrounding_space_is_ignored(self) -> None:
        """A TOML value edited by hand may carry a trailing space."""
        assert split_model_string("  anthropic:claude-opus-5-5  ") == (
            "anthropic",
            "claude-opus-5-5",
        )

    def test_the_bare_test_value_passes(self) -> None:
        """pydantic-ai reads ``test`` as TestModel, so the configuration may set it."""
        assert split_model_string(TEST_MODEL) == (TEST_MODEL, TEST_MODEL)

    @pytest.mark.parametrize("value", ["claude-sonnet-5", "", "Anthropic:x", "a:"])
    def test_a_string_with_no_usable_provider_raises(self, value: str) -> None:
        """A missing prefix is a configuration error, so it fails loudly."""
        with pytest.raises(ValueError, match="pydantic-ai model string"):
            split_model_string(value)


class TestTheRegistry:
    """Map a council role to a model."""

    def test_an_empty_registry_knows_no_role(self) -> None:
        """Both constructor arguments are optional, so an empty registry is valid."""
        registry = ModelRegistry()
        assert registry.roles() == []
        assert registry.describe() == {}

    def test_an_unknown_role_raises_and_lists_the_known_ones(self) -> None:
        """The message has to say what is available, or a typo costs a sweep."""
        registry = ModelRegistry({"councilor.deep": PRICED_MODEL})
        with pytest.raises(UnknownRoleError, match=r"councilor\.deep"):
            registry.resolve("councilor.fast")

    def test_an_unknown_role_in_an_empty_registry_says_none(self) -> None:
        """An empty list would read as a truncated message, so the text says ``none``."""
        with pytest.raises(UnknownRoleError, match="none"):
            ModelRegistry().resolve("councilor.fast")

    def test_a_malformed_model_string_raises_at_resolve_time(self) -> None:
        """This fails before the first call rather than during the run."""
        registry = ModelRegistry({"councilor.deep": "claude-sonnet-5"})
        with pytest.raises(ValueError, match="pydantic-ai model string"):
            registry.resolve("councilor.deep")

    def test_a_configured_role_resolves_to_its_string(self) -> None:
        """The happy path for a real run."""
        registry = ModelRegistry({"councilor.deep": PRICED_MODEL})
        assert registry.resolve("councilor.deep") == PRICED_MODEL
        assert registry.model_for("councilor.deep") == PRICED_MODEL
        assert registry.is_test_role("councilor.deep") is False

    def test_from_settings_reads_the_models_table(self) -> None:
        """A real run builds the registry this way and never passes a dictionary."""
        settings = Settings()
        registry = ModelRegistry.from_settings(settings)
        assert set(registry.roles()) == set(settings.models)
        assert registry.resolve("actor") == settings.models["actor"]

    def test_for_testing_answers_every_named_role(self) -> None:
        """A council run under TestModel needs no key and makes no network call."""
        roles = ["councilor.fast", "councilor.deep"]
        registry = ModelRegistry.for_testing(roles)
        assert registry.roles() == sorted(roles)
        for role in roles:
            assert registry.is_test_role(role) is True
            assert registry.resolve(role) == TEST_MODEL
            assert isinstance(registry.model_for(role), TestModel)

    def test_for_testing_shares_one_model_across_the_roles(self) -> None:
        """One instance keeps a scripted reply consistent between members."""
        registry = ModelRegistry.for_testing(["a", "b"])
        assert registry.model_for("a") is registry.model_for("b")

    def test_for_testing_accepts_a_supplied_model(self) -> None:
        """An election test scripts an exact ballot, so it supplies its own model."""
        scripted = TestModel(custom_output_args={"level": 4, "rationale": "fine"})
        registry = ModelRegistry.for_testing(["councilor.fast"], model=scripted)
        assert registry.model_for("councilor.fast") is scripted

    def test_a_test_role_wins_over_a_configured_one(self) -> None:
        """A test that overrides one role must not reach the real provider for it."""
        registry = ModelRegistry(
            {"councilor.deep": PRICED_MODEL},
            test_models={"councilor.deep": TestModel()},
        )
        assert registry.resolve("councilor.deep") == TEST_MODEL
        assert registry.describe() == {"councilor.deep": TEST_MODEL}

    def test_describe_lists_every_role(self) -> None:
        """The council command prints this, so an operator sees which model answered."""
        registry = ModelRegistry({"b": PRICED_MODEL, "a": "anthropic:claude-opus-5-5"})
        assert registry.describe() == {
            "a": "anthropic:claude-opus-5-5",
            "b": PRICED_MODEL,
        }


class TestThePriceLookup:
    """Turn a token count into dollars, or into nothing."""

    def test_a_priced_model_returns_a_positive_cost(self) -> None:
        """The table holds this model, so the lookup succeeds."""
        usage = RunUsage(input_tokens=1000, output_tokens=1000, requests=1)
        price = price_for(usage, PRICED_MODEL)
        assert price is not None
        assert price > 0.0

    def test_the_test_provider_has_no_price(self) -> None:
        """A TestModel run has to record zero dollars rather than a guess."""
        usage = RunUsage(input_tokens=1000, output_tokens=1000, requests=1)
        assert price_for(usage, TEST_MODEL) is None

    def test_an_unknown_model_returns_none(self) -> None:
        """genai-prices raises a LookupError here, and a missing price is not an error."""
        usage = RunUsage(input_tokens=10, output_tokens=10, requests=1)
        assert price_for(usage, "anthropic:no-such-model-exists") is None

    def test_a_malformed_model_string_returns_none(self) -> None:
        """The price lookup is not the place to fail on a configuration error."""
        usage = RunUsage(input_tokens=10, output_tokens=10, requests=1)
        assert price_for(usage, "claude-sonnet-5") is None

    def test_a_calculation_with_no_total_returns_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A price table entry may price only one side of a call.

        ``total_price`` is then absent rather than zero. A caller that read it as a number
        would record a cost of zero and report the lookup as successful.
        """

        class Empty:
            total_price = None

        monkeypatch.setattr(usage_module, "calc_price", lambda *_, **__: Empty())
        assert price_for(RunUsage(requests=1), PRICED_MODEL) is None


class TestTheUsageConverter:
    """Build the domain usage record from a run result."""

    def test_a_reported_cost_wins_over_the_lookup(self) -> None:
        """A provider that states its own cost is the better source."""
        result = FakeResult(
            usage=FakeUsage(
                requests=2,
                input_tokens=100,
                output_tokens=50,
                cache_read_tokens=10,
                cache_write_tokens=5,
                cost=Decimal("1.25"),
            ),
            messages=[],
        )
        record = usage_from_run(result, model=PRICED_MODEL, seconds=1.5)
        assert record.requests == 2
        assert record.input_tokens == 100
        assert record.output_tokens == 50
        assert record.total_tokens == 150
        assert record.cached_tokens == 15
        assert record.usd == pytest.approx(1.25)
        assert record.seconds == pytest.approx(1.5)

    def test_no_reported_cost_falls_back_to_the_lookup(self) -> None:
        """Most providers report tokens and no cost, so the table fills the gap."""
        result = FakeResult(
            usage=FakeUsage(requests=1, input_tokens=1000, output_tokens=1000),
            messages=[],
        )
        record = usage_from_run(result, model=PRICED_MODEL)
        assert record.usd > 0.0

    def test_an_unpriced_model_records_zero_dollars(self) -> None:
        """Zero is the honest value when no price exists. It is not a fake number."""
        result = FakeResult(
            usage=FakeUsage(requests=1, input_tokens=10, output_tokens=10),
            messages=[],
        )
        record = usage_from_run(result, model=TEST_MODEL)
        assert record.usd == 0.0

    def test_a_missing_field_reads_as_zero(self) -> None:
        """RunUsage leaves a cache field unset, and the record must still validate."""
        result = FakeResult(usage=RunUsage(requests=1), messages=[])
        record = usage_from_run(result, model=TEST_MODEL)
        assert record.input_tokens == 0
        assert record.cached_tokens == 0
        assert record.seconds == 0.0

    def test_a_float_cost_converts(self) -> None:
        """A provider may report a float rather than a Decimal."""
        result = FakeResult(usage=FakeUsage(requests=1, cost=0.5), messages=[])  # type: ignore[arg-type]
        assert usage_from_run(result, model=PRICED_MODEL).usd == pytest.approx(0.5)


class TestTheAgentBuilder:
    """Build an agent for one role, and refuse to build a broken one."""

    def test_an_unknown_role_raises_a_build_error(self) -> None:
        """A council names a role, so the failure belongs at build time."""
        registry = ModelRegistry({"councilor.deep": PRICED_MODEL})
        with pytest.raises(AgentBuildError, match=r"councilor\.fast"):
            build_agent(
                "councilor.fast",
                output_type=Ballot,
                instructions="Score it.",
                registry=registry,
            )

    def test_a_malformed_model_string_raises_a_build_error(self) -> None:
        """The two failures look the same to a caller, which is the point of the wrapper."""
        registry = ModelRegistry({"councilor.deep": "claude-sonnet-5"})
        with pytest.raises(AgentBuildError, match="bad model string"):
            build_agent(
                "councilor.deep",
                output_type=Ballot,
                instructions="Score it.",
                registry=registry,
            )

    def test_the_agent_takes_its_name_from_the_role(self) -> None:
        """A log line and a trace read better with the role than with a generic name."""
        registry = ModelRegistry.for_testing(["councilor.fast"])
        agent = build_agent(
            "councilor.fast",
            output_type=Ballot,
            instructions="Score it.",
            registry=registry,
        )
        assert agent.name == "councilor.fast"

    def test_an_explicit_name_wins(self) -> None:
        """Two councils may run one role at once, so a caller can label them apart."""
        registry = ModelRegistry.for_testing(["councilor.fast"])
        agent = build_agent(
            "councilor.fast",
            output_type=Ballot,
            instructions="Score it.",
            registry=registry,
            name="member-3",
            retries=1,
            model_settings={"temperature": 0.0},
        )
        assert agent.name == "member-3"


class TestTheAgentRunner:
    """Run an agent and record what it cost."""

    async def test_a_run_returns_a_validated_output(self) -> None:
        """TestModel answers from the output schema, so the ballot arrives typed."""
        registry = ModelRegistry.for_testing(["councilor.fast"])
        agent = build_agent(
            "councilor.fast",
            output_type=Ballot,
            instructions="Score it.",
            registry=registry,
        )
        run = await run_agent(
            agent,
            "the evidence pack",
            role="councilor.fast",
            registry=registry,
            usage_limits=UsageLimits(request_limit=2),
        )
        assert isinstance(run.output, Ballot)
        assert run.model == TEST_MODEL
        assert run.role == "councilor.fast"
        assert run.usage.requests == 1
        assert run.usage.usd == 0.0
        assert run.usage.seconds >= 0.0
        assert run.messages

    async def test_an_unknown_role_raises_a_build_error(self) -> None:
        """A caller that passes a role the registry never held fails before the call."""
        build_registry = ModelRegistry.for_testing(["councilor.fast"])
        agent = build_agent(
            "councilor.fast",
            output_type=Ballot,
            instructions="Score it.",
            registry=build_registry,
        )
        with pytest.raises(AgentBuildError, match=r"councilor\.missing"):
            await run_agent(
                agent,
                "the evidence pack",
                role="councilor.missing",
                registry=build_registry,
            )

    async def test_a_scripted_model_returns_the_scripted_ballot(self) -> None:
        """This is the seam the election and spread tests build on."""
        scripted = TestModel(custom_output_args={"level": 2, "rationale": "a planted bug"})
        registry = ModelRegistry.for_testing(["councilor.fast"], model=scripted)
        agent = build_agent(
            "councilor.fast",
            output_type=Ballot,
            instructions="Score it.",
            registry=registry,
        )
        run = await run_agent(agent, "pack", role="councilor.fast", registry=registry)
        assert run.output.level == 2
        assert run.output.rationale == "a planted bug"

    def test_a_run_record_defaults_to_no_messages(self) -> None:
        """A cached verdict builds this record with no transcript to attach."""
        from sodbreak.models.usage import Usage

        run: AgentRun[Ballot] = AgentRun(
            output=Ballot(level=3, rationale="cached"),
            usage=Usage(),
            model=TEST_MODEL,
            role="councilor.fast",
        )
        assert run.messages == []
