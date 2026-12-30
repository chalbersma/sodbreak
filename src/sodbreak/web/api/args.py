"""The query argument schemas.

These sit apart from :mod:`sodbreak.web.api.schemas` because they describe a request and
not a domain model. Nothing here round trips, and nothing here has a pydantic twin.

Every listing takes a limit, and the limit has a ceiling. A caller that asks for ten
thousand cycles would make the record store sweep one query per status with that limit,
which is a cost a query string should not be able to choose.

:var MAX_LIMIT: The largest number of rows one listing returns.
"""

from __future__ import annotations

from typing import Any

import marshmallow as ma

from sodbreak.loop.continuations import MAX_MESSAGE
from sodbreak.models.cycle import AskKind, CycleStatus, Stage
from sodbreak.models.work import QuestionStatus, WorkItemStatus
from sodbreak.web.reader import DEFAULT_LIMIT
from sodbreak.web.writer import MAX_TOKEN_MULTIPLIER

__all__ = [
    "MAX_LIMIT",
    "AskArgs",
    "CycleListArgs",
    "QuestionListArgs",
    "RejectArgs",
    "RequeueArgs",
    "StageArgs",
    "TargetListArgs",
    "WorkListArgs",
]

#: The largest number of rows one listing returns.
MAX_LIMIT = 200


class _Args(ma.Schema):
    """The shared base for a query argument schema."""

    class Meta:
        """Schema options."""

        unknown = ma.EXCLUDE


class _Limited(_Args):
    """A listing argument schema."""

    limit = ma.fields.Integer(
        load_default=DEFAULT_LIMIT,
        validate=ma.validate.Range(min=1, max=MAX_LIMIT),
        metadata={"description": "How many rows to return, newest first."},
    )


class CycleListArgs(_Limited):
    """Filter a cycle listing."""

    status = ma.fields.Enum(
        CycleStatus,
        by_value=True,
        load_default=None,
        allow_none=True,
        metadata={"description": "One cycle status. Absent returns every status."},
    )


class WorkListArgs(_Limited):
    """Filter a work queue listing."""

    status = ma.fields.Enum(
        WorkItemStatus,
        by_value=True,
        load_default=None,
        allow_none=True,
        metadata={"description": "One work item status. Absent returns every status."},
    )


class QuestionListArgs(_Limited):
    """Filter a question listing."""

    status = ma.fields.Enum(
        QuestionStatus,
        by_value=True,
        load_default=None,
        allow_none=True,
        metadata={"description": "One question status. Absent returns every status."},
    )
    issue_key = ma.fields.String(
        load_default=None,
        allow_none=True,
        metadata={"description": "One Jira issue. Absent reads across every issue."},
    )


class RequeueArgs(_Args):
    """What a requeue may ask for beyond the issue key.

    The body is optional, and an empty body means a plain retry under the configured
    ceiling. That keeps the route the same shape it had before the field existed.

    The two reset flags are refused together, because they ask for opposite moves. The
    refusal sits here as well as in the writer, so an API client reads one 422 naming both
    fields rather than a 409 naming neither.
    """

    token_multiplier = ma.fields.Float(
        load_default=None,
        allow_none=True,
        validate=ma.validate.Range(min=1.0, max=MAX_TOKEN_MULTIPLIER),
        metadata={
            "description": (
                "Scale budget.max_cycle_tokens for the next cycle alone. Absent and 1.0 "
                "both leave the configured ceiling alone."
            )
        },
    )
    refresh_from_origin = ma.fields.Boolean(
        load_default=False,
        metadata={
            "description": (
                "Reset the work branch onto the commit origin holds before the next cycle "
                "starts. This discards uncommitted work in the worktree."
            )
        },
    )
    discard_commits = ma.fields.Boolean(
        load_default=False,
        metadata={
            "description": (
                "Reset the work branch onto the default branch before the next cycle "
                "starts. This discards every commit the branch holds, and the next push "
                "forces with a lease."
            )
        },
    )

    @ma.validates_schema
    def check_one_reset(self, data: dict[str, Any], **_kwargs: Any) -> None:
        """Refuse both reset flags in one request.

        :param data: The loaded body.
        :param _kwargs: What marshmallow passes through, such as ``many`` and ``partial``.
        :raises ValidationError: Both flags are set.
        """
        if data.get("refresh_from_origin") and data.get("discard_commits"):
            raise ma.ValidationError(
                "Pick one. The refresh takes what origin holds for this branch, and the "
                "discard throws the branch away and starts from the default branch.",
                field_name="discard_commits",
            )


class StageArgs(_Args):
    """Pick which scoring stage to read.

    Improve and Observe both score the project, and they record separately. So a scorecard
    read names a stage rather than guessing.
    """

    stage = ma.fields.Enum(
        Stage,
        by_value=True,
        load_default=Stage.IMPROVE,
        validate=ma.validate.OneOf([Stage.IMPROVE, Stage.OBSERVE]),
        metadata={"description": "improve or observe. The other two stages score nothing."},
    )


class TargetListArgs(_Args):
    """Filter a target listing."""

    tag = ma.fields.String(
        load_default=None,
        allow_none=True,
        metadata={"description": "Return the targets carrying this tag."},
    )
    maturity = ma.fields.Integer(
        load_default=None,
        allow_none=True,
        validate=ma.validate.Range(min=1, max=10),
        metadata={"description": "Return the targets active at this project maturity."},
    )


class RejectArgs(_Args):
    """What a rejection names: the cycle it rejects and the note the next cycle reads.

    Both are required. A rejection with no cycle could reject the wrong one, and a rejection
    with no note sends the next cycle back to the same mistake with no word about it.
    """

    cycle_id = ma.fields.String(
        required=True,
        validate=ma.validate.Length(min=1),
        metadata={"description": "The cycle to reject. It has to be the item's latest."},
    )
    note = ma.fields.String(
        required=True,
        validate=ma.validate.Length(min=1, max=MAX_MESSAGE),
        metadata={
            "description": (
                "What went wrong and what to do instead. The next cycle's planning council "
                "and Act agent both read it."
            )
        },
    )


class AskArgs(_Args):
    """What a person asks one cycle for.

    The kind defaults to a turn, which is what the route meant before kinds existed, so an
    older client keeps working unchanged.
    """

    kind = ma.fields.Enum(
        AskKind,
        by_value=True,
        load_default=AskKind.TURN,
        metadata={
            "description": (
                "turn runs another Act turn. pr finishes the work and delivers a pull "
                "request. report, tickets, and ops run an errand over the cycle's issue, "
                "narrowed to the message. rebase moves the branch onto the default branch."
            )
        },
    )
    message = ma.fields.String(
        required=True,
        validate=ma.validate.Length(min=1, max=MAX_MESSAGE),
        metadata={"description": "What to tell the run."},
    )
