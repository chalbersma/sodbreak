"""Convert a pydantic-ai run result into the domain usage record.

pydantic-ai reports usage as a ``RunUsage`` on the run result. The councils and the cycle
report usage as :class:`sodbreak.models.usage.Usage`, which adds, sums, and serializes to
DynamoDB. This module is the one place the two meet.

The dollar figure comes from ``genai-prices``, which the harness already ships. Two paths
reach it. A real provider reports a cost on the result, and this module reads it. A provider
that reports none gets a price lookup from the token counts. A model the price table does not
hold returns ``None``, and the caller records zero dollars rather than a guess.

``TestModel`` reports no cost and its model name is in no price table. So a test run records
zero dollars, which is correct.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from genai_prices import calc_price

from sodbreak.llm.registry import TEST_MODEL, split_model_string
from sodbreak.models.usage import Usage

__all__ = ["price_for", "usage_from_run"]


def price_for(
    usage: Any,
    model: str,
) -> float | None:
    """Look up what one run cost in dollars.

    :param usage: A pydantic-ai ``RunUsage``, or anything ``genai-prices`` accepts.
    :param model: A ``provider:model`` string, such as ``anthropic:claude-sonnet-5``.
    :returns: The cost in dollars, or ``None`` when the price table holds no entry. A
        caller that needs a number treats ``None`` as zero and says so.
    """
    try:
        provider, reference = split_model_string(model)
    except ValueError:
        return None
    if provider == TEST_MODEL:
        return None
    try:
        calculation = calc_price(usage, reference, provider_id=provider)
    except LookupError:
        return None
    total = calculation.total_price
    if total is None:
        return None
    return float(total)


def _as_float(value: Any) -> float:
    """Read a number that may arrive as a ``Decimal`` or as ``None``.

    :param value: The reported value.
    :returns: The value as a float. ``None`` becomes zero.
    """
    if value is None:
        return 0.0
    if isinstance(value, Decimal):
        return float(value)
    return float(value)


def usage_from_run(
    result: Any,
    *,
    model: str,
    seconds: float = 0.0,
) -> Usage:
    """Build a :class:`~sodbreak.models.usage.Usage` record from a pydantic-ai run result.

    ``AgentRunResult.usage`` is a property in pydantic-ai 2.79.0. Calling it raises a
    deprecation warning, so this function reads it as an attribute.

    The cached token count rolls the read side and the write side together. A cache write
    costs more than a plain input token and a cache read costs less, and the domain record
    carries one field. So treat this number as "tokens the provider cache touched" rather
    than as a saving.

    :param result: An ``AgentRunResult`` or an ``AgentRunResult``-shaped object.
    :param model: The ``provider:model`` string that answered the run. Needed for the price
        lookup, because the result does not always carry it.
    :param seconds: The wall time the caller measured around the run.
    :returns: The usage record. Every missing field reads as zero.
    """
    reported = result.usage
    usd = _as_float(getattr(reported, "cost", None))
    if usd == 0.0:
        looked_up = price_for(reported, model)
        if looked_up is not None:
            usd = looked_up
    return Usage(
        requests=int(getattr(reported, "requests", 0) or 0),
        input_tokens=int(getattr(reported, "input_tokens", 0) or 0),
        output_tokens=int(getattr(reported, "output_tokens", 0) or 0),
        cached_tokens=int(getattr(reported, "cache_read_tokens", 0) or 0)
        + int(getattr(reported, "cache_write_tokens", 0) or 0),
        usd=usd,
        seconds=seconds,
    )
