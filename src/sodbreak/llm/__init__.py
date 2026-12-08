"""The model layer.

Council code names a role and never a model. One table in the configuration then swaps the
whole mix, which is what makes a sweep cheap to run.

Three modules divide the work. :mod:`sodbreak.llm.registry` turns a role name into something
a pydantic-ai ``Agent`` accepts. :mod:`sodbreak.llm.agents` builds the agent with a structured
output type, so a ballot arrives validated. :mod:`sodbreak.llm.usage` rolls up the tokens and
the cost of a run.
"""

from __future__ import annotations

from sodbreak.llm.agents import AgentBuildError, build_agent, run_agent
from sodbreak.llm.registry import (
    TEST_MODEL,
    ModelRegistry,
    UnknownRoleError,
    split_model_string,
)
from sodbreak.llm.usage import price_for, usage_from_run

__all__ = [
    "TEST_MODEL",
    "AgentBuildError",
    "ModelRegistry",
    "UnknownRoleError",
    "build_agent",
    "price_for",
    "run_agent",
    "split_model_string",
    "usage_from_run",
]
