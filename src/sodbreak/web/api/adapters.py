"""Convert between a pydantic model and a marshmallow schema.

Two schema systems need one conversion, and one conversion needs one home. This is it.

:func:`dump` and :func:`dump_many` serialize. Both dump from the pydantic instance rather
than from ``model_dump(mode="json")``, and that detail is not cosmetic.
:class:`marshmallow.fields.Enum` wants a real enum member, and
:class:`marshmallow.fields.AwareDateTime` wants a real datetime. A pre-serialized mapping
hands both a string, and the dump then fails or changes shape. So the instance goes
straight in, and marshmallow does every conversion once.

:func:`load` deserializes. It validates with marshmallow first, so a bad request gets a 422
with a field level message, then rebuilds the pydantic model, so the domain still gets its
own validation.

:data:`SCHEMA_MODELS` pairs every full fidelity schema with its model.
``tests/test_web_adapters.py`` walks it and round trips each pair. A field added to a model
and forgotten in the schema fails that test. The two summary schemas and
:class:`~sodbreak.web.api.schemas.TicketViewSchema` are absent on purpose, because each one
drops fields by design.

:var SCHEMA_MODELS: Every schema that round trips, mapped to its pydantic model.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sodbreak.jira.groom import TicketDraft
from sodbreak.models.council import (
    Ballot,
    Citation,
    CouncilRun,
    Dissent,
    TranscriptEvent,
    Verdict,
)
from sodbreak.models.cycle import Cycle, StageRecord
from sodbreak.models.plan import Plan, PlanStep
from sodbreak.models.project import Rejection
from sodbreak.models.score import (
    Exemption,
    MaturityProposal,
    ProjectState,
    Scorecard,
    TargetScore,
)
from sodbreak.models.spend import DailySpend
from sodbreak.models.target import EvidenceSpec, Target
from sodbreak.models.usage import Usage
from sodbreak.models.work import FrameworkTicket, Lease, Question, WorkItem
from sodbreak.web.api.schemas import (
    BallotSchema,
    CitationSchema,
    CouncilRunSchema,
    CycleSchema,
    DailySpendSchema,
    DissentSchema,
    EvidenceSpecSchema,
    ExemptionSchema,
    LeaseSchema,
    MaturityProposalSchema,
    PlanSchema,
    PlanStepSchema,
    ProjectStateSchema,
    QuestionSchema,
    RejectionSchema,
    ScorecardSchema,
    StageRecordSchema,
    TargetSchema,
    TargetScoreSchema,
    TicketDraftSchema,
    TicketSchema,
    TranscriptEventSchema,
    UsageSchema,
    VerdictSchema,
    WorkItemSchema,
)

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Iterable, Mapping

    import marshmallow as ma
    from pydantic import BaseModel

__all__ = ["SCHEMA_MODELS", "dump", "dump_many", "load"]

#: Every schema that round trips, mapped to its pydantic model. The test walks this.
SCHEMA_MODELS: dict[type[ma.Schema], type[BaseModel]] = {
    BallotSchema: Ballot,
    CitationSchema: Citation,
    CouncilRunSchema: CouncilRun,
    CycleSchema: Cycle,
    DailySpendSchema: DailySpend,
    DissentSchema: Dissent,
    EvidenceSpecSchema: EvidenceSpec,
    ExemptionSchema: Exemption,
    LeaseSchema: Lease,
    MaturityProposalSchema: MaturityProposal,
    PlanSchema: Plan,
    PlanStepSchema: PlanStep,
    ProjectStateSchema: ProjectState,
    QuestionSchema: Question,
    RejectionSchema: Rejection,
    ScorecardSchema: Scorecard,
    StageRecordSchema: StageRecord,
    TargetSchema: Target,
    TargetScoreSchema: TargetScore,
    TicketDraftSchema: TicketDraft,
    TicketSchema: FrameworkTicket,
    TranscriptEventSchema: TranscriptEvent,
    UsageSchema: Usage,
    VerdictSchema: Verdict,
    WorkItemSchema: WorkItem,
}


def dump(schema: ma.Schema, instance: object) -> dict[str, Any]:
    """Serialize one pydantic instance through a marshmallow schema.

    :param schema: The schema instance.
    :param instance: The pydantic model, not a mapping. See the module docstring.
    :returns: The serialized mapping.
    """
    return schema.dump(instance)


def dump_many(schema: ma.Schema, instances: Iterable[object]) -> list[dict[str, Any]]:
    """Serialize several pydantic instances through one schema.

    :param schema: The schema instance.
    :param instances: The pydantic models.
    :returns: One mapping per instance, in the order they arrived.
    """
    return schema.dump(list(instances), many=True)


def load[Model: BaseModel](
    schema: ma.Schema,
    model: type[Model],
    payload: Mapping[str, Any],
) -> Model:
    """Validate a payload and rebuild the pydantic model.

    marshmallow validates first, so a bad field reaches the client as a 422 with the field
    name. pydantic then validates again, because the domain rules live there and an API
    client is not the only writer.

    :param schema: The schema instance.
    :param model: The pydantic model class.
    :param payload: The incoming mapping.
    :raises marshmallow.ValidationError: The payload does not match the schema.
    :returns: The model.
    """
    return model.model_validate(schema.load(payload))
