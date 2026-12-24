"""Build one pydantic-ai agent per council role, and run it.

Every model call in sodbreak goes through :func:`build_agent` and :func:`run_agent`. Two
reasons make that worth enforcing.

The output arrives validated. An agent carries an ``output_type``, so a ballot reaches the
council as a pydantic model rather than as text that needs parsing. A model that answers
badly raises at the boundary, and the council sees a failure rather than a malformed score.

The usage arrives in one shape. :func:`run_agent` times the call, reads the token counts, and
returns :class:`sodbreak.models.usage.Usage`. So a council, a cycle, and the sweep all sum the
same record.

These agents carry no capability and no tool. A councilor reads an evidence pack that the
platform gathered, and it writes a ballot. The Act stage is the only part of sodbreak that
gives a model tools, and it lives in :mod:`sodbreak.act`.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from pydantic_ai import Agent
from pydantic_ai.usage import UsageLimits

from sodbreak.llm.registry import ModelRegistry, UnknownRoleError
from sodbreak.llm.usage import usage_from_run
from sodbreak.models.usage import Usage

__all__ = ["AgentBuildError", "AgentRun", "build_agent", "run_agent"]

#: A councilor writes one ballot and nothing else. Two retries cover a transient validation
#: failure without hiding a model that cannot follow the output schema.
DEFAULT_RETRIES = 2


class AgentBuildError(RuntimeError):
    """An agent could not be built.

    This raises before any model call. A council that names an unconfigured role, or a
    configuration that holds a malformed model string, fails here rather than halfway through
    a sweep.
    """


@dataclass(slots=True)
class AgentRun[OutputT]:
    """One completed model call.

    :ivar output: The validated output, of the type the agent declared.
    :ivar usage: The tokens, the dollars, and the wall time.
    :ivar model: The ``provider:model`` string that answered.
    :ivar role: The council role that asked.
    :ivar messages: Every message in the run, for the transcript.
    """

    output: OutputT
    usage: Usage
    model: str
    role: str
    messages: list[Any] = field(default_factory=list)


def build_agent[OutputT](
    role: str,
    *,
    output_type: type[OutputT],
    instructions: str,
    registry: ModelRegistry,
    name: str | None = None,
    retries: int = DEFAULT_RETRIES,
    model_settings: dict[str, Any] | None = None,
) -> Agent[None, OutputT]:
    """Build one agent for one council role.

    :param role: A key from the ``[models]`` table, such as ``councilor.deep``.
    :param output_type: The pydantic model the agent has to return.
    :param instructions: The persona prompt. Instructions rather than a system prompt,
        because pydantic-ai leaves instructions out of a reused message history.
    :param registry: The role to model mapping.
    :param name: A name for the agent, used in a log line and in a trace. Defaults to the
        role name.
    :param retries: How many times to retry a failed output validation.
    :param model_settings: Provider settings, such as a temperature.
    :raises AgentBuildError: The role is unknown, or its model string is malformed.
    :returns: The configured agent.
    """
    try:
        model = registry.model_for(role)
    except UnknownRoleError as exc:
        raise AgentBuildError(str(exc)) from exc
    except ValueError as exc:
        raise AgentBuildError(f"role {role!r} holds a bad model string: {exc}") from exc
    return Agent(
        model,
        output_type=output_type,
        instructions=instructions,
        name=name or role,
        retries=retries,
        model_settings=model_settings,
    )


async def run_agent[OutputT](
    agent: Agent[None, OutputT],
    prompt: str,
    *,
    role: str,
    registry: ModelRegistry,
    usage_limits: UsageLimits | None = None,
) -> AgentRun[OutputT]:
    """Run one agent once and record what it cost.

    The wall time comes from a monotonic clock around the call, so a clock adjustment cannot
    produce a negative duration.

    :param agent: An agent from :func:`build_agent`.
    :param prompt: The user prompt. For a councilor this is the evidence pack and the rubric.
    :param role: The council role, recorded on the result.
    :param registry: The role to model mapping, used to name the model for the price lookup.
    :param usage_limits: A per run ceiling. ``request_limit`` defaults to 50 inside
        pydantic-ai even when the caller passes nothing, so set it on purpose.
    :raises AgentBuildError: The role is unknown.
    :returns: The output, the usage, and the message list.
    """
    try:
        model = registry.resolve(role)
    except UnknownRoleError as exc:
        raise AgentBuildError(str(exc)) from exc
    started = time.monotonic()
    result = await agent.run(prompt, usage_limits=usage_limits)
    elapsed = time.monotonic() - started
    return AgentRun(
        output=result.output,
        usage=usage_from_run(result, model=model, seconds=elapsed),
        model=model,
        role=role,
        messages=list(result.all_messages()),
    )
