"""The marshmallow schemas the API declares.

This project carries two schema systems on purpose. pydantic owns the domain and every
model call, because pydantic-ai needs it. marshmallow owns the HTTP edge, because
flask-smorest builds the OpenAPI document from a marshmallow schema and nothing else.

The line between them is this module. Nothing here holds behavior. Every schema is a field
list, and :mod:`sodbreak.web.api.adapters` holds the conversion in one place.

The duplication has a real cost, so one rule holds it safe. Every schema in
:data:`sodbreak.web.api.adapters.SCHEMA_MODELS` round trips: dump a pydantic instance,
load the result, and rebuild the model. The rebuilt model equals the original.
``tests/test_web_adapters.py`` asserts that for every pair. A field added to a model and
forgotten here fails that test rather than quietly vanishing from the API.

Three schemas are deliberately not full copies. :class:`TargetSummarySchema` and
:class:`CycleSummarySchema` serve a list page, where the full body or the full stage list
would make the response large for no reader. :class:`TicketViewSchema` joins two models into
one answer. All three are dump only, and none sits in the round trip registry.

One dump rule matters. Dump from the pydantic instance, never from
``model_dump(mode="json")``. :class:`marshmallow.fields.Enum` wants a real enum member and
:class:`marshmallow.fields.AwareDateTime` wants a real datetime. A pre-serialized mapping
hands both a string, and the dump then fails or silently changes shape.
"""

from __future__ import annotations

import marshmallow as ma

from sodbreak.config import Aggregator, ElectionStrategy
from sodbreak.models.auth import Role
from sodbreak.models.council import TranscriptEventType
from sodbreak.models.cycle import AskKind, ContinuationStatus, CycleStatus, Stage, StageStatus
from sodbreak.models.plan import Risk
from sodbreak.models.score import ComplianceStatus, Direction, MaturityMove
from sodbreak.models.target import TargetStatus
from sodbreak.models.work import QuestionKind, QuestionStatus, TicketState, WorkItemStatus

__all__ = [
    "ActUnverifiedSchema",
    "AskSchema",
    "BallotSchema",
    "BandSchema",
    "CitationSchema",
    "CouncilRunSchema",
    "CycleSchema",
    "CycleSummarySchema",
    "DissentSchema",
    "EvidenceSpecSchema",
    "ExemptionSchema",
    "HealthSchema",
    "LeaseSchema",
    "MaturityProposalSchema",
    "MemberSchema",
    "PlanSchema",
    "PlanStepSchema",
    "ProjectSchema",
    "ProjectStateSchema",
    "QuestionSchema",
    "QueueSchema",
    "ScorecardSchema",
    "StageRecordSchema",
    "StatusSchema",
    "TargetSchema",
    "TargetScoreSchema",
    "TargetSummarySchema",
    "TicketDraftSchema",
    "TicketSchema",
    "TicketViewSchema",
    "TranscriptEventSchema",
    "UsageSchema",
    "VerdictSchema",
    "WorkItemSchema",
]


class _Base(ma.Schema):
    """The shared base.

    ``unknown = EXCLUDE`` drops a field the schema does not declare rather than raising.
    A client that posts an extra key gets a clean answer, and a model that gains a field
    does not break an older client.
    """

    class Meta:
        """Schema options."""

        unknown = ma.EXCLUDE
        ordered = True


# --- usage ---------------------------------------------------------------------------


class UsageSchema(_Base):
    """What one run cost."""

    requests = ma.fields.Integer(load_default=0, metadata={"description": "Model calls made."})
    input_tokens = ma.fields.Integer(load_default=0)
    output_tokens = ma.fields.Integer(load_default=0)
    cached_tokens = ma.fields.Integer(load_default=0)
    usd = ma.fields.Float(load_default=0.0, metadata={"description": "Cost in US dollars."})
    seconds = ma.fields.Float(load_default=0.0)


# --- scores --------------------------------------------------------------------------


class ExemptionSchema(_Base):
    """Why a target counts as passing without meeting its rubric."""

    reason = ma.fields.String(required=True)
    approved_by = ma.fields.String(required=True)
    until = ma.fields.Date(
        allow_none=True,
        load_default=None,
        metadata={"description": "When the exemption lapses. Null never lapses."},
    )


class TargetScoreSchema(_Base):
    """One target's standing in one scorecard."""

    target_id = ma.fields.String(required=True)
    level = ma.fields.Integer(required=True, validate=ma.validate.Range(min=1, max=5))
    score = ma.fields.Integer(
        load_default=0,
        validate=ma.validate.Range(min=0, max=100),
        metadata={"description": "Derived from the level. Level 1 is 0 and level 5 is 100."},
    )
    status = ma.fields.Enum(ComplianceStatus, by_value=True, load_default=ComplianceStatus.FAIL)
    direction = ma.fields.Enum(Direction, by_value=True, load_default=Direction.SAME)
    cached = ma.fields.Boolean(
        load_default=False,
        metadata={"description": "True when no fresh council ran. A cached score cannot promote."},
    )
    exemption = ma.fields.Nested(ExemptionSchema, allow_none=True, load_default=None)


class ScorecardSchema(_Base):
    """Every verdict from one scoring stage."""

    cycle_id = ma.fields.String(required=True)
    project_id = ma.fields.String(required=True)
    maturity = ma.fields.Integer(required=True, validate=ma.validate.Range(min=1, max=10))
    scores = ma.fields.List(ma.fields.Nested(TargetScoreSchema), load_default=list)


class MaturityProposalSchema(_Base):
    """A maturity change that waits on a person."""

    project_id = ma.fields.String(required=True)
    cycle_id = ma.fields.String(required=True)
    move = ma.fields.Enum(MaturityMove, by_value=True, load_default=MaturityMove.HOLD)
    from_maturity = ma.fields.Integer(required=True, validate=ma.validate.Range(min=1, max=10))
    to_maturity = ma.fields.Integer(required=True, validate=ma.validate.Range(min=1, max=10))
    reason = ma.fields.String(load_default="")
    applied = ma.fields.Boolean(load_default=False)


class ProjectStateSchema(_Base):
    """Where the project stands."""

    project_id = ma.fields.String(required=True)
    maturity = ma.fields.Integer(load_default=1, validate=ma.validate.Range(min=1, max=10))
    queue_paused = ma.fields.Boolean(
        load_default=False,
        metadata={
            "description": (
                "True holds every new pickup. A worker reads this between polls, so a cycle "
                "already running finishes."
            )
        },
    )
    paused_at = ma.fields.AwareDateTime(allow_none=True, load_default=None)
    paused_by = ma.fields.String(allow_none=True, load_default=None)
    passing_streak = ma.fields.Integer(load_default=0)
    failing_streak = ma.fields.Integer(load_default=0)
    last_cycle_id = ma.fields.String(allow_none=True, load_default=None)
    last_quorum = ma.fields.Float(load_default=0.0, validate=ma.validate.Range(min=0.0, max=1.0))
    proposal = ma.fields.Nested(MaturityProposalSchema, allow_none=True, load_default=None)
    updated_at = ma.fields.AwareDateTime(allow_none=True, load_default=None)


class BandSchema(_Base):
    """One maturity band on the dashboard.

    The dashboard plots a band rather than one project average, because raising maturity
    activates new targets and a new target starts low. This schema is dump only, because
    :class:`~sodbreak.web.reader.MaturityBand` is a view and never a stored record.
    """

    maturity = ma.fields.Integer(dump_only=True)
    targets = ma.fields.Integer(dump_only=True)
    scored = ma.fields.Integer(dump_only=True)
    passing = ma.fields.Integer(dump_only=True)
    mean_score = ma.fields.Float(dump_only=True)
    active = ma.fields.Boolean(dump_only=True)


# --- targets -------------------------------------------------------------------------


class EvidenceSpecSchema(_Base):
    """What evidence one target needs."""

    globs = ma.fields.List(ma.fields.String(), load_default=list)
    greps = ma.fields.List(ma.fields.String(), load_default=list)
    commands = ma.fields.List(ma.fields.String(), load_default=list)


class TargetSchema(_Base):
    """One policy file, in full."""

    id = ma.fields.String(required=True)
    title = ma.fields.String(required=True)
    description = ma.fields.String(required=True)
    maturity = ma.fields.Integer(required=True, validate=ma.validate.Range(min=1, max=10))
    status = ma.fields.Enum(TargetStatus, by_value=True, load_default=TargetStatus.ENFORCED)
    edition = ma.fields.String(allow_none=True, load_default=None)
    tags = ma.fields.List(ma.fields.String(), load_default=list)
    references = ma.fields.List(ma.fields.String(), load_default=list)
    evidence = ma.fields.Nested(EvidenceSpecSchema, load_default=dict)
    rubric = ma.fields.Dict(
        keys=ma.fields.Integer(),
        values=ma.fields.String(),
        load_default=dict,
        metadata={"description": "Five anchored levels. A council picks one of them."},
    )
    body = ma.fields.String(
        load_default="",
        metadata={"description": "The markdown guidance a council reads."},
    )
    source_path = ma.fields.String(allow_none=True, load_default=None)


class TargetSummarySchema(_Base):
    """One policy file, without its body.

    The list page shows one line per target, and the body runs to pages. So this schema
    drops it. It is dump only, and it is not in the round trip registry for that reason.
    """

    id = ma.fields.String(dump_only=True)
    title = ma.fields.String(dump_only=True)
    description = ma.fields.String(dump_only=True)
    maturity = ma.fields.Integer(dump_only=True)
    status = ma.fields.Enum(TargetStatus, by_value=True, dump_only=True)
    tags = ma.fields.List(ma.fields.String(), dump_only=True)


class TicketDraftSchema(_Base):
    """One Jira issue, composed and not yet filed.

    sodbreak composes the draft from the target and the verdict. No model writes it, so the
    text a client reads here is the text Jira gets.
    """

    target_id = ma.fields.String(required=True)
    project_key = ma.fields.String(load_default="")
    parent = ma.fields.String(load_default="")
    issue_type = ma.fields.String(load_default="")
    summary = ma.fields.String(load_default="")
    description = ma.fields.String(load_default="")
    labels = ma.fields.List(
        ma.fields.String(),
        load_default=tuple,
        metadata={"description": "The sbstandard: label that binds the issue to the target."},
    )


class TicketSchema(_Base):
    """What sodbreak recorded about the Jira issue for one target."""

    project_id = ma.fields.String(required=True)
    target_id = ma.fields.String(required=True)
    state = ma.fields.Enum(TicketState, by_value=True, load_default=TicketState.DRAFT)
    issue_key = ma.fields.String(load_default="")
    issue_url = ma.fields.String(load_default="")
    summary = ma.fields.String(load_default="")
    requested_by = ma.fields.String(load_default="")
    closed_at = ma.fields.AwareDateTime(
        allow_none=True,
        load_default=None,
        metadata={"description": "When the issue resolved. The refile window measures here."},
    )
    error = ma.fields.String(
        load_default="",
        metadata={"description": "The Jira rejection body, whole. Nothing truncates it."},
    )
    created_at = ma.fields.AwareDateTime(allow_none=True, load_default=None)
    updated_at = ma.fields.AwareDateTime(allow_none=True, load_default=None)


class TicketViewSchema(_Base):
    """The draft and the record together, as the targets page reads them.

    Both halves answer one question, so one read returns both. The schema is dump only, and
    it is not in the round trip registry for that reason.
    """

    target_id = ma.fields.String(dump_only=True)
    fails = ma.fields.Boolean(
        dump_only=True,
        metadata={"description": "Whether the target scores below the pass level right now."},
    )
    draft = ma.fields.Nested(
        TicketDraftSchema,
        allow_none=True,
        dump_only=True,
        metadata={"description": "The composed issue. Null when the target needs none."},
    )
    ticket = ma.fields.Nested(
        TicketSchema,
        allow_none=True,
        dump_only=True,
        metadata={"description": "What sodbreak recorded. Null when nobody asked yet."},
    )


# --- councils ------------------------------------------------------------------------


class CitationSchema(_Base):
    """The evidence one ballot quoted."""

    path = ma.fields.String(required=True)
    line = ma.fields.Integer(allow_none=True, load_default=None)
    quote = ma.fields.String(load_default="")


class BallotSchema(_Base):
    """One member's judgment in one round."""

    council_id = ma.fields.String(required=True)
    target_id = ma.fields.String(required=True)
    member_id = ma.fields.String(required=True)
    role = ma.fields.String(required=True)
    model = ma.fields.String(load_default="")
    round = ma.fields.Integer(required=True, validate=ma.validate.Range(min=1))
    level = ma.fields.Integer(required=True, validate=ma.validate.Range(min=1, max=5))
    direction = ma.fields.Enum(Direction, by_value=True, load_default=Direction.SAME)
    confidence = ma.fields.Float(load_default=0.5, validate=ma.validate.Range(min=0.0, max=1.0))
    rationale = ma.fields.String(load_default="")
    citations = ma.fields.List(ma.fields.Nested(CitationSchema), load_default=list)
    revised_from = ma.fields.Integer(
        allow_none=True,
        load_default=None,
        metadata={"description": "The level this ballot revised. Null in round one."},
    )
    is_control = ma.fields.Boolean(
        load_default=False,
        metadata={"description": "True for the member that skips the discussion."},
    )
    created_at = ma.fields.AwareDateTime(allow_none=True, load_default=None)


class DissentSchema(_Base):
    """A ballot the verdict did not adopt."""

    member_id = ma.fields.String(required=True)
    level = ma.fields.Integer(required=True, validate=ma.validate.Range(min=1, max=5))
    reason = ma.fields.String(load_default="")


class VerdictSchema(_Base):
    """The council's final judgment on one target."""

    target_id = ma.fields.String(required=True)
    council_id = ma.fields.String(required=True)
    cycle_id = ma.fields.String(load_default="")
    level = ma.fields.Integer(required=True, validate=ma.validate.Range(min=1, max=5))
    council_score = ma.fields.Integer(load_default=0, validate=ma.validate.Range(min=0, max=100))
    president_score = ma.fields.Integer(
        allow_none=True,
        load_default=None,
        validate=ma.validate.Range(min=0, max=100),
    )
    president_id = ma.fields.String(allow_none=True, load_default=None)
    aggregator = ma.fields.Enum(Aggregator, by_value=True, load_default=Aggregator.MEDIAN)
    election = ma.fields.Enum(
        ElectionStrategy, by_value=True, load_default=ElectionStrategy.PLURALITY
    )
    status = ma.fields.Enum(ComplianceStatus, by_value=True, load_default=ComplianceStatus.FAIL)
    direction = ma.fields.Enum(Direction, by_value=True, load_default=Direction.SAME)
    reason = ma.fields.String(load_default="")
    recommendations = ma.fields.List(ma.fields.String(), load_default=list)
    citations = ma.fields.List(ma.fields.Nested(CitationSchema), load_default=list)
    dissents = ma.fields.List(ma.fields.Nested(DissentSchema), load_default=list)
    exemption = ma.fields.Nested(ExemptionSchema, allow_none=True, load_default=None)
    spread_r1 = ma.fields.Float(
        load_default=0.0,
        metadata={"description": "Disagreement before the discussion. The honest signal."},
    )
    spread_final = ma.fields.Float(load_default=0.0)
    control_delta = ma.fields.Float(allow_none=True, load_default=None)
    evidence_hash = ma.fields.String(load_default="")
    cache_key = ma.fields.String(
        load_default="",
        metadata={"description": "What the verdict cache compares. An empty value misses."},
    )
    cached = ma.fields.Boolean(load_default=False)
    transcript_key = ma.fields.String(load_default="")
    usage = ma.fields.Nested(UsageSchema, load_default=dict)
    created_at = ma.fields.AwareDateTime(allow_none=True, load_default=None)


class CouncilRunSchema(_Base):
    """What shape one council ran with, and what it cost."""

    council_id = ma.fields.String(required=True)
    target_id = ma.fields.String(required=True)
    cycle_id = ma.fields.String(load_default="")
    project_id = ma.fields.String(load_default="")
    shape_name = ma.fields.String(load_default="default")
    members = ma.fields.Integer(required=True, validate=ma.validate.Range(min=1))
    rounds = ma.fields.Integer(required=True, validate=ma.validate.Range(min=1))
    model_mix = ma.fields.List(ma.fields.String(), load_default=list)
    control_member_id = ma.fields.String(allow_none=True, load_default=None)
    ballots = ma.fields.Integer(load_default=0)
    usage = ma.fields.Nested(UsageSchema, load_default=dict)
    elapsed_seconds = ma.fields.Float(load_default=0.0)
    started_at = ma.fields.AwareDateTime(allow_none=True, load_default=None)
    finished_at = ma.fields.AwareDateTime(allow_none=True, load_default=None)


class TranscriptEventSchema(_Base):
    """One line of a council transcript."""

    type = ma.fields.Enum(TranscriptEventType, by_value=True, required=True)
    at = ma.fields.AwareDateTime(required=True)
    council_id = ma.fields.String(required=True)
    member_id = ma.fields.String(allow_none=True, load_default=None)
    round = ma.fields.Integer(allow_none=True, load_default=None)
    payload = ma.fields.Dict(load_default=dict)


# --- plans ---------------------------------------------------------------------------


class PlanStepSchema(_Base):
    """One step of a plan."""

    id = ma.fields.String(required=True)
    intent = ma.fields.String(required=True)
    targets = ma.fields.List(ma.fields.String(), load_default=list)
    acceptance = ma.fields.List(
        ma.fields.String(),
        load_default=list,
        metadata={"description": "What makes the step checkable."},
    )
    files = ma.fields.List(ma.fields.String(), load_default=list)
    risk = ma.fields.Enum(Risk, by_value=True, load_default=Risk.LOW)
    depends_on = ma.fields.List(ma.fields.String(), load_default=list)


class PlanSchema(_Base):
    """What the meta council decided to do."""

    cycle_id = ma.fields.String(required=True)
    steps = ma.fields.List(ma.fields.Nested(PlanStepSchema), load_default=list)
    rationale = ma.fields.String(load_default="")
    president_id = ma.fields.String(allow_none=True, load_default=None)
    president_model = ma.fields.String(
        load_default="",
        metadata={
            "description": "The model that merged the drafts. The commit trailer credits it."
        },
    )
    work_item_key = ma.fields.String(allow_none=True, load_default=None)
    created_at = ma.fields.AwareDateTime(allow_none=True, load_default=None)


# --- cycles --------------------------------------------------------------------------


class ActUnverifiedSchema(_Base):
    """Why the Act stage committed nothing."""

    attempts = ma.fields.Integer(
        load_default=0,
        validate=ma.validate.Range(min=0),
        metadata={"description": "How many times the gate sent the model back to its tools."},
    )
    failed_commands = ma.fields.List(
        ma.fields.String(),
        load_default=list,
        metadata={"description": "Every check whose latest run since the last edit failed."},
    )


class StageRecordSchema(_Base):
    """What happened in one stage."""

    cycle_id = ma.fields.String(required=True)
    index = ma.fields.Integer(required=True, validate=ma.validate.Range(min=0))
    stage = ma.fields.Enum(Stage, by_value=True, required=True)
    status = ma.fields.Enum(StageStatus, by_value=True, load_default=StageStatus.PENDING)
    started_at = ma.fields.AwareDateTime(allow_none=True, load_default=None)
    finished_at = ma.fields.AwareDateTime(allow_none=True, load_default=None)
    usage = ma.fields.Nested(UsageSchema, load_default=dict)
    blob_keys = ma.fields.Dict(
        keys=ma.fields.String(),
        values=ma.fields.String(),
        load_default=dict,
        metadata={"description": "A label mapped to a blob store key."},
    )
    summary = ma.fields.String(load_default="")
    error = ma.fields.String(allow_none=True, load_default=None)
    token_limit = ma.fields.Integer(
        allow_none=True,
        load_default=None,
        validate=ma.validate.Range(min=0),
        metadata={"description": "The tokens this stage was allowed, from the cycle ceiling."},
    )
    unverified = ma.fields.Nested(
        ActUnverifiedSchema,
        allow_none=True,
        load_default=None,
        metadata={"description": "Set when the Act run got no check to pass. Nothing committed."},
    )
    conversation_id = ma.fields.String(
        allow_none=True,
        load_default=None,
        metadata={"description": "The Act conversation this stage saved, which a turn re-opens."},
    )


class CycleSchema(_Base):
    """One pass of the four stages."""

    id = ma.fields.String(required=True)
    project_id = ma.fields.String(required=True)
    maturity = ma.fields.Integer(required=True, validate=ma.validate.Range(min=1, max=10))
    status = ma.fields.Enum(CycleStatus, by_value=True, load_default=CycleStatus.PENDING)
    work_item_key = ma.fields.String(allow_none=True, load_default=None)
    stages = ma.fields.List(ma.fields.Nested(StageRecordSchema), load_default=list)
    dry_run = ma.fields.Boolean(load_default=False)
    branch = ma.fields.String(allow_none=True, load_default=None)
    rejected_at = ma.fields.AwareDateTime(
        allow_none=True,
        load_default=None,
        metadata={"description": "When a person rejected what this cycle delivered."},
    )
    rejected_by = ma.fields.String(load_default="")
    discarded_commits = ma.fields.Boolean(
        load_default=False,
        metadata={
            "description": (
                "This cycle threw the branch away, so every push it makes needs a lease."
            )
        },
    )
    pull_request_url = ma.fields.String(allow_none=True, load_default=None)
    created_at = ma.fields.AwareDateTime(allow_none=True, load_default=None)
    finished_at = ma.fields.AwareDateTime(allow_none=True, load_default=None)


class CycleSummarySchema(_Base):
    """One cycle, without its stage records.

    A list page shows one line per cycle, and the listing in
    :meth:`~sodbreak.web.reader.StoreReader.cycles` holds no stage record anyway. So this
    schema declares none, and it is dump only.
    """

    id = ma.fields.String(dump_only=True)
    project_id = ma.fields.String(dump_only=True)
    maturity = ma.fields.Integer(dump_only=True)
    status = ma.fields.Enum(CycleStatus, by_value=True, dump_only=True)
    work_item_key = ma.fields.String(dump_only=True, allow_none=True)
    dry_run = ma.fields.Boolean(dump_only=True)
    branch = ma.fields.String(dump_only=True, allow_none=True)
    pull_request_url = ma.fields.String(dump_only=True, allow_none=True)
    created_at = ma.fields.AwareDateTime(dump_only=True, allow_none=True)
    finished_at = ma.fields.AwareDateTime(dump_only=True, allow_none=True)


# --- the work queue ------------------------------------------------------------------


class LeaseSchema(_Base):
    """Which worker holds one issue, and until when."""

    owner = ma.fields.String(required=True)
    acquired_at = ma.fields.AwareDateTime(required=True)
    expires_at = ma.fields.AwareDateTime(required=True)


class WorkItemSchema(_Base):
    """One Jira issue the loop works on."""

    key = ma.fields.String(required=True, metadata={"description": "The Jira issue key."})
    project_id = ma.fields.String(load_default="")
    summary = ma.fields.String(load_default="")
    description = ma.fields.String(load_default="")
    issue_type = ma.fields.String(load_default="")
    priority = ma.fields.String(load_default="")
    labels = ma.fields.List(ma.fields.String(), load_default=list)
    url = ma.fields.String(load_default="")
    jira_status = ma.fields.String(load_default="")
    status_category = ma.fields.String(
        load_default="",
        metadata={
            "description": (
                "The built in category of the Jira status: new, indeterminate, or done. A "
                "board owner renames a status freely and cannot rename a category."
            )
        },
    )
    parent_key = ma.fields.String(
        load_default="",
        metadata={"description": "The epic the issue hangs under."},
    )
    jira_created_at = ma.fields.AwareDateTime(
        allow_none=True,
        load_default=None,
        metadata={"description": "When Jira created the issue. The start delay runs from this."},
    )
    jira_updated_at = ma.fields.AwareDateTime(
        allow_none=True,
        load_default=None,
        metadata={"description": "When Jira last changed the issue."},
    )
    resolved_at = ma.fields.AwareDateTime(
        allow_none=True,
        load_default=None,
        metadata={"description": "When Jira resolved the issue. Null means no resolution."},
    )
    status = ma.fields.Enum(WorkItemStatus, by_value=True, load_default=WorkItemStatus.QUEUED)
    lease = ma.fields.Nested(LeaseSchema, allow_none=True, load_default=None)
    branch = ma.fields.String(allow_none=True, load_default=None)
    branch_tips = ma.fields.Dict(
        keys=ma.fields.String(),
        values=ma.fields.String(),
        load_default=dict,
        metadata={
            "description": "The commit each branch of the issue pointed at when the weekly "
            "summary last gathered."
        },
    )
    workspace = ma.fields.String(allow_none=True, load_default=None)
    cycle_ids = ma.fields.List(ma.fields.String(), load_default=list)
    token_multiplier = ma.fields.Float(
        allow_none=True,
        load_default=None,
        metadata={"description": "The token ceiling scale the next cycle runs under."},
    )
    in_active_sprint = ma.fields.Boolean(
        load_default=False,
        metadata={"description": "Jira reports the issue in an open sprint."},
    )
    skip_start_delay = ma.fields.Boolean(
        load_default=False,
        metadata={"description": "A person asked to start this issue before the delay elapsed."},
    )
    skip_wait_label = ma.fields.Boolean(
        load_default=False,
        metadata={
            "description": (
                "A person released this issue for one run, despite its sb:wait label. The "
                "release clears when the lease drops, so the label holds the next run."
            )
        },
    )
    refresh_from_origin = ma.fields.Boolean(
        load_default=False,
        metadata={
            "description": (
                "Pull the work branch forward from origin before the next cycle starts."
            )
        },
    )
    discard_commits = ma.fields.Boolean(
        load_default=False,
        metadata={
            "description": (
                "Throw the work branch away and start the next cycle from the default branch."
            )
        },
    )
    requeued_by = ma.fields.String(
        load_default="",
        metadata={"description": "Who last returned the item to the queue or rejected a cycle."},
    )
    started_by = ma.fields.String(
        load_default="", metadata={"description": "Who waived the start delay."}
    )
    released_by = ma.fields.String(
        load_default="", metadata={"description": "Who last released the sb:wait hold."}
    )
    report_key = ma.fields.String(
        load_default="",
        metadata={
            "description": (
                "The blob key of the markdown an sb:report errand wrote. Empty means none. "
                "The report itself is not in this payload, because it is model written text "
                "of unbounded length."
            )
        },
    )
    filed_keys = ma.fields.List(
        ma.fields.String(),
        load_default=list,
        metadata={"description": "The Jira issues an sb:ticket errand filed, in file order."},
    )
    updated_at = ma.fields.AwareDateTime(allow_none=True, load_default=None)


class QuestionSchema(_Base):
    """Something the loop needs a person to answer."""

    id = ma.fields.String(required=True)
    issue_key = ma.fields.String(required=True)
    project_id = ma.fields.String(load_default="")
    kind = ma.fields.Enum(QuestionKind, by_value=True, load_default=QuestionKind.CLARIFICATION)
    text = ma.fields.String(required=True)
    context = ma.fields.String(load_default="")
    options = ma.fields.List(
        ma.fields.String(),
        load_default=list,
        metadata={"description": "The allowed answers. Empty accepts free text."},
    )
    cycle_id = ma.fields.String(allow_none=True, load_default=None)
    step_id = ma.fields.String(allow_none=True, load_default=None)
    tool_call_id = ma.fields.String(
        allow_none=True,
        load_default=None,
        metadata={"description": "The harness tool call an approval answers. None otherwise."},
    )
    status = ma.fields.Enum(QuestionStatus, by_value=True, load_default=QuestionStatus.OPEN)
    answer = ma.fields.String(allow_none=True, load_default=None)
    answered_by = ma.fields.String(allow_none=True, load_default=None)
    answered_at = ma.fields.AwareDateTime(allow_none=True, load_default=None)
    created_at = ma.fields.AwareDateTime(allow_none=True, load_default=None)
    expires_at = ma.fields.AwareDateTime(allow_none=True, load_default=None)
    jira_comment_id = ma.fields.String(allow_none=True, load_default=None)


# --- health --------------------------------------------------------------------------


class HealthSchema(_Base):
    """Whether both stores answer.

    The store reports are free form, because the shape depends on the backend. A readiness
    probe reads :attr:`status` and a person reads the rest.
    """

    status = ma.fields.String(
        dump_only=True,
        metadata={"description": "ok when both stores answer, otherwise degraded."},
    )
    records = ma.fields.Dict(dump_only=True)
    blobs = ma.fields.Dict(dump_only=True)


class StatusSchema(_Base):
    """One word about the worker fleet, for a monitor with no credential.

    The word is the one the page header shows. Nothing else is here on purpose: the endpoint
    is public, so it names no project, no issue, and no person.
    """

    worker = ma.fields.String(
        dump_only=True,
        metadata={
            "description": "running, idle, paused, waiting, down, none, or unknown.",
        },
    )


# --- projects and the platform queue ---------------------------------------------------


class ProjectSchema(_Base):
    """One project, as the platform lists it.

    The members and the secrets stay out. The members have their own endpoint, which an
    owner reads, and a secret is never serialized by anything.
    """

    id = ma.fields.String(dump_only=True)
    name = ma.fields.String(dump_only=True)
    enabled = ma.fields.Boolean(dump_only=True)
    jira_url = ma.fields.String(dump_only=True)
    jira_project_key = ma.fields.String(dump_only=True)
    jira_epic = ma.fields.String(dump_only=True)
    forge_kind = ma.fields.String(dump_only=True)
    forge_org = ma.fields.String(dump_only=True)
    forge_repo = ma.fields.String(dump_only=True)
    maturity = ma.fields.Integer(dump_only=True)
    pass_level = ma.fields.Integer(dump_only=True)
    created_at = ma.fields.AwareDateTime(dump_only=True, allow_none=True)
    updated_at = ma.fields.AwareDateTime(dump_only=True, allow_none=True)


class SpendArgs(_Base):
    """How far back a spend read goes."""

    days = ma.fields.Integer(
        load_default=90,
        validate=ma.validate.Range(min=1, max=3660),
        metadata={"description": "How many calendar days back from today, today included."},
    )


class DailySpendSchema(_Base):
    """What one project spent on one UTC day, across every kind of run.

    A platform admin reads these for billing, so every counter the ledger keeps is here and
    nothing is rounded.
    """

    project_id = ma.fields.String(required=True)
    day = ma.fields.String(required=True)
    usd = ma.fields.Float(load_default=0.0)
    input_tokens = ma.fields.Integer(load_default=0)
    output_tokens = ma.fields.Integer(load_default=0)
    cached_tokens = ma.fields.Integer(load_default=0)
    requests = ma.fields.Integer(load_default=0)
    seconds = ma.fields.Float(load_default=0.0)
    runs = ma.fields.Dict(keys=ma.fields.String(), values=ma.fields.Integer(), load_default=dict)
    updated_at = ma.fields.AwareDateTime(load_default=None, allow_none=True)


class MemberSchema(_Base):
    """One entry of a project's ACL."""

    user_id = ma.fields.String(dump_only=True)
    role = ma.fields.Enum(Role, by_value=True, dump_only=True)


class AskSchema(_Base):
    """One ask a person made of a cycle, as the cycle and the platform queue list it."""

    id = ma.fields.String(dump_only=True)
    cycle_id = ma.fields.String(dump_only=True)
    project_id = ma.fields.String(dump_only=True)
    kind = ma.fields.Enum(AskKind, by_value=True, dump_only=True)
    message = ma.fields.String(dump_only=True)
    status = ma.fields.Enum(ContinuationStatus, by_value=True, dump_only=True)
    asked_by = ma.fields.String(dump_only=True)
    claimed_by = ma.fields.String(dump_only=True)
    turn = ma.fields.Integer(dump_only=True)
    error = ma.fields.String(dump_only=True, allow_none=True)
    result_key = ma.fields.String(dump_only=True)
    filed_issue_keys = ma.fields.List(ma.fields.String(), dump_only=True)
    result_text = ma.fields.String(dump_only=True)
    created_at = ma.fields.AwareDateTime(dump_only=True, allow_none=True)
    updated_at = ma.fields.AwareDateTime(dump_only=True, allow_none=True)


class RejectionSchema(_Base):
    """A person rejected what one delivered cycle produced."""

    issue_key = ma.fields.String(required=True)
    cycle_id = ma.fields.String(required=True)
    note = ma.fields.String(load_default="")
    by = ma.fields.String(required=True)
    at = ma.fields.AwareDateTime(required=True)


class QueueSchema(_Base):
    """What waits or runs across every project the caller may read.

    Every row carries its project id, so a client can group or link without a second call.
    """

    projects = ma.fields.List(ma.fields.String(), dump_only=True)
    cycles = ma.fields.List(ma.fields.Nested(CycleSummarySchema), dump_only=True)
    work = ma.fields.List(ma.fields.Nested(WorkItemSchema), dump_only=True)
    questions = ma.fields.List(ma.fields.Nested(QuestionSchema), dump_only=True)
    asks = ma.fields.List(ma.fields.Nested(AskSchema), dump_only=True)
