"""What one project spent on one day.

Every run a worker finishes reports a :class:`~sodbreak.models.usage.Usage`: a cycle, a
requested turn, an errand, a requested score, a rebase. The engine and the stages keep that
usage on their own records, which is the right place for the question "what did this cycle
cost", and the wrong place for "what did this project cost in November". Answering that from
the cycle records would mean reading every cycle, every ask, and every errand of the month.

So the worker also adds each run's usage to one record per project per day, and a platform
admin reads the days. The day is the UTC date the run finished on, because a bill wants one
calendar everybody agrees on, and the project's summary zone is for people reading a Jira
comment rather than an invoice.

:var SPEND_KINDS: The run kinds a day counts, in the order a table shows them.
"""

from __future__ import annotations

import datetime as dt

from pydantic import BaseModel, Field

from sodbreak.models.usage import Usage

__all__ = ["SPEND_KINDS", "DailySpend", "day_of"]

#: The run kinds a day counts, in the order a table shows them.
SPEND_KINDS = ("cycle", "turn", "errand", "score", "rebase")


def day_of(moment: dt.datetime) -> str:
    """Return the UTC calendar day one moment falls on.

    :param moment: The time. A naive value is read as UTC.
    :returns: The day, as ``YYYY-MM-DD``.
    """
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.UTC)
    return moment.astimezone(dt.UTC).date().isoformat()


class DailySpend(BaseModel):
    """What one project spent on one UTC day, across every kind of run.

    :ivar project_id: The project.
    :ivar day: The UTC day, as ``YYYY-MM-DD``.
    :ivar usd: Dollars, as the providers priced them.
    :ivar input_tokens: Prompt tokens, cached ones included.
    :ivar output_tokens: Completion tokens.
    :ivar cached_tokens: The share of the prompt tokens a provider served from its cache.
    :ivar requests: Model requests.
    :ivar seconds: Wall clock seconds the runs took.
    :ivar runs: How many runs of each kind landed, keyed by :data:`SPEND_KINDS`.
    :ivar updated_at: When the last run was added.
    """

    project_id: str = Field(min_length=1)
    day: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    usd: float = Field(default=0.0, ge=0.0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cached_tokens: int = Field(default=0, ge=0)
    requests: int = Field(default=0, ge=0)
    seconds: float = Field(default=0.0, ge=0.0)
    runs: dict[str, int] = Field(default_factory=dict)
    updated_at: dt.datetime | None = None

    def total_tokens(self) -> int:
        """Return the prompt and completion tokens together.

        :returns: The total.
        """
        return self.input_tokens + self.output_tokens

    def total_runs(self) -> int:
        """Return how many runs the day holds, of every kind.

        :returns: The count.
        """
        return sum(self.runs.values())

    def plus(self, usage: Usage, *, kind: str, at: dt.datetime) -> DailySpend:
        """Return a copy with one more run added.

        :param usage: What the run spent.
        :param kind: The run kind, one of :data:`SPEND_KINDS`.
        :param at: When it finished. It becomes ``updated_at``.
        :returns: The new record. The original is unchanged.
        """
        runs = dict(self.runs)
        runs[kind] = runs.get(kind, 0) + 1
        return self.model_copy(
            update={
                "usd": self.usd + usage.usd,
                "input_tokens": self.input_tokens + usage.input_tokens,
                "output_tokens": self.output_tokens + usage.output_tokens,
                "cached_tokens": self.cached_tokens + usage.cached_tokens,
                "requests": self.requests + usage.requests,
                "seconds": self.seconds + usage.seconds,
                "runs": runs,
                "updated_at": at,
            }
        )
