"""The model layer.

Council code names a role and never a model. One table in the configuration then swaps the
whole mix, which is what makes a sweep cheap to run.

Five modules divide the work. :mod:`sodbreak.llm.registry` turns a role name into something
a pydantic-ai ``Agent`` accepts. :mod:`sodbreak.llm.providers` says how to reach the backend
behind that model string. :mod:`sodbreak.llm.agents` builds the agent with a structured
output type, so a ballot arrives validated. :mod:`sodbreak.llm.usage` rolls up the tokens and
the cost of a run. :mod:`sodbreak.llm.authors` names the model in a commit trailer, so a
reader of a diff learns which model wrote it.

The registry and the providers answer two different questions. The registry answers which
backend fills a council seat. The providers answer how to reach a backend at all. A council
of five seats may sit on four providers, so both layers earn their place.
"""

from __future__ import annotations

from sodbreak.llm.agents import AgentBuildError, build_agent, run_agent
from sodbreak.llm.authors import (
    PROVIDER_DOMAINS,
    author_for,
    authors_for,
)
from sodbreak.llm.providers import (
    DEFAULT_PROVIDER,
    MODEL_DEFAULTS,
    PROVIDERS,
    ProviderArg,
    ProviderCheck,
    ProviderSpec,
    UnknownProviderError,
    add_provider_args,
    build_provider_options,
    check_provider,
    missing_for_model,
    options_for,
    provider_for_model,
    resolve_providers,
    spec_for,
)
from sodbreak.llm.registry import (
    TEST_MODEL,
    ModelRegistry,
    UnknownRoleError,
    split_model_string,
)
from sodbreak.llm.usage import price_for, usage_from_run

__all__ = [
    "DEFAULT_PROVIDER",
    "MODEL_DEFAULTS",
    "PROVIDERS",
    "PROVIDER_DOMAINS",
    "TEST_MODEL",
    "AgentBuildError",
    "ModelRegistry",
    "ProviderArg",
    "ProviderCheck",
    "ProviderSpec",
    "UnknownProviderError",
    "UnknownRoleError",
    "add_provider_args",
    "author_for",
    "authors_for",
    "build_agent",
    "build_provider_options",
    "check_provider",
    "missing_for_model",
    "options_for",
    "price_for",
    "provider_for_model",
    "resolve_providers",
    "run_agent",
    "spec_for",
    "split_model_string",
    "usage_from_run",
]
