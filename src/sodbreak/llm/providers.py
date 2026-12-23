"""One registry of model backends, and how to reach each one.

This sits under :mod:`sodbreak.llm.registry` rather than replacing it. Two layers divide the
work, and a council needs both.

The **role table** says which backend fills which council seat. A council names
``councilor.deep`` and never a model. That layer lives in the ``[models]`` configuration.

The **provider registry**, this module, says how to reach a backend at all. It holds the
credential, the endpoint, and the default model per provider. Adding a provider is one entry
in :data:`PROVIDERS`. No CLI module and no council module changes.

Three jobs come out of one table.

1. **Generated flags.** :func:`add_provider_args` writes the selector flags and one option
   per credential onto any parser. Every command then takes the same flags.
2. **A preflight.** :func:`check_provider` reports a missing package, a missing credential,
   and a silent misroute before a run starts. A sweep that discovers an unset key on case 19
   of 25 has already spent the money on the first 18.
3. **A built provider.** :func:`build_model` passes a constructor argument that no
   environment variable supplies.

That third job exists because of one verified behavior, and it is the reason this module
earns its place.

**A bare** ``litellm:`` **model string silently talks to OpenAI.** ``LiteLLMProvider`` reads
no environment variable at all. Its ``base_url`` defaults to ``https://api.openai.com/v1/``.
So ``litellm:my-model`` builds with no error and no warning, and it then sends the evidence
pack to OpenAI rather than to the self hosted gateway the operator intended. Before this
module, ``.envrc.example`` named ``LITELLM_API_BASE`` as though pydantic-ai read it. Nothing
read it. :data:`PROVIDERS` marks the gateway URL required, and :func:`check_provider` refuses
the run when it is unset.

Every other provider fails loudly, which is the good case. ``anthropic:``, ``fireworks:``,
and ``ollama:`` each raise ``UserError`` naming the exact variable to set. ``required`` still
marks their credentials, because a run cannot start without one. The preflight earns its
place for them in a different way. It checks every role at once and before the first call
rather than one role per failed run.

Every environment variable below was read out of the installed pydantic-ai provider class
rather than assumed. ``tests/test_llm_providers.py`` asserts that against pydantic-ai itself,
so a later release that renames one fails a test rather than a run.

:var PROVIDERS: Every backend sodbreak knows how to reach, keyed by name.
:var DEFAULT_PROVIDER: The provider a command selects when it needs one and none is named.
:var MODEL_DEFAULTS: A flat provider to model string view, for a caller that resolves itself.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - imported for typing only
    import argparse

    from pydantic_ai.models import Model

__all__ = [
    "DEFAULT_PROVIDER",
    "MODEL_DEFAULTS",
    "PROVIDERS",
    "ProviderArg",
    "ProviderCheck",
    "ProviderSpec",
    "UnknownProviderError",
    "add_provider_args",
    "build_model",
    "build_provider_options",
    "check_provider",
    "missing_for_model",
    "options_for",
    "provider_for_model",
    "resolve_model",
    "spec_for",
]


class UnknownProviderError(KeyError):
    """A caller named a provider the registry does not hold.

    This raises before any model call, like :class:`sodbreak.llm.registry.UnknownRoleError`
    does for a role.
    """


@dataclass(frozen=True, slots=True)
class ProviderArg:
    """One credential or endpoint a provider reads.

    Three sources resolve in one order. A command line flag wins. The environment comes next.
    The ``default`` value is the floor.

    :ivar flag: The command line option, such as ``--ollama-url``.
    :ivar env_var: The variable that supplies it, such as ``OLLAMA_BASE_URL``.
    :ivar key: The provider constructor keyword this value becomes, such as ``api_base``. An
        empty string means pydantic-ai reads the variable itself, so nothing is passed. Only
        an argument with a key can reach a provider through :func:`build_model`.
    :ivar default: The value used when neither the flag nor the variable holds one.
    :ivar secret: Whether the value is a credential. A secret never prints.
    :ivar required: Whether a run can start without this value. This marks what a run needs,
        not how loudly it fails without it. An absent Anthropic key raises a clear error, and
        an absent LiteLLM endpoint misroutes in silence. Both are required, because neither
        one lets a run finish.
    :ivar help: One line for the generated help output.
    """

    flag: str
    env_var: str
    key: str = ""
    default: str | None = None
    secret: bool = False
    required: bool = False
    help: str = ""

    @property
    def dest(self) -> str:
        """Return the argparse destination for this flag.

        ``--ollama-url`` becomes ``ollama_url``.

        :returns: The attribute name argparse writes.
        """
        return self.flag.lstrip("-").replace("-", "_")

    def resolve(self, value: str | None = None) -> str | None:
        """Resolve this argument from a flag value, then the environment, then the default.

        :param value: The command line value, when the caller passed one.
        :returns: The resolved value, or ``None`` when nothing supplies one.
        """
        if value:
            return value
        return os.environ.get(self.env_var) or self.default


@dataclass(frozen=True, slots=True)
class ProviderSpec:
    """One model backend sodbreak knows how to reach.

    :ivar name: The registry key, such as ``fireworks``.
    :ivar flags: The short and long selector flags, such as ``("-F", "--fireworks")``.
    :ivar prefix: The pydantic-ai model prefix. ``infer_provider_class`` has to accept it.
    :ivar model: A default model string for this provider, as ``prefix:model``.
    :ivar help: One line for the selector flag.
    :ivar args: Every credential and endpoint the provider reads. Each one says whether a run
        needs it.
    :ivar notes: An operational caveat the other fields cannot carry. Keep this to what
        changes an operator's action. The command prints it on a failure, so design
        rationale belongs in this module's own docstring instead.
    """

    name: str
    flags: tuple[str, str]
    prefix: str
    model: str
    help: str
    args: tuple[ProviderArg, ...] = ()
    notes: str = ""

    @property
    def dest(self) -> str:
        """Return the argparse destination for the selector flag.

        :returns: The attribute name argparse writes, such as ``fireworks``.
        """
        return self.flags[1].lstrip("-").replace("-", "_")


#: Every backend sodbreak knows how to reach.
PROVIDERS: dict[str, ProviderSpec] = {
    "anthropic": ProviderSpec(
        name="anthropic",
        flags=("-A", "--anthropic"),
        prefix="anthropic",
        model="anthropic:claude-sonnet-5",
        help="Use Anthropic directly.",
        args=(
            ProviderArg(
                flag="--anthropic-api-key",
                env_var="ANTHROPIC_API_KEY",
                secret=True,
                required=True,
                help="The Anthropic API key.",
            ),
        ),
    ),
    "fireworks": ProviderSpec(
        name="fireworks",
        flags=("-F", "--fireworks"),
        prefix="fireworks",
        model="fireworks:deepseek-v3",
        help="Use Fireworks AI, which serves the open weight models.",
        args=(
            ProviderArg(
                flag="--fireworks-api-key",
                env_var="FIREWORKS_API_KEY",
                secret=True,
                required=True,
                help="The Fireworks AI API key.",
            ),
        ),
    ),
    "ollama": ProviderSpec(
        name="ollama",
        flags=("-O", "--ollama"),
        prefix="ollama",
        model="ollama:gemma3",
        help="Use a local or self hosted Ollama server, which costs nothing per call.",
        args=(
            ProviderArg(
                flag="--ollama-url",
                env_var="OLLAMA_BASE_URL",
                key="base_url",
                required=True,
                help="The Ollama server, such as http://localhost:11434/v1.",
            ),
            ProviderArg(
                flag="--ollama-api-key",
                env_var="OLLAMA_API_KEY",
                key="api_key",
                secret=True,
                help="Only a proxied Ollama needs a key. A local server needs none.",
            ),
        ),
        notes=(
            "This provider has no base URL default and raises a clear error without one. "
            "An unset key is fine, because the provider substitutes a placeholder for a "
            "local server. The default model names a tag rather than a published model, so "
            "confirm it with `ollama list`. An absent tag fails at the first call."
        ),
    ),
    "litellm": ProviderSpec(
        name="litellm",
        flags=("-L", "--litellm"),
        prefix="litellm",
        model="litellm:sodbreak-default",
        help="Use a self hosted LiteLLM gateway, which fronts several providers at once.",
        args=(
            ProviderArg(
                flag="--litellm-url",
                env_var="LITELLM_API_BASE",
                key="api_base",
                required=True,
                help="The gateway base URL, such as http://litellm.internal:4000.",
            ),
            ProviderArg(
                flag="--litellm-api-key",
                env_var="LITELLM_API_KEY",
                key="api_key",
                secret=True,
                help="The gateway key, when the gateway asks for one.",
            ),
        ),
        notes=(
            "This provider reads no environment variable, and its base_url defaults to "
            "https://api.openai.com/v1/. So an unset endpoint does not fail. It sends the "
            "evidence pack to OpenAI instead of to the gateway. api_base is required here "
            "for that reason, and the model string alone can never carry it."
        ),
    ),
    "bedrock": ProviderSpec(
        name="bedrock",
        flags=("-B", "--bedrock"),
        prefix="bedrock",
        model="bedrock:global.anthropic.claude-sonnet-5-5",
        help="Use AWS Bedrock, which bills through the account sodbreak already uses.",
        args=(
            ProviderArg(
                flag="--bedrock-region",
                env_var="AWS_REGION",
                key="region_name",
                help="The region that serves the model.",
            ),
            ProviderArg(
                flag="--bedrock-token",
                env_var="AWS_BEARER_TOKEN_BEDROCK",
                secret=True,
                help="A bearer token. Leave it unset to sign with the boto3 chain instead.",
            ),
        ),
        notes=(
            "With no bearer token this signs with SigV4 through the ordinary boto3 "
            "credential chain. So AWS_PROFILE and EKS Pod Identity both work with no extra "
            "configuration, which is why neither argument is required. The provider itself "
            "does not read AWS_REGION. boto3 does, so the region works either way, and the "
            "flag passes it as region_name for a one-off run against another region."
        ),
    ),
}

#: The provider a command selects when it needs one and the operator named none. Anthropic
#: holds the seat because the shipped ``[models]`` table already points most roles there.
DEFAULT_PROVIDER = "anthropic"

#: A flat provider to model string view, for a caller that resolves the model itself.
MODEL_DEFAULTS: dict[str, str] = {name: spec.model for name, spec in PROVIDERS.items()}


@dataclass(frozen=True, slots=True)
class ProviderCheck:
    """What a preflight found for one provider.

    :ivar provider: The provider name.
    :ivar importable: Whether pydantic-ai can build the client.
    :ivar missing: Every required argument that nothing supplies.
    :ivar present: Every argument that resolved, by flag name. A secret records the flag name
        alone and never the value.
    :ivar notes: The spec's own note, copied for display.
    """

    provider: str
    importable: bool
    missing: tuple[str, ...] = ()
    present: tuple[str, ...] = ()
    notes: str = ""

    @property
    def ok(self) -> bool:
        """Report whether a run against this provider can start.

        :returns: True when the client builds and every required argument resolved.
        """
        return self.importable and not self.missing

    def summary(self) -> str:
        """Return one line describing the result.

        :returns: A short, printable status.
        """
        if not self.importable:
            return "the client package is not installed"
        if self.missing:
            return f"unset and required: {', '.join(self.missing)}"
        if not self.present:
            return "ready, with no credential set"
        return "ready"


def spec_for(provider: str) -> ProviderSpec:
    """Return one provider spec by name.

    :param provider: The registry key, such as ``fireworks``.
    :raises UnknownProviderError: The registry holds no such provider.
    :returns: The spec.
    """
    try:
        return PROVIDERS[provider]
    except KeyError as exc:
        known = ", ".join(sorted(PROVIDERS))
        raise UnknownProviderError(
            f"no provider named {provider!r}. Known providers: {known}"
        ) from exc


def provider_for_model(model: str) -> ProviderSpec | None:
    """Return the spec whose prefix matches a model string.

    A model string may name a provider this registry does not carry. pydantic-ai supports
    more backends than sodbreak declares, and that is deliberate. The caller then gets
    ``None`` and passes the string straight through.

    :param model: A model string, such as ``fireworks:deepseek-v3``.
    :returns: The matching spec, or ``None``.
    """
    prefix, _, _ = model.strip().partition(":")
    for spec in PROVIDERS.values():
        if spec.prefix == prefix:
            return spec
    return None


def resolve_model(provider: str, model_override: str | None = None) -> str:
    """Return a concrete model string for one provider.

    :param provider: The registry key.
    :param model_override: A caller supplied model string, which wins.
    :raises UnknownProviderError: The registry holds no such provider.
    :returns: The model string.
    """
    if model_override:
        return model_override
    return spec_for(provider).model


def add_provider_args(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Add the selector flags and every provider option to a parser.

    The flags come out of :data:`PROVIDERS`, so a new provider reaches every command at once.
    The selectors sit in a mutually exclusive group, because one run answers through one
    provider.

    This adds no model flag and no role flag. A command owns those, because a council command
    names a role and a connectivity command names a model.

    :param parser: The parser or subparser to extend.
    :returns: The same parser.
    """
    selectors = parser.add_argument_group(
        "provider selection",
        "Pick one backend. With no flag the command reads the configured [models] table.",
    )
    group = selectors.add_mutually_exclusive_group(required=False)
    for spec in PROVIDERS.values():
        short, long = spec.flags
        group.add_argument(short, long, action="store_true", help=spec.help)

    options = parser.add_argument_group(
        "provider credentials",
        (
            "Each option falls back to its environment variable, which direnv populates from "
            ".envrc. Pass a flag only to override one for a single run."
        ),
    )
    for spec in PROVIDERS.values():
        for arg in spec.args:
            options.add_argument(
                arg.flag,
                default=None,
                metavar="VALUE",
                help=f"{arg.help} Falls back to ${arg.env_var}.",
            )
    return parser


def build_provider_options(args: argparse.Namespace) -> tuple[str | None, dict[str, Any]]:
    """Return the selected provider and its resolved constructor arguments.

    The returned name is ``None`` when no selector flag was passed. A caller then keeps
    reading the configured ``[models]`` table, which is the normal path. A selector flag is
    for a one-off run against one backend.

    Only an argument carrying a ``key`` lands in the mapping. An argument with no key names a
    variable pydantic-ai reads itself, so passing it again would duplicate the resolution.

    :param args: Parsed arguments, from a parser :func:`add_provider_args` extended.
    :returns: The provider name or ``None``, and the constructor arguments.
    """
    selected: str | None = None
    for name, spec in PROVIDERS.items():
        if getattr(args, spec.dest, False):
            selected = name
            break
    if selected is None:
        return None, {}

    return selected, options_for(selected, args)


def options_for(provider: str, args: argparse.Namespace | None = None) -> dict[str, Any]:
    """Resolve the constructor arguments for one provider.

    :param provider: The registry key.
    :param args: Parsed arguments, when a command line supplied an override.
    :raises UnknownProviderError: The registry holds no such provider.
    :returns: The constructor arguments, holding only the values that resolved.
    """
    spec = spec_for(provider)
    options: dict[str, Any] = {}
    for arg in spec.args:
        if not arg.key:
            continue
        override = getattr(args, arg.dest, None) if args is not None else None
        value = arg.resolve(override)
        if value:
            options[arg.key] = value
    return options


def check_provider(
    provider: str,
    *,
    options: dict[str, Any] | None = None,
) -> ProviderCheck:
    """Report whether a run against one provider can start.

    This makes no network call and reads no credential value. It answers two questions that
    otherwise surface during a run. Can pydantic-ai build the client? Does every required
    argument resolve?

    :param provider: The registry key.
    :param options: Constructor arguments the caller already resolved. A key present here
        counts as supplied, so a command line override is honored.
    :raises UnknownProviderError: The registry holds no such provider.
    :returns: The result.
    """
    spec = spec_for(provider)
    supplied = dict(options or {})

    missing: list[str] = []
    present: list[str] = []
    for arg in spec.args:
        resolved = (supplied.get(arg.key) if arg.key else None) or arg.resolve()
        if resolved:
            present.append(arg.flag)
        elif arg.required:
            missing.append(f"{arg.flag} (${arg.env_var})")

    return ProviderCheck(
        provider=provider,
        importable=_importable(spec),
        missing=tuple(missing),
        present=tuple(present),
        notes=spec.notes,
    )


def missing_for_model(model: str, *, options: dict[str, Any] | None = None) -> tuple[str, ...]:
    """Return every required argument a model string cannot resolve.

    The council code calls this before a run. A role pointing at an unreachable backend then
    fails at build time rather than on the first ballot.

    A model string whose prefix the registry does not carry returns nothing. The registry
    makes no claim about a backend it does not declare.

    :param model: A model string.
    :param options: Constructor arguments the caller already resolved.
    :returns: The missing argument descriptions. Empty means the model is reachable.
    """
    spec = provider_for_model(model)
    if spec is None:
        return ()
    resolved = options if options is not None else options_for(spec.name)
    return check_provider(spec.name, options=resolved).missing


def _importable(spec: ProviderSpec) -> bool:
    """Report whether pydantic-ai can build this provider's client class.

    The check asks pydantic-ai rather than guessing a package name. Its own
    ``infer_provider_class`` raises ``ImportError`` when the extra is absent and
    ``ValueError`` when the prefix is unknown. Both mean the run cannot start.

    :param spec: The provider spec.
    :returns: True when the client class imports.
    """
    from pydantic_ai.providers import infer_provider_class

    try:
        infer_provider_class(spec.prefix)
    except ImportError, ValueError:
        return False
    return True


def build_model(model: str, *, options: dict[str, Any] | None = None) -> Model | str:
    """Return something an ``Agent`` accepts for one model string.

    Most calls return the string unchanged, because pydantic-ai reads the prefix and the
    environment variable itself. That path stays the default, because a hand built provider
    skips pydantic-ai's own resolution and a future provider default with it.

    The string becomes a built model in one case. When the caller supplies a constructor
    argument that no environment variable covers, this builds the provider and hands it to
    ``infer_model``. pydantic-ai then picks the model class, so this module never hardcodes
    one and never drifts from the class pydantic-ai would have chosen.

    :param model: A model string, such as ``litellm:my-model``.
    :param options: Constructor arguments from :func:`build_provider_options`. An empty
        mapping returns the string.
    :returns: A model instance when an argument needs passing, else the string.
    """
    resolved = dict(options or {})
    if not resolved:
        return model

    spec = provider_for_model(model)
    if spec is None:
        return model

    from pydantic_ai.models import infer_model
    from pydantic_ai.providers import infer_provider_class

    provider_class = infer_provider_class(spec.prefix)
    return infer_model(model, provider_factory=lambda _name: provider_class(**resolved))
