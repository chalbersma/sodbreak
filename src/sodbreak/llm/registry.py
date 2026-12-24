"""Resolve a council role name to a model.

A council member carries a role, such as ``councilor.fast``. The ``[models]`` table in the
configuration maps that role to a pydantic-ai model string, such as
``anthropic:claude-sonnet-5``. No council module names a model, because the sweep tool has to
replace the whole mix from one place.

The registry also supplies the test path. ``sodbreak council run --models test`` builds a
registry that answers every role with a pydantic-ai ``TestModel``. A test and a smoke run then
need no key and no network, and the council code takes no branch for it.

:mod:`sodbreak.llm.providers` sits under this. That module says how to reach a backend, and
this one says which backend fills a seat. The registry calls it for three things. It merges
the ``[providers]`` configuration over the shipped backends, so a role may name one that no
Python file declares. It passes a constructor argument no environment variable supplies, such
as a LiteLLM gateway URL. And :meth:`ModelRegistry.preflight` reports an unreachable role
before the first call.

:var TEST_MODEL: The value that selects the test path on the command line.
:var MODEL_STRING_PATTERN: The shape a configured model string has to match.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from pydantic_ai.models import Model
from pydantic_ai.models.test import TestModel

from sodbreak.config import Settings
from sodbreak.llm.providers import (
    ProviderSpec,
    build_model,
    missing_for_model,
    options_for,
    provider_for_model,
    resolve_providers,
)

__all__ = [
    "MODEL_STRING_PATTERN",
    "TEST_MODEL",
    "ModelRegistry",
    "UnknownRoleError",
    "split_model_string",
]

#: Pass this as the model name to select pydantic-ai ``TestModel`` for every role.
TEST_MODEL = "test"

#: A model string is ``provider:model``. pydantic-ai reads the prefix itself, which is why
#: ``fireworks:`` and ``litellm:`` need no package of their own.
MODEL_STRING_PATTERN = re.compile(r"^(?P<provider>[a-z0-9_-]+):(?P<model>\S+)$")


class UnknownRoleError(KeyError):
    """A council asked for a role the ``[models]`` table does not hold.

    This raises at council build time rather than at the first model call. A sweep that
    discovers a typo halfway through a grid has already spent the money.
    """


def split_model_string(model: str) -> tuple[str, str]:
    """Split a pydantic-ai model string into its provider and its model reference.

    The cost lookup needs the two halves separately. ``genai-prices`` takes a provider id and
    a model reference, and it raises when it gets one string holding both.

    The bare value ``test`` is the one string with no colon that passes. pydantic-ai reads it
    as ``TestModel``, so the configuration can set a role to ``test`` and a run then costs
    nothing. This returns ``("test", "test")`` for it, and the price lookup skips that
    provider.

    :param model: A model string, such as ``anthropic:claude-sonnet-5``.
    :raises ValueError: The string carries no provider prefix.
    :returns: The provider id and the model reference.
    """
    if model.strip() == TEST_MODEL:
        return TEST_MODEL, TEST_MODEL
    match = MODEL_STRING_PATTERN.match(model.strip())
    if not match:
        raise ValueError(
            f"{model!r} is not a pydantic-ai model string. Write provider:model, such as "
            "anthropic:claude-sonnet-5"
        )
    return match.group("provider"), match.group("model")


class ModelRegistry:
    """One role name to one model, for every role a council may name.

    Build this with :meth:`from_settings` for a real run, or with :meth:`for_testing` for a
    test and a smoke run. The two look identical to the council code.
    """

    def __init__(
        self,
        models: Mapping[str, str] | None = None,
        *,
        test_models: Mapping[str, Model] | None = None,
        provider_options: Mapping[str, Mapping[str, Any]] | None = None,
        providers: Mapping[str, ProviderSpec] | None = None,
    ) -> None:
        """Hold the role table.

        :param models: A role name mapped to a model string. Used for a real run.
        :param test_models: A role name mapped to a model instance. Used for a test run. A
            role in this mapping wins over the same role in ``models``.
        :param provider_options: A provider name mapped to its constructor arguments, from
            :func:`sodbreak.llm.providers.build_provider_options`. An absent provider gets
            the model string unchanged, which is the normal path.
        :param providers: The effective backend table, from
            :func:`sodbreak.llm.providers.resolve_providers`. ``None`` reads the shipped
            backends alone, so a role pointing at a configured backend needs this.
        """
        self._models = dict(models or {})
        self._test_models = dict(test_models or {})
        self._provider_options = {
            name: dict(options) for name, options in (provider_options or {}).items()
        }
        self._providers = dict(providers) if providers is not None else None

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        provider_options: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> ModelRegistry:
        """Build a registry from the ``[models]`` table.

        Every provider the table names gets its options resolved from the environment. That
        is what carries a LiteLLM gateway URL to the provider, because ``LiteLLMProvider``
        reads no variable of its own.

        The ``[providers]`` section merges over the shipped backends first, so a role may
        point at a backend the code never heard of. This resolves that table once and holds
        it, because the merge validates every entry and a per call merge would repeat the
        work for every role.

        :param settings: The resolved configuration.
        :param provider_options: An override per provider, such as a command line flag. It
            replaces the environment resolution for that provider alone.
        :returns: A registry that answers every configured role.
        """
        providers = resolve_providers(settings.providers)
        resolved: dict[str, dict[str, Any]] = {}
        for model in settings.models.values():
            spec = provider_for_model(model, providers=providers)
            if spec is not None and spec.name not in resolved:
                resolved[spec.name] = options_for(spec.name, providers=providers)
        for name, options in (provider_options or {}).items():
            resolved[name] = dict(options)
        return cls(models=settings.models, provider_options=resolved, providers=providers)

    @classmethod
    def for_testing(
        cls,
        roles: Iterable[str],
        *,
        model: Model | None = None,
    ) -> ModelRegistry:
        """Build a registry that answers every named role with a test model.

        Every role shares one model instance by default. A test that needs a different reply
        per role builds the registry with ``test_models`` instead.

        :param roles: The role names the council will ask for.
        :param model: The model to answer with. Defaults to a plain ``TestModel``.
        :returns: A registry that needs no key and makes no network call.
        """
        shared = model if model is not None else TestModel()
        return cls(test_models=dict.fromkeys(roles, shared))

    def is_test_role(self, role: str) -> bool:
        """Report whether a role resolves to a model instance rather than a string.

        :param role: The role name.
        :returns: True when the test path answers this role.
        """
        return role in self._test_models

    def roles(self) -> list[str]:
        """Return every role the registry answers, in order.

        :returns: The role names, sorted.
        """
        return sorted(set(self._models) | set(self._test_models))

    def resolve(self, role: str) -> str:
        """Return the model string for one role.

        :param role: A key from the ``[models]`` table, such as ``councilor.deep``.
        :raises UnknownRoleError: The table holds no such role.
        :raises ValueError: The configured value is not a ``provider:model`` string.
        :returns: The model string.
        """
        if role in self._test_models:
            return TEST_MODEL
        try:
            model = self._models[role]
        except KeyError as exc:
            known = ", ".join(self.roles()) or "none"
            raise UnknownRoleError(
                f"no model configured for role {role!r}. Known roles: {known}"
            ) from exc
        split_model_string(model)
        return model

    def model_for(self, role: str) -> Model | str:
        """Return something an ``Agent`` accepts for one role.

        Most roles return the model string, and pydantic-ai resolves it. A role whose
        provider needs a constructor argument returns a built model instead. See
        :func:`sodbreak.llm.providers.build_model`.

        :param role: The role name.
        :raises UnknownRoleError: The table holds no such role.
        :returns: A model instance on the test path, or a model string otherwise.
        """
        if role in self._test_models:
            return self._test_models[role]
        model = self.resolve(role)
        return build_model(
            model,
            options=self._options_for_model(model),
            providers=self._providers,
        )

    def preflight(self) -> dict[str, tuple[str, ...]]:
        """Report every role that cannot reach its backend.

        This makes no network call and reads no credential value. It checks that each role's
        provider has the arguments it cannot run without. A sweep that finds an unset gateway
        URL on case 19 of 25 has already spent the money on the first 18.

        A role on the test path never appears, because ``TestModel`` needs nothing.

        :returns: A role name mapped to its missing arguments. Empty means every role is
            reachable.
        """
        broken: dict[str, tuple[str, ...]] = {}
        for role in self.roles():
            if role in self._test_models:
                continue
            model = self.resolve(role)
            missing = missing_for_model(
                model,
                options=self._options_for_model(model),
                providers=self._providers,
            )
            if missing:
                broken[role] = missing
        return broken

    def _options_for_model(self, model: str) -> dict[str, Any]:
        """Return the held constructor arguments for a model string's provider.

        :param model: A model string.
        :returns: The arguments, or an empty mapping when the registry holds none.
        """
        spec = provider_for_model(model, providers=self._providers)
        if spec is None:
            return {}
        return dict(self._provider_options.get(spec.name, {}))

    def describe(self) -> dict[str, str]:
        """Return the role table for display.

        ``sodbreak council run`` prints this, so an operator can see which model answered
        which role without reading the configuration file.

        :returns: A role name mapped to a model string.
        """
        return {role: self.resolve(role) for role in self.roles()}
