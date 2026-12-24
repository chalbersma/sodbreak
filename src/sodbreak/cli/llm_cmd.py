"""The ``sodbreak llm`` command.

The command answers three questions an operator asks before a run costs money.

``list``
    Which backends does sodbreak know how to reach, and which variable supplies each
    credential? This makes no network call. It does read the configuration, because the
    ``[providers]`` section can add a backend that no Python file declares.

``check``
    Can a run start? The check reports a missing package and a missing credential. It makes
    no network call and it prints no credential value.

``roles``
    Which provider does each council seat land on? A role that cannot reach its backend
    prints the flag and the variable that would fix it.

``check`` earns its place from one verified behavior. ``LiteLLMProvider`` reads no
environment variable, and its base URL defaults to the OpenAI API. So a ``litellm:`` role
with no gateway URL does not fail. It sends the evidence pack to OpenAI instead. See
:mod:`sodbreak.llm.providers`.
"""

from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

from sodbreak.cli.common import (
    EXIT_OK,
    EXIT_USAGE,
    add_global_arguments,
    settings_from_args,
)

if TYPE_CHECKING:  # pragma: no cover - imported for typing only
    from collections.abc import Mapping

    from sodbreak.llm.providers import ProviderSpec


def get_argparse(
    color: bool = False,
    prog: str = "sodbreak llm",
) -> argparse.ArgumentParser:
    """Build the parser for the llm command.

    :param color: Color the help output. `sphinx-argparse` relies on the ``False`` default.
    :param prog: The program name that the help output shows.
    :returns: The configured parser.
    """
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Inspect the model backends sodbreak can reach. The check reports a missing "
            "package and a missing credential before a run starts, because a sweep that "
            "finds an unset key halfway through a grid has already spent the money. It "
            "makes no network call and it prints no credential value."
        ),
        color=color,
    )
    add_arguments(parser)
    return parser


def add_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Add the llm command arguments to a parser.

    The dispatcher in :mod:`sodbreak.cli.main` calls this against a subparser, so the
    arguments stay defined in one place.

    :param parser: The parser or subparser to extend.
    :returns: The same parser.
    """
    add_global_arguments(parser)
    parser.add_argument(
        "action",
        nargs="?",
        default="check",
        choices=["list", "check", "roles"],
        help=(
            "check reports whether a run can start. "
            "list prints every backend and the variable that supplies each credential. "
            "roles prints the configured role table and the provider each role reaches."
        ),
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help=(
            "Check every known backend rather than only the ones the [models] table names. "
            "An unused backend reporting a missing credential is normal, so the default "
            "checks the configured ones alone."
        ),
    )
    parser.set_defaults(handler=run)
    return parser


def _print_list(providers: Mapping[str, ProviderSpec]) -> None:
    """Print every known backend, its flags, and its credentials.

    A backend the ``[providers]`` section declared prints beside the shipped ones. It shows
    its configuration key where a shipped backend shows a flag, because a parser is built
    before any configuration file is read and so it can carry no flag.

    The source line says where the entry came from, and an argument prints its default. Both
    exist for one reason. An operator who writes an endpoint has to see it here, or they
    cannot tell a setting that took effect from one that did nothing. No shipped argument
    carries a default today, so a printed default comes from the ``[providers]`` section.

    :param providers: The effective backend table.
    """
    from sodbreak.llm.providers import DEFAULT_PROVIDER, PROVIDERS

    for name, spec in providers.items():
        marker = "  (the default)" if name == DEFAULT_PROVIDER else ""
        if name not in PROVIDERS:
            source = "configured"
        elif spec != PROVIDERS[name]:
            source = f"shipped, adjusted by [providers.{name}]"
        else:
            source = "shipped"
        print(f"{name}{marker}")
        print(f"  source  {source}, {spec.kind}")
        if spec.flags:
            print(f"  flags   {', '.join(spec.flags)}")
        print(f"  model   {spec.model}")
        print(f"  purpose {spec.help}")
        for arg in spec.args:
            need = "required" if arg.required else "optional"
            kind = "secret" if arg.secret else "value "
            floor = f"  (default {arg.default})" if arg.default else ""
            print(f"  {need:8} {kind} {arg.flag:26} ${arg.env_var}{floor}")
        if spec.notes:
            print(f"  note    {spec.notes}")
        print()


def _configured_providers(
    models: dict[str, str],
    providers: Mapping[str, ProviderSpec],
) -> list[str]:
    """Return every provider the role table names, in registry order.

    A model string whose prefix the registry does not carry is skipped. pydantic-ai supports
    more backends than sodbreak declares, and a role may use one of those.

    :param models: The ``[models]`` table.
    :param providers: The effective backend table.
    :returns: The provider names.
    """
    from sodbreak.llm.providers import provider_for_model

    found = {
        spec.name
        for model in models.values()
        if (spec := provider_for_model(model, providers=providers)) is not None
    }
    return [name for name in providers if name in found]


def run(args: argparse.Namespace) -> int:
    """Run the llm command.

    :param args: The parsed arguments.
    :returns: A process exit code. ``check`` and ``roles`` return 2 when a run cannot start.
    """
    settings = settings_from_args(args)

    from sodbreak.llm.providers import (
        check_provider,
        options_for,
        provider_for_model,
        resolve_providers,
    )
    from sodbreak.llm.registry import ModelRegistry

    providers = resolve_providers(settings.providers)

    if args.action == "list":
        _print_list(providers)
        return EXIT_OK

    if args.action == "roles":
        registry = ModelRegistry.from_settings(settings)
        broken = registry.preflight()
        table = sorted(registry.describe().items())
        for role, model in table:
            spec = provider_for_model(model, providers=providers)
            backend = spec.name if spec is not None else "not in the registry"
            state = "cannot start" if role in broken else "ready"
            print(f"{role:24} {model:46} {backend:20} {state}")
        if not broken:
            return EXIT_OK

        # Several roles usually share one backend, so one unset key breaks all of them.
        # Group by the missing argument. A list per role would print the same line five
        # times and bury the one fix an operator has to make.
        grouped: dict[tuple[str, ...], list[str]] = {}
        for role, missing in sorted(broken.items()):
            grouped.setdefault(missing, []).append(role)
        print()
        for missing, roles in grouped.items():
            print(f"Set {', '.join(missing)} to reach: {', '.join(roles)}")
        return EXIT_USAGE

    names = list(providers) if args.all else _configured_providers(settings.models, providers)
    if not names:
        print("The [models] table names no backend this registry carries.")
        return EXIT_OK

    failed = False
    for name in names:
        result = check_provider(
            name,
            options=options_for(name, providers=providers),
            providers=providers,
        )
        state = "ok  " if result.ok else "FAIL"
        print(f"{state} {name:12} {result.summary()}")
        if result.present:
            print(f"       set: {', '.join(result.present)}")
        if not result.ok:
            failed = True
            if result.notes:
                print(f"       {result.notes}")
    return EXIT_USAGE if failed else EXIT_OK
