"""The council seats table, as two pages render it.

Council code names a role and never a model, so one table says what every seat runs and
whether this process can start it. The platform settings page renders the global ``[models]``
table that way. A project settings page renders the same table for one project, where an
owner may have pointed a role elsewhere, and adds where each model came from. Both pages
build their rows here, so a seat reads the same on either page.

A role whose prefix the registry does not carry reports that rather than failing. pydantic-ai
reads more prefixes than sodbreak declares, so the registry makes no claim about one it does
not hold.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sodbreak.config import BudgetSettings
from sodbreak.llm.providers import missing_for_model, options_for, provider_for_model

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Mapping

    from sodbreak.llm.providers import ProviderSpec

__all__ = ["budget_rows", "seat_rows"]


def budget_rows(platform: BudgetSettings, overrides: Mapping[str, object]) -> list[dict[str, Any]]:
    """Resolve every budget ceiling to the value one project runs under, and say where it came from.

    The page used to list the overrides alone, so a project with none read "every ceiling
    reads the global table" and an owner had to open the configuration to learn what that
    meant. This lists every field of ``[budget]`` with the value this project runs under,
    the platform default it replaced when an owner set one, and the sentence the field's
    description carries.

    :param platform: The platform ``[budget]`` table.
    :param overrides: The project's ``budget`` overlay, already validated on the way in.
    :returns: One row per field, in declaration order. Each row carries ``field``,
        ``value``, ``source`` of ``platform`` or ``project``, ``default``, which is the
        platform value when the project replaced it and ``None`` otherwise, and
        ``description``.
    """
    merged = BudgetSettings(**{**platform.model_dump(), **overrides})
    rows: list[dict[str, Any]] = []
    for name, info in BudgetSettings.model_fields.items():
        overridden = name in overrides
        rows.append(
            {
                "field": name,
                "value": getattr(merged, name),
                "source": "project" if overridden else "platform",
                "default": getattr(platform, name) if overridden else None,
                "description": info.description or "",
            }
        )
    return rows


def seat_rows(
    models: Mapping[str, str],
    providers: Mapping[str, ProviderSpec],
    *,
    overrides: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Map every council seat to the model it runs and the backend it lands on.

    With ``overrides`` the table is one project's. Every role in the platform table or the
    overlay lists once, the overlay wins, and each row says which one supplied it.

    :param models: The platform ``[models]`` table.
    :param providers: The effective backend table.
    :param overrides: One project's ``models`` overlay, or ``None`` for the platform page.
    :returns: One row per role, in role order. Each row carries ``role``, ``model``,
        ``backend``, ``state`` of ``pass`` or ``fail``, ``missing`` as the unset required
        options joined by a comma, ``source`` of ``platform`` or ``project``, and
        ``default``, which is the platform model a project override replaced and is empty
        otherwise.
    """
    overlay = dict(overrides or {})
    merged = {**models, **overlay}

    resolved: dict[str, dict[str, Any]] = {}
    for model in merged.values():
        spec = provider_for_model(model, providers=providers)
        if spec is not None and spec.name not in resolved:
            resolved[spec.name] = options_for(spec.name, providers=providers)

    rows: list[dict[str, Any]] = []
    for role, model in sorted(merged.items()):
        spec = provider_for_model(model, providers=providers)
        options = resolved.get(spec.name, {}) if spec is not None else {}
        missing = missing_for_model(model, options=options, providers=providers)
        rows.append(
            {
                "role": role,
                "model": model,
                "backend": spec.name if spec is not None else "not in the registry",
                "state": "fail" if missing else "pass",
                "missing": ", ".join(missing),
                "source": "project" if role in overlay else "platform",
                "default": models.get(role, "") if role in overlay else "",
            }
        )
    return rows
