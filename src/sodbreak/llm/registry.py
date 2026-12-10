"""Resolve a council role name to a model.

A council member carries a role, such as ``councilor.fast``. The ``[models]`` table in the
configuration maps that role to a pydantic-ai model string, such as
``anthropic:claude-sonnet-5``. No council module names a model, because the sweep tool has to
replace the whole mix from one place.

The registry also supplies the test path. ``sodbreak council run --models test`` builds a
registry that answers every role with a pydantic-ai ``TestModel``. A test and a smoke run then
need no key and no network, and the council code takes no branch for it.

:var TEST_MODEL: The value that selects the test path on the command line.
:var MODEL_STRING_PATTERN: The shape a configured model string has to match.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

from pydantic_ai.models import Model
from pydantic_ai.models.test import TestModel

from sodbreak.config import Settings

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
    ) -> None:
        """Hold the role table.

        :param models: A role name mapped to a model string. Used for a real run.
        :param test_models: A role name mapped to a model instance. Used for a test run. A
            role in this mapping wins over the same role in ``models``.
        """
        self._models = dict(models or {})
        self._test_models = dict(test_models or {})

    @classmethod
    def from_settings(cls, settings: Settings) -> ModelRegistry:
        """Build a registry from the ``[models]`` table.

        :param settings: The resolved configuration.
        :returns: A registry that answers every configured role.
        """
        return cls(models=settings.models)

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

        :param role: The role name.
        :raises UnknownRoleError: The table holds no such role.
        :returns: A model instance on the test path, or a model string otherwise.
        """
        if role in self._test_models:
            return self._test_models[role]
        return self.resolve(role)

    def describe(self) -> dict[str, str]:
        """Return the role table for display.

        ``sodbreak council run`` prints this, so an operator can see which model answered
        which role without reading the configuration file.

        :returns: A role name mapped to a model string.
        """
        return {role: self.resolve(role) for role in self.roles()}
