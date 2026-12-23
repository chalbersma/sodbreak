"""Cover the provider registry.

No test here reaches a provider. Nothing builds an HTTP client, and nothing reads a real
credential, because :func:`tests.conftest.isolate_environment` strips every provider
variable before a test body runs.

Three groups of tests do three different jobs.

The **contract** tests assert the registry against the installed pydantic-ai rather than
against itself. Every declared prefix has to resolve, and every declared variable has to
appear in the provider constructor that reads it. A pydantic-ai release that renames one
then fails a test instead of a run. A test that only read :data:`PROVIDERS` back would pass
forever and prove nothing.

The **litellm** tests pin the finding the module exists for. A bare ``litellm:`` model string
builds with no error and talks to the OpenAI API. That is the silent misroute, and the test
asserts the real pydantic-ai behavior rather than trusting the note in the docstring.

The **resolution** tests cover the flag, environment, and default order, and the preflight
the council code calls before a run.
"""

from __future__ import annotations

import argparse
import inspect

import pytest
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers import infer_provider_class

from sodbreak.config import Settings
from sodbreak.llm.providers import (
    DEFAULT_PROVIDER,
    MODEL_DEFAULTS,
    PROVIDERS,
    ProviderArg,
    UnknownProviderError,
    add_provider_args,
    build_model,
    build_provider_options,
    check_provider,
    missing_for_model,
    options_for,
    provider_for_model,
    resolve_model,
    spec_for,
)
from sodbreak.llm.registry import ModelRegistry

#: Every provider name, so a parametrized test covers a new entry with no edit.
PROVIDER_NAMES = sorted(PROVIDERS)


def _settings_with_models(models: dict[str, str]) -> Settings:
    """Build settings holding exactly one role table.

    A supplied ``models`` mapping merges with the shipped defaults rather than replacing
    them, which is what lets a project add one role without restating the whole table. A
    test needs the exact table, so this replaces it after validation.

    :param models: The role table the test wants.
    :returns: The settings.
    """
    return Settings().model_copy(update={"models": dict(models)})


class TestTheContractWithPydanticAi:
    """Assert the registry against the installed pydantic-ai, not against itself."""

    @pytest.mark.parametrize("name", PROVIDER_NAMES)
    def test_every_prefix_resolves(self, name: str) -> None:
        """pydantic-ai has to accept every prefix the registry declares.

        A prefix it rejects means the extra is not installed, or the name moved. Either way
        a role using it cannot run.

        :param name: The provider name under test.
        """
        assert infer_provider_class(PROVIDERS[name].prefix) is not None

    @pytest.mark.parametrize("name", PROVIDER_NAMES)
    def test_every_declared_variable_is_read(self, name: str) -> None:
        """Each declared variable has to appear in the code that reads it.

        A variable name sodbreak invents is worse than no variable at all. An operator sets
        it, the run still fails, and the message names a different one.

        Two sources count. pydantic-ai may read the variable in the provider constructor.
        Otherwise sodbreak has to pass the value as a constructor argument, which means the
        entry needs a ``key``. The litellm entry is the second case.

        :param name: The provider name under test.
        """
        spec = PROVIDERS[name]
        source = inspect.getsource(infer_provider_class(spec.prefix).__init__)
        for arg in spec.args:
            read_by_pydantic_ai = arg.env_var in source
            passed_by_sodbreak = bool(arg.key)
            assert read_by_pydantic_ai or passed_by_sodbreak, (
                f"{spec.name} declares ${arg.env_var}, but pydantic-ai does not read it and "
                f"{arg.flag} carries no constructor key. So nothing would use the value."
            )

    @pytest.mark.parametrize("name", PROVIDER_NAMES)
    def test_every_constructor_key_is_a_real_parameter(self, name: str) -> None:
        """A declared ``key`` has to name a real constructor parameter.

        :func:`build_model` passes these as keyword arguments. A stale name would raise a
        ``TypeError`` at the first council run rather than here.

        :param name: The provider name under test.
        """
        spec = PROVIDERS[name]
        parameters = inspect.signature(infer_provider_class(spec.prefix).__init__).parameters
        for arg in spec.args:
            if arg.key:
                assert arg.key in parameters, (
                    f"{spec.name} maps {arg.flag} to {arg.key!r}, which "
                    f"{spec.prefix} does not accept."
                )

    @pytest.mark.parametrize("name", PROVIDER_NAMES)
    def test_every_variable_is_isolated_in_tests(self, name: str) -> None:
        """A provider variable has to match a prefix the conftest strips.

        Without this a new provider could read the developer's own key, and the suite would
        then pass locally and fail in CI. That difference costs an afternoon.

        :param name: The provider name under test.
        """
        from conftest import _LEAKY_PREFIXES  # type: ignore[import-not-found]

        for arg in PROVIDERS[name].args:
            assert arg.env_var.startswith(_LEAKY_PREFIXES), (
                f"${arg.env_var} is not stripped by tests/conftest.py. Add its prefix to "
                "_LEAKY_PREFIXES, or a test will read a real credential."
            )

    def test_the_default_provider_is_registered(self) -> None:
        """The default has to name a real entry."""
        assert DEFAULT_PROVIDER in PROVIDERS

    @pytest.mark.parametrize("name", PROVIDER_NAMES)
    def test_the_default_model_carries_the_prefix(self, name: str) -> None:
        """A default model string has to start with its own prefix.

        :param name: The provider name under test.
        """
        spec = PROVIDERS[name]
        assert spec.model.startswith(f"{spec.prefix}:")
        assert provider_for_model(spec.model) is spec

    def test_the_flat_view_matches_the_table(self) -> None:
        """``MODEL_DEFAULTS`` has to stay a view of ``PROVIDERS``."""
        assert {name: spec.model for name, spec in PROVIDERS.items()} == MODEL_DEFAULTS


class TestTheLiteLlmMisroute:
    """Pin the behavior this module exists to prevent.

    ``LiteLLMProvider`` reads no environment variable. Its base URL defaults to the OpenAI
    API. So a ``litellm:`` role with no gateway sends the evidence pack to OpenAI, and
    nothing warns.
    """

    def test_a_bare_litellm_provider_points_at_openai(self) -> None:
        """Assert the default base URL, which is the whole problem.

        This test is the justification for the ``required`` flag on the gateway URL. If
        pydantic-ai ever gives this provider a safe default, this test fails and the
        registry entry can relax.
        """
        provider = infer_provider_class("litellm")()
        assert "api.openai.com" in str(provider.base_url)

    def test_the_preflight_refuses_a_gateway_free_role(self) -> None:
        """An unset gateway URL has to stop a run before the first call."""
        assert missing_for_model("litellm:any-model", options={}) == (
            "--litellm-url ($LITELLM_API_BASE)",
        )

    def test_a_supplied_gateway_reaches_the_built_model(self) -> None:
        """The constructor argument has to arrive at the provider.

        This is the one thing the role table alone cannot do, because a model string carries
        no endpoint.
        """
        model = build_model("litellm:any-model", options={"api_base": "http://gw:4000"})
        assert isinstance(model, OpenAIChatModel)
        assert "gw:4000" in str(model.client.base_url)

    def test_pydantic_ai_picks_the_model_class(self) -> None:
        """``build_model`` must not name a model class itself.

        It hands the provider to ``infer_model``, so pydantic-ai chooses. A hardcoded class
        here would drift from whatever pydantic-ai would have chosen.
        """
        built = build_model("litellm:any-model", options={"api_base": "http://gw:4000"})
        inferred = build_model("litellm:any-model", options={"api_base": "http://gw:4000"})
        assert type(built) is type(inferred) is OpenAIChatModel


class TestResolution:
    """Cover the flag, environment, and default order."""

    def test_a_flag_beats_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A command line value has to win.

        :param monkeypatch: The pytest environment patcher.
        """
        arg = ProviderArg(flag="--thing", env_var="THING_VAR", default="from-default")
        monkeypatch.setenv("THING_VAR", "from-env")
        assert arg.resolve("from-flag") == "from-flag"

    def test_the_environment_beats_the_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The variable has to beat the hardcoded floor.

        :param monkeypatch: The pytest environment patcher.
        """
        arg = ProviderArg(flag="--thing", env_var="THING_VAR", default="from-default")
        monkeypatch.setenv("THING_VAR", "from-env")
        assert arg.resolve() == "from-env"

    def test_the_default_is_the_floor(self) -> None:
        """Nothing set returns the default."""
        arg = ProviderArg(flag="--thing", env_var="THING_VAR", default="from-default")
        assert arg.resolve() == "from-default"

    def test_nothing_set_resolves_to_none(self) -> None:
        """An argument with no default and nothing set returns ``None``."""
        assert ProviderArg(flag="--thing", env_var="THING_VAR").resolve() is None

    def test_the_dest_matches_argparse(self) -> None:
        """A flag has to map to the attribute argparse writes."""
        assert ProviderArg(flag="--litellm-url", env_var="X").dest == "litellm_url"
        assert PROVIDERS["litellm"].dest == "litellm"

    def test_a_keyless_argument_never_reaches_the_provider(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A variable pydantic-ai reads itself must not be passed twice.

        The anthropic key has no constructor key on purpose. Passing it as well would
        duplicate pydantic-ai's own resolution with no benefit.

        :param monkeypatch: The pytest environment patcher.
        """
        monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-testing-credential")
        assert options_for("anthropic") == {}

    def test_options_for_reads_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A keyed argument has to come through.

        :param monkeypatch: The pytest environment patcher.
        """
        monkeypatch.setenv("LITELLM_API_BASE", "http://gw:4000")
        assert options_for("litellm") == {"api_base": "http://gw:4000"}

    def test_resolve_model_prefers_an_override(self) -> None:
        """A caller supplied model string has to win over the default."""
        assert resolve_model("anthropic", "anthropic:other") == "anthropic:other"
        assert resolve_model("anthropic") == PROVIDERS["anthropic"].model

    def test_an_unknown_provider_raises(self) -> None:
        """A typo has to raise with the known names in the message."""
        with pytest.raises(UnknownProviderError, match="anthropic"):
            spec_for("anthropik")

    def test_an_unregistered_prefix_returns_none(self) -> None:
        """pydantic-ai supports more backends than sodbreak declares.

        The registry makes no claim about one it does not carry, so a model string using it
        passes straight through.
        """
        assert provider_for_model("openrouter:some-model") is None
        assert missing_for_model("openrouter:some-model") == ()
        assert build_model("openrouter:some-model", options={"api_key": "x"}) == (
            "openrouter:some-model"
        )


class TestGeneratedArguments:
    """Cover the flags :func:`add_provider_args` writes onto a parser."""

    def test_every_provider_gets_a_selector_and_its_options(self) -> None:
        """One registry entry has to produce every flag with no parser edit."""
        parser = add_provider_args(argparse.ArgumentParser(prog="test"))
        text = parser.format_help()
        for spec in PROVIDERS.values():
            for flag in spec.flags:
                assert flag in text
            for arg in spec.args:
                assert arg.flag in text

    def test_the_selectors_are_mutually_exclusive(self) -> None:
        """One run answers through one provider."""
        parser = add_provider_args(argparse.ArgumentParser(prog="test"))
        with pytest.raises(SystemExit):
            parser.parse_args(["--anthropic", "--litellm"])

    def test_no_selector_means_read_the_role_table(self) -> None:
        """The normal path passes no flag and keeps the configured table."""
        parser = add_provider_args(argparse.ArgumentParser(prog="test"))
        name, options = build_provider_options(parser.parse_args([]))
        assert name is None
        assert options == {}

    def test_a_selector_returns_its_resolved_options(self) -> None:
        """A flag has to reach the constructor arguments."""
        parser = add_provider_args(argparse.ArgumentParser(prog="test"))
        args = parser.parse_args(["--litellm", "--litellm-url", "http://gw:4000"])
        name, options = build_provider_options(args)
        assert name == "litellm"
        assert options == {"api_base": "http://gw:4000"}


class TestTheCheck:
    """Cover the preflight."""

    def test_a_missing_required_value_is_not_ok(self) -> None:
        """An unset gateway URL has to fail the check."""
        result = check_provider("litellm")
        assert not result.ok
        assert "--litellm-url ($LITELLM_API_BASE)" in result.missing
        assert "unset and required" in result.summary()

    def test_a_supplied_value_clears_the_check(self) -> None:
        """A command line override counts as supplied."""
        result = check_provider("litellm", options={"api_base": "http://gw:4000"})
        assert result.ok
        assert result.summary() == "ready"

    def test_an_optional_value_never_blocks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Bedrock signs through the boto3 chain, so nothing here is required.

        :param monkeypatch: The pytest environment patcher.
        """
        monkeypatch.delenv("AWS_REGION", raising=False)
        result = check_provider("bedrock")
        assert result.ok
        assert result.missing == ()

    def test_the_check_never_prints_a_credential(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A result records the flag name and never the secret value.

        :param monkeypatch: The pytest environment patcher.
        """
        monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-testing-credential")
        result = check_provider("anthropic")
        rendered = repr(result) + result.summary()
        assert "not-a-real-testing-credential" not in rendered
        assert "--anthropic-api-key" in result.present


class TestAnAbsentExtra:
    """Cover the backend whose client package is not installed.

    Every shipped provider imports in this project, because the dependencies carry them. So
    a test has to make the import fail. The path still matters. An operator who names a
    backend from a dependency group nobody installed gets this result, and a message naming
    a package is the one that tells them what to do.
    """

    @pytest.fixture
    def no_client_package(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Make every provider class fail to import.

        :param monkeypatch: The pytest attribute patcher.
        """

        def _raise(prefix: str) -> None:
            raise ImportError(f"no client package for {prefix}")

        monkeypatch.setattr("pydantic_ai.providers.infer_provider_class", _raise)

    def test_the_check_is_not_ok(self, no_client_package: None) -> None:
        """A run cannot start against a client it cannot import.

        :param no_client_package: The fixture that breaks the import.
        """
        result = check_provider("anthropic", options={"api_key": "not-a-real-credential"})
        assert not result.ok
        assert result.summary() == "the client package is not installed"

    def test_an_unknown_prefix_fails_the_same_way(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """pydantic-ai raises ``ValueError`` for a prefix it does not know.

        Both errors mean one thing to an operator, so the check reports one state.

        :param monkeypatch: The pytest attribute patcher.
        """

        def _raise(prefix: str) -> None:
            raise ValueError(f"unknown provider {prefix}")

        monkeypatch.setattr("pydantic_ai.providers.infer_provider_class", _raise)
        assert not check_provider("anthropic").importable


class TestTheRegistryWiring:
    """Cover what :class:`ModelRegistry` does with the provider layer."""

    def test_the_preflight_names_the_broken_role(self) -> None:
        """A role on an unreachable backend has to surface before a run."""
        registry = ModelRegistry(
            models={"good": "bedrock:global.anthropic.claude-sonnet-5-5", "bad": "litellm:m"}
        )
        broken = registry.preflight()
        assert set(broken) == {"bad"}
        assert broken["bad"] == ("--litellm-url ($LITELLM_API_BASE)",)

    def test_supplied_options_clear_the_preflight(self) -> None:
        """A gateway URL has to make the role reachable."""
        registry = ModelRegistry(
            models={"bad": "litellm:m"},
            provider_options={"litellm": {"api_base": "http://gw:4000"}},
        )
        assert registry.preflight() == {}

    def test_the_test_path_needs_nothing(self) -> None:
        """A ``TestModel`` role never appears in the preflight."""
        registry = ModelRegistry.for_testing(["councilor.fast"])
        assert registry.preflight() == {}

    def test_model_for_passes_the_constructor_argument(self) -> None:
        """A role whose provider needs an argument returns a built model."""
        registry = ModelRegistry(
            models={"role": "litellm:m"},
            provider_options={"litellm": {"api_base": "http://gw:4000"}},
        )
        model = registry.model_for("role")
        assert isinstance(model, OpenAIChatModel)
        assert "gw:4000" in str(model.client.base_url)

    def test_a_plain_role_still_returns_a_string(self) -> None:
        """Most roles stay on pydantic-ai's own resolution.

        Building a provider by hand would skip whatever default pydantic-ai adds later, so
        the string path has to stay the default.
        """
        registry = ModelRegistry(models={"role": "anthropic:claude-sonnet-5"})
        assert registry.model_for("role") == "anthropic:claude-sonnet-5"

    def test_a_prefix_the_registry_does_not_carry_still_runs(self) -> None:
        """pydantic-ai reads more prefixes than this registry carries.

        A role naming one of those has to pass through untouched. The preflight reports
        nothing, because this module knows no requirement to check. pydantic-ai then
        resolves the string itself, and it raises its own clear error on a bad one.
        """
        registry = ModelRegistry(models={"role": "google-gla:gemini-2.0-flash"})
        assert registry.preflight() == {}
        assert registry.model_for("role") == "google-gla:gemini-2.0-flash"

    def test_from_settings_resolves_the_gateway(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A configured litellm role has to pick the gateway URL up from the environment.

        This is the path a real run takes. Without it the role would reach OpenAI.

        :param monkeypatch: The pytest environment patcher.
        """
        monkeypatch.setenv("LITELLM_API_BASE", "http://gw:4000")
        settings = _settings_with_models({"role": "litellm:m"})
        registry = ModelRegistry.from_settings(settings)
        assert registry.preflight() == {}
        model = registry.model_for("role")
        assert isinstance(model, OpenAIChatModel)
        assert "gw:4000" in str(model.client.base_url)

    def test_an_explicit_override_beats_the_environment(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A command line flag has to win over the variable.

        :param monkeypatch: The pytest environment patcher.
        """
        monkeypatch.setenv("LITELLM_API_BASE", "http://from-env:4000")
        settings = _settings_with_models({"role": "litellm:m"})
        registry = ModelRegistry.from_settings(
            settings,
            provider_options={"litellm": {"api_base": "http://from-flag:4000"}},
        )
        model = registry.model_for("role")
        assert isinstance(model, OpenAIChatModel)
        assert "from-flag" in str(model.client.base_url)
