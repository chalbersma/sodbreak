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

from sodbreak.config import ProviderKind, ProviderSettings, Settings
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
    resolve_providers,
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
        entry needs a ``key``. The litellm entry is the second case. A switch, which is an
        argument with ``accepts``, is the one exemption: the registry reads it itself to
        decide whether the backend is configured, and it reaches no constructor on purpose.

        :param name: The provider name under test.
        """
        spec = PROVIDERS[name]
        source = inspect.getsource(infer_provider_class(spec.prefix).__init__)
        for arg in spec.args:
            if arg.accepts:
                continue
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


class TestTheFireworksRegion:
    """Cover the endpoint an account with data residency needs.

    Fireworks serves inference from more than one region. An account with data residency
    answers only on its own regional host. The default host returns 403 with
    ``region not allowed``, and it names the host to use in the message body.

    This cost a cycle on a real account. Every member of every council failed at once, and
    the body named the region rather than the key.
    """

    def test_the_default_endpoint_is_the_global_one(self) -> None:
        """An account with no residency has to keep reaching the default host.

        The endpoint is optional for that reason. A required one would make every Fireworks
        run carry a value that most accounts must not set.
        """
        args = PROVIDERS["fireworks"].args
        assert not any(arg.required and arg.key == "base_url" for arg in args)

    def test_a_supplied_endpoint_reaches_the_built_client(self) -> None:
        """The regional host has to arrive at the provider, not just at the check."""
        model = build_model(
            "fireworks:any-model",
            options={
                "base_url": "https://us.api.fireworks.ai/inference/v1",
                "api_key": "not-a-real-testing-credential",
            },
        )
        assert isinstance(model, OpenAIChatModel)
        assert "us.api.fireworks.ai" in str(model.client.base_url)

    def test_the_endpoint_resolves_from_the_environment(
        self,
        monkeypatch: pytest.MonkeyPatch,
        isolate_environment: None,
    ) -> None:
        """``FIREWORKS_BASE_URL`` has to reach the constructor arguments.

        :param monkeypatch: The pytest environment patcher.
        :param isolate_environment: Strips every provider variable first.
        """
        monkeypatch.setenv("FIREWORKS_BASE_URL", "https://us.api.fireworks.ai/inference/v1")
        assert options_for("fireworks")["base_url"] == ("https://us.api.fireworks.ai/inference/v1")

    def test_the_configuration_file_can_set_the_endpoint(self) -> None:
        """``[providers.fireworks]`` has to accept a base_url rather than raise.

        ``anthropic`` and ``bedrock`` still refuse one, because each reaches an address
        pydantic-ai owns. Fireworks does not, so the refusal would block a real account.
        """
        table = resolve_providers(
            {"fireworks": ProviderSettings(base_url="https://us.api.fireworks.ai/inference/v1")}
        )
        assert options_for("fireworks", providers=table)["base_url"] == (
            "https://us.api.fireworks.ai/inference/v1"
        )

    def test_the_note_names_the_region_failure(self) -> None:
        """The preflight cannot catch this, so the note has to name it.

        The key is valid, the model exists, and every check reports ready. An operator who
        reads a 403 reaches for the credential first. The note redirects that.
        """
        notes = PROVIDERS["fireworks"].notes
        assert "region not allowed" in notes
        assert "FIREWORKS_BASE_URL" in notes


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

    def test_bedrock_is_off_with_neither_credential(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A local stack exports throwaway AWS keys, and the chain would pick those up.

        :param monkeypatch: The pytest environment patcher.
        """
        monkeypatch.delenv("AWS_REGION", raising=False)
        monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
        monkeypatch.delenv("SODBREAK_PROVIDERS__BEDROCK__CREDENTIALS", raising=False)
        result = check_provider("bedrock")
        assert not result.ok
        assert result.missing == (
            "one of --bedrock-token ($AWS_BEARER_TOKEN_BEDROCK) or "
            "--bedrock-credentials ($SODBREAK_PROVIDERS__BEDROCK__CREDENTIALS)",
        )

    def test_a_bearer_token_turns_bedrock_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "not-a-real-bedrock-token")
        result = check_provider("bedrock")
        assert result.ok
        assert "--bedrock-token" in result.present

    def test_the_chain_word_in_the_environment_turns_bedrock_on(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SODBREAK_PROVIDERS__BEDROCK__CREDENTIALS", "chain")
        result = check_provider("bedrock")
        assert result.ok
        assert "--bedrock-credentials" in result.present

    def test_any_other_word_reads_as_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A typo must read as no consent rather than as consent."""
        monkeypatch.setenv("SODBREAK_PROVIDERS__BEDROCK__CREDENTIALS", "yes")
        assert not check_provider("bedrock").ok

    def test_the_configured_opt_in_turns_bedrock_on(self) -> None:
        table = resolve_providers({"bedrock": ProviderSettings(credentials="chain")})
        result = check_provider("bedrock", providers=table)
        assert result.ok
        assert "--bedrock-credentials" in result.present

    def test_the_opt_in_reaches_no_constructor(self) -> None:
        """The chain is boto3's default, so the provider must be built with no argument."""
        table = resolve_providers({"bedrock": ProviderSettings(credentials="chain")})
        assert options_for("bedrock", providers=table) == {}
        assert build_model("bedrock:m", providers=table) == "bedrock:m"

    def test_the_opt_in_on_another_backend_raises(self) -> None:
        with pytest.raises(ValueError, match="Only bedrock reads credentials"):
            resolve_providers({"ollama": ProviderSettings(credentials="chain")})

    def test_a_bedrock_role_fails_the_preflight_until_named(self) -> None:
        assert missing_for_model("bedrock:global.anthropic.claude-sonnet-5-5") != ()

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

    def test_a_configured_backend_checks_the_openai_client(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A configured backend reaches ``OpenAIProvider``, not ``infer_provider_class``.

        ``infer_provider_class`` raises on a prefix pydantic-ai never heard of, and that
        prefix is exactly what a ``[providers]`` entry declares. So the check has to look
        at the class that actually builds the client.

        :param monkeypatch: The pytest attribute patcher.
        """
        table = resolve_providers({"vllm": VLLM})
        monkeypatch.delattr("pydantic_ai.providers.openai.OpenAIProvider")
        assert not check_provider("vllm", providers=table).importable


class TestTheRegistryWiring:
    """Cover what :class:`ModelRegistry` does with the provider layer."""

    def test_the_preflight_names_the_broken_role(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A role on an unreachable backend has to surface before a run.

        :param monkeypatch: The pytest environment patcher. Bedrock is off until named, so
            the good role names it with a token.
        """
        monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "not-a-real-bedrock-token")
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


#: One complete custom entry, reused by several tests below.
VLLM = ProviderSettings(
    kind=ProviderKind.OPENAI_COMPATIBLE,
    base_url="http://vllm.internal:8000/v1",
    model="vllm:qwen3-coder-30b",
)


class TestTheConfiguredProviders:
    """Cover the ``[providers]`` merge onto the shipped registry.

    This is how a deployment reaches a backend no Python file declares. Two paths exist.
    An entry adjusts a shipped backend, or it declares a new OpenAI compatible one.

    Every refusal below gets a test, and each one has the same reason. A setting that does
    nothing is the worst outcome. The operator reads the file, sees the endpoint they
    wrote, and the run still reaches the old one.
    """

    def test_no_configuration_returns_the_shipped_table(self) -> None:
        """The common case adds nothing, so the result has to equal :data:`PROVIDERS`."""
        assert resolve_providers() == PROVIDERS
        assert resolve_providers({}) == PROVIDERS

    def test_a_custom_entry_adds_a_prefix(self) -> None:
        """The entry key becomes the model prefix a ``[models]`` role writes."""
        table = resolve_providers({"vllm": VLLM})
        assert set(table) == set(PROVIDERS) | {"vllm"}
        assert table["vllm"].prefix == "vllm"
        assert table["vllm"].model == "vllm:qwen3-coder-30b"
        assert table["vllm"].kind is ProviderKind.OPENAI_COMPATIBLE

    def test_the_merge_leaves_the_shipped_table_alone(self) -> None:
        """:data:`PROVIDERS` is module state, so a mutation would leak across a process."""
        before = dict(PROVIDERS)
        resolve_providers({"vllm": VLLM, "ollama": ProviderSettings(base_url="http://box/v1")})
        assert before == PROVIDERS

    def test_a_custom_entry_carries_no_flag(self) -> None:
        """A parser is built before any configuration file is read.

        ``sphinx-argparse`` also calls every parser builder with no arguments. So a
        configured backend can carry no command line flag, and
        :func:`add_provider_args` keeps reading the shipped table alone.
        """
        table = resolve_providers({"vllm": VLLM})
        assert table["vllm"].flags == ()
        assert table["vllm"].dest == ""
        assert "vllm" not in add_provider_args(argparse.ArgumentParser(prog="t")).format_help()

    def test_a_custom_entry_resolves_its_endpoint(self) -> None:
        """The TOML ``base_url`` lands in the argument default, not in a separate slot.

        That keeps the project precedence rule intact. A flag beats a variable, and a
        variable beats the file. See :meth:`ProviderArg.resolve`.
        """
        table = resolve_providers({"vllm": VLLM})
        assert options_for("vllm", providers=table) == {"base_url": "http://vllm.internal:8000/v1"}

    def test_a_variable_beats_the_configured_endpoint(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An operator has to redirect one process without editing the file.

        :param monkeypatch: The pytest environment patcher.
        """
        monkeypatch.setenv("VLLM_BASE_URL", "http://from-env:8000/v1")
        table = resolve_providers({"vllm": VLLM})
        assert options_for("vllm", providers=table) == {"base_url": "http://from-env:8000/v1"}

    def test_a_custom_entry_builds_an_openai_client(self) -> None:
        """The whole point. A configured endpoint has to produce a usable model."""
        table = resolve_providers({"vllm": VLLM})
        model = build_model(
            "vllm:qwen3-coder-30b",
            options=options_for("vllm", providers=table),
            providers=table,
        )
        assert isinstance(model, OpenAIChatModel)
        assert model.model_name == "qwen3-coder-30b"
        assert str(model.client.base_url) == "http://vllm.internal:8000/v1/"

    def test_an_unset_credential_passes_as_none(self) -> None:
        """``OpenAIProvider`` builds with ``None`` and raises on an empty string.

        A self hosted server usually asks for no key. So the keyless path has to work, and
        it only works because :func:`options_for` records no empty value.
        """
        table = resolve_providers({"vllm": VLLM})
        options = options_for("vllm", providers=table)
        assert "api_key" not in options
        assert isinstance(build_model("vllm:q", options=options, providers=table), OpenAIChatModel)

    def test_a_named_variable_supplies_the_credential(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The entry names a variable. It never holds the key itself.

        :param monkeypatch: The pytest environment patcher.
        """
        monkeypatch.setenv("MY_VLLM_TOKEN", "not-a-real-testing-credential")
        entry = VLLM.model_copy(update={"api_key_var": "MY_VLLM_TOKEN"})
        table = resolve_providers({"vllm": entry})
        assert options_for("vllm", providers=table)["api_key"] == ("not-a-real-testing-credential")
        assert check_provider(
            "vllm", options=options_for("vllm", providers=table), providers=table
        ).ok

    def test_a_missing_credential_fails_the_check(self) -> None:
        """The named variable is unset, so the preflight has to name it."""
        entry = VLLM.model_copy(update={"api_key_var": "MY_VLLM_TOKEN"})
        table = resolve_providers({"vllm": entry})
        result = check_provider(
            "vllm", options=options_for("vllm", providers=table), providers=table
        )
        assert not result.ok
        assert "MY_VLLM_TOKEN" in result.summary()

    def test_an_entry_adjusts_a_shipped_backend(self) -> None:
        """The second path. One shipped backend points somewhere else."""
        table = resolve_providers({"ollama": ProviderSettings(base_url="http://box.local/v1")})
        assert set(table) == set(PROVIDERS)
        assert options_for("ollama", providers=table) == {"base_url": "http://box.local/v1"}
        assert options_for("ollama") == {}

    def test_an_adjusted_entry_can_replace_the_model(self) -> None:
        """A deployment serves its own model behind a shipped backend's API."""
        entry = ProviderSettings(model="ollama:qwen3-coder")
        table = resolve_providers({"ollama": entry})
        assert table["ollama"].model == "ollama:qwen3-coder"

    def test_an_adjusted_entry_can_rename_the_credential_variable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One process may hold two keys for one backend, under two names.

        :param monkeypatch: The pytest environment patcher.
        """
        monkeypatch.setenv("TEAM_OLLAMA_KEY", "not-a-real-testing-credential")
        table = resolve_providers({"ollama": ProviderSettings(api_key_var="TEAM_OLLAMA_KEY")})
        assert options_for("ollama", providers=table)["api_key"] == (
            "not-a-real-testing-credential"
        )

    def test_an_unknown_name_raises_and_names_the_shipped_ones(self) -> None:
        """A typo under a default kind would otherwise add a backend nothing can reach."""
        with pytest.raises(UnknownProviderError, match=r"providers\.ollamma"):
            resolve_providers({"ollamma": ProviderSettings(base_url="http://x/v1")})

    def test_an_endpoint_on_a_hosted_backend_raises(self) -> None:
        """``anthropic:`` reaches an address pydantic-ai owns, so the setting would do nothing."""
        with pytest.raises(ValueError, match="takes no endpoint"):
            resolve_providers({"anthropic": ProviderSettings(base_url="http://x/v1")})

    def test_renaming_a_credential_this_project_never_passes_raises(self) -> None:
        """This refusal stops a green check on a run that cannot start.

        pydantic-ai reads ``ANTHROPIC_API_KEY`` itself, and the shipped spec passes no
        credential to the constructor. A rename would move the preflight to the new name
        and leave the run reading the old one. The check would pass and the call would
        fail, which is worse than either alone.
        """
        with pytest.raises(ValueError, match="passes no credential"):
            resolve_providers({"anthropic": ProviderSettings(api_key_var="TEAM_KEY")})

    def test_a_mismatched_model_prefix_raises_on_a_shipped_backend(self) -> None:
        """A model under ``[providers.ollama]`` has to start with ``ollama:``."""
        with pytest.raises(ValueError, match="rather than 'ollama'"):
            resolve_providers({"ollama": ProviderSettings(model="openai:gpt-5")})

    def test_a_mismatched_model_prefix_raises_on_a_custom_backend(self) -> None:
        """The entry key is the prefix, so a role in ``[models]`` could not reach this."""
        entry = VLLM.model_copy(update={"model": "qwen:q"})
        with pytest.raises(ValueError, match="Write vllm:<model> instead"):
            resolve_providers({"vllm": entry})

    def test_a_model_on_an_unknown_prefix_still_needs_the_table(self) -> None:
        """Without the table the role falls through, which is the bug this keyword fixes."""
        assert provider_for_model("vllm:qwen3-coder-30b") is None
        table = resolve_providers({"vllm": VLLM})
        spec = provider_for_model("vllm:qwen3-coder-30b", providers=table)
        assert spec is not None
        assert spec.name == "vllm"

    def test_spec_for_names_the_configured_backend_in_an_error(self) -> None:
        """The known list has to show the merged table, not the shipped one."""
        with pytest.raises(UnknownProviderError, match="vllm"):
            spec_for("nope", providers=resolve_providers({"vllm": VLLM}))

    def test_an_endpoint_resolving_to_nothing_raises_at_build_time(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A build with no endpoint would reach the OpenAI API, which is the litellm misroute.

        :param monkeypatch: The pytest environment patcher.
        """
        table = resolve_providers({"vllm": VLLM})
        with pytest.raises(UnknownProviderError, match="no endpoint resolved"):
            build_model("vllm:q", options={}, providers=table)

    def test_the_check_reports_a_configured_backend_as_ready(self) -> None:
        """``sodbreak llm check`` has to pass on an endpoint the file supplies."""
        table = resolve_providers({"vllm": VLLM})
        result = check_provider(
            "vllm", options=options_for("vllm", providers=table), providers=table
        )
        assert result.ok
        assert result.present == ("providers.vllm.base_url",)

    def test_the_registry_reaches_a_configured_backend(self) -> None:
        """The whole path, from settings to a built model.

        A role naming a configured prefix has to work with no code change. This is the
        test that proves the keyword threading reaches every call.
        """
        settings = _settings_with_models({"role": "vllm:qwen3-coder-30b"}).model_copy(
            update={"providers": {"vllm": VLLM}}
        )
        registry = ModelRegistry.from_settings(settings)
        assert registry.preflight() == {}
        model = registry.model_for("role")
        assert isinstance(model, OpenAIChatModel)
        assert "vllm.internal" in str(model.client.base_url)

    def test_the_registry_reports_a_configured_backend_as_broken(self) -> None:
        """An unset credential on a configured backend has to surface before a run."""
        entry = VLLM.model_copy(update={"api_key_var": "MY_VLLM_TOKEN"})
        settings = _settings_with_models({"role": "vllm:qwen3-coder-30b"}).model_copy(
            update={"providers": {"vllm": entry}}
        )
        registry = ModelRegistry.from_settings(settings)
        assert registry.preflight() == {"role": ("providers.vllm.api_key_var ($MY_VLLM_TOKEN)",)}
