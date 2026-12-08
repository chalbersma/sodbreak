"""What one model run cost, in requests, tokens, dollars, and seconds.

Three places roll this up. A council sums it across its members. A cycle sums it across its
stages. The sweep tool reports it per council shape, because a shape that costs three times
more and barely improves the result is not worth running.

pydantic-ai reports usage on a run result, and ``genai-prices`` converts tokens to a cost.
That package already ships with the harness, so the dollar figure needs no extra
dependency.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

__all__ = ["Usage"]


class Usage(BaseModel):
    """The cost of one or more model runs.

    Every field defaults to zero, so an empty instance is a valid starting point for a
    rollup.
    """

    requests: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cached_tokens: int = Field(
        default=0,
        ge=0,
        description="Input tokens a provider served from its own cache, at a lower price.",
    )
    usd: float = Field(default=0.0, ge=0.0)
    seconds: float = Field(default=0.0, ge=0.0)

    @property
    def total_tokens(self) -> int:
        """Return the input and output tokens together.

        :returns: The token total.
        """
        return self.input_tokens + self.output_tokens

    def __add__(self, other: Usage) -> Usage:
        """Add two usage records.

        Wall time adds rather than averages. A council runs its members in parallel, so the
        sum overstates the elapsed time on purpose. The sweep reports elapsed time
        separately, and this field answers "how much model time did this cost".

        :param other: The usage to add.
        :returns: A new instance holding the totals.
        """
        return Usage(
            requests=self.requests + other.requests,
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cached_tokens=self.cached_tokens + other.cached_tokens,
            usd=self.usd + other.usd,
            seconds=self.seconds + other.seconds,
        )

    @classmethod
    def total(cls, items: list[Usage]) -> Usage:
        """Sum a list of usage records.

        :param items: The records to sum.
        :returns: One record holding the totals. An empty list returns zeros.
        """
        result = cls()
        for item in items:
            result = result + item
        return result
