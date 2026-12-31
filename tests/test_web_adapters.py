"""Cover the seam between pydantic and marshmallow.

The project carries two schema systems on purpose. pydantic owns the domain and every model
call. marshmallow owns the HTTP edge, because flask-smorest builds the OpenAPI document from
marshmallow schemas. The risk of that choice is drift, and this module is what makes the
duplication safe rather than merely tolerated.

:data:`~sodbreak.web.api.adapters.SCHEMA_MODELS` pairs every full fidelity schema with its
model. :class:`TestEveryPairRoundTrips` walks the whole registry, so a field added to a model
and forgotten in the schema fails here with the model named.

The instances below carry a value in every field, including the optional ones. A round trip
of a model holding only defaults would pass while the schema declared half the fields.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import marshmallow as ma
import pytest
from pydantic import BaseModel

from sodbreak.jira.groom import TicketDraft
from sodbreak.models.council import (
    Aggregator,
    Ballot,
    Citation,
    CouncilRun,
    Dissent,
    ElectionStrategy,
    TranscriptEvent,
    TranscriptEventType,
    Verdict,
)
from sodbreak.models.cycle import ActUnverified, Cycle, StageRecord
from sodbreak.models.plan import Plan, PlanStep
from sodbreak.models.project import Rejection
from sodbreak.models.score import (
    ComplianceStatus,
    Direction,
    Exemption,
    MaturityMove,
    MaturityProposal,
    ProjectState,
    Scorecard,
    TargetScore,
)
from sodbreak.models.spend import DailySpend
from sodbreak.models.target import EvidenceSpec, Target
from sodbreak.models.usage import Usage
from sodbreak.models.work import (
    FrameworkTicket,
    Lease,
    Question,
    TicketState,
    WorkItem,
)
from sodbreak.web.api.adapters import SCHEMA_MODELS, dump, dump_many, load
from sodbreak.web.api.schemas import (
    BandSchema,
    CycleSummarySchema,
    HealthSchema,
    LeaseSchema,
    TargetSummarySchema,
    UsageSchema,
    VerdictSchema,
)
from sodbreak.web.reader import MaturityBand
from test_web_reader import (
    make_ballots,
    make_cycle,
    make_plan,
    make_question,
    make_run,
    make_stages,
    make_state,
    make_target,
    make_verdict,
    make_work_item,
)

_NOW = dt.datetime(2026, 12, 8, 12, 0, tzinfo=dt.UTC)

#: One instance per model in the round trip registry. Every optional field carries a value.
INSTANCES: dict[type[BaseModel], BaseModel] = {
    Usage: Usage(
        requests=3,
        input_tokens=1200,
        output_tokens=350,
        cached_tokens=800,
        usd=0.042,
        seconds=7.5,
    ),
    Exemption: Exemption(
        reason="The control belongs to the platform team.",
        approved_by="a person",
        until=dt.date(2027, 1, 31),
    ),
    TargetScore: TargetScore(
        target_id="demo-one",
        level=4,
        status=ComplianceStatus.EXEMPT,
        direction=Direction.BETTER,
        cached=True,
        exemption=Exemption(reason="Waived for one quarter.", approved_by="a person"),
    ),
    Scorecard: Scorecard(
        cycle_id="cy-2",
        project_id="sodbreak",
        maturity=2,
        scores=[TargetScore(target_id="demo-one", level=4)],
    ),
    MaturityProposal: MaturityProposal(
        project_id="sodbreak",
        cycle_id="cy-2",
        move=MaturityMove.PROMOTE,
        from_maturity=2,
        to_maturity=3,
        reason="Two cycles met the quorum.",
        applied=True,
    ),
    ProjectState: make_state(),
    EvidenceSpec: EvidenceSpec(
        globs=["src/**/*.py"],
        greps=["logger."],
        commands=["uv run pytest"],
    ),
    Target: make_target("demo-one").model_copy(
        update={
            "edition": "2021",
            "source_path": Path("src/sodbreak/targets/library/demo-one.md"),
        },
    ),
    Citation: Citation(path="src/demo.py", line=12, quote="logger = get_logger()"),
    Ballot: make_ballots()[0].model_copy(update={"round": 2, "revised_from": 1}),
    Dissent: Dissent(member_id="m-2", level=2, reason="No central sink exists."),
    Verdict: make_verdict("demo-one").model_copy(
        update={
            "aggregator": Aggregator.PRESIDENT,
            "election": ElectionStrategy.MEDIAN_BALLOT,
            "evidence_hash": "a" * 16,
            "exemption": Exemption(reason="Waived.", approved_by="a person"),
        }
    ),
    CouncilRun: make_run(),
    TranscriptEvent: TranscriptEvent(
        type=TranscriptEventType.VERDICT,
        at=_NOW,
        council_id="cy-2-demo-one",
        member_id="m-1",
        round=2,
        payload={"level": 4, "note": "the president wrote it"},
    ),
    PlanStep: make_plan().steps[1],
    Plan: make_plan(),
    StageRecord: make_stages()[0].model_copy(
        update={
            "error": "nothing went wrong",
            "token_limit": 2_000_000,
            "unverified": ActUnverified(attempts=2, failed_commands=["make lint"]),
            "conversation_id": "conv-1",
        },
    ),
    Cycle: make_cycle(stages=make_stages()).model_copy(
        update={"rejected_at": _NOW, "rejected_by": "you@example.com"}
    ),
    Rejection: Rejection(
        issue_key="SOD-412",
        cycle_id="cy-1",
        note="the parser was rewritten for nothing",
        by="you@example.com",
        at=_NOW,
    ),
    DailySpend: DailySpend(
        project_id="sodbreak",
        day="2026-12-30",
        usd=1.25,
        input_tokens=120_000,
        output_tokens=9_000,
        cached_tokens=40_000,
        requests=42,
        seconds=612.5,
        runs={"cycle": 2, "turn": 1},
        updated_at=_NOW,
    ),
    Lease: Lease(owner="worker-1", acquired_at=_NOW, expires_at=_NOW + dt.timedelta(hours=1)),
    # A running item carries no resolution, so the fixture sets one here rather than in the
    # shared builder. This class asks whether every field round trips, not whether the
    # combination is one a real queue produces.
    WorkItem: make_work_item().model_copy(
        update={
            "token_multiplier": 2.0,
            "resolved_at": _NOW,
            "status_category": "indeterminate",
            "report_key": "reports/ABC-401/errand-20261208T120000-abc123.md",
            "filed_keys": ["ABC-402"],
            "branch_tips": {"sodbreak/abc-401/default": "0" * 40},
        },
    ),
    TicketDraft: TicketDraft(
        target_id="demo-one",
        project_key="ABC",
        parent="ABC-12",
        issue_type="Task",
        summary="Raise demo-one from level 2 to level 4",
        description="The council scored it at level 2.",
        labels=("sbstandard:demo-one",),
    ),
    FrameworkTicket: FrameworkTicket(
        project_id="sodbreak",
        target_id="demo-one",
        state=TicketState.FILED,
        issue_key="ABC-401",
        issue_url="https://jira.example.invalid/browse/ABC-401",
        summary="Raise demo-one from level 2 to level 4",
        requested_by="a person",
        closed_at=_NOW,
        error="the project refused the issue type",
        created_at=_NOW,
        updated_at=_NOW,
    ),
    Question: make_question(options=["yes", "no"], answer="yes").model_copy(
        update={"jira_comment_id": "10042", "tool_call_id": "call-1"},
    ),
}


def _pairs() -> list[tuple[type[ma.Schema], type[BaseModel]]]:
    """Return every registered schema and model pair.

    :returns: The pairs, in model name order, so two runs read the same way.
    """
    return sorted(SCHEMA_MODELS.items(), key=lambda pair: pair[1].__name__)


def _name(item: object) -> str:
    """Name one parameter for the test id.

    :param item: A schema class or a model class.
    :returns: The class name.
    """
    return getattr(item, "__name__", str(item))


class TestEveryPairRoundTrips:
    def test_the_instance_table_covers_the_registry(self) -> None:
        """The instance table and the registry name the same models."""
        assert set(INSTANCES) == set(SCHEMA_MODELS.values())

    @pytest.mark.parametrize(("schema", "model"), _pairs(), ids=_name)
    def test_a_pair_round_trips(self, schema: type[ma.Schema], model: type[BaseModel]) -> None:
        """Dump through marshmallow, load it back, and get the same model."""
        instance = INSTANCES[model]
        assert load(schema(), model, dump(schema(), instance)) == instance

    @pytest.mark.parametrize(("schema", "model"), _pairs(), ids=_name)
    def test_a_pair_declares_every_model_field(
        self,
        schema: type[ma.Schema],
        model: type[BaseModel],
    ) -> None:
        """A field added to a model and forgotten in the schema fails here."""
        assert set(model.model_fields) - set(schema().fields) == set()

    @pytest.mark.parametrize(("schema", "model"), _pairs(), ids=_name)
    def test_a_pair_declares_no_extra_field(
        self,
        schema: type[ma.Schema],
        model: type[BaseModel],
    ) -> None:
        """A schema field with no model field behind it dumps nothing, so it is a mistake."""
        assert set(schema().fields) - set(model.model_fields) == set()

    @pytest.mark.parametrize(("schema", "model"), _pairs(), ids=_name)
    def test_an_instance_fills_every_field(
        self,
        schema: type[ma.Schema],
        model: type[BaseModel],
    ) -> None:
        """An instance holding a default in an optional field would weaken the round trip."""
        empty = {
            name
            for name, value in dump(schema(), INSTANCES[model]).items()
            if value is None or value == [] or value == {}
        }
        assert empty == set()


class TestDump:
    def test_a_dump_reads_the_instance_rather_than_a_mapping(self) -> None:
        """An enum and a datetime both need the real object."""
        payload = dump(VerdictSchema(), INSTANCES[Verdict])
        assert payload["status"] == "pass"
        assert payload["created_at"].startswith("2026-12-08T12:00:00")

    def test_a_nested_model_dumps_through_its_own_schema(self) -> None:
        """A nested value arrives as a mapping, not as a repr."""
        payload = dump(VerdictSchema(), INSTANCES[Verdict])
        assert payload["usage"]["requests"] == 10
        assert payload["citations"][0]["path"] == "src/demo.py"

    def test_many_dumps_one_entry_per_instance(self) -> None:
        """A list endpoint keeps the order the reader returned."""
        usages = [Usage(requests=number) for number in (1, 2, 3)]
        payload = dump_many(UsageSchema(), usages)
        assert [entry["requests"] for entry in payload] == [1, 2, 3]

    def test_a_band_dumps_from_a_dataclass(self) -> None:
        """The band is a dataclass rather than a pydantic model, and it still dumps."""
        band = MaturityBand(
            maturity=2,
            targets=3,
            scored=2,
            passing=1,
            mean_score=50.0,
            active=True,
        )
        assert dump(BandSchema(), band) == {
            "maturity": 2,
            "targets": 3,
            "scored": 2,
            "passing": 1,
            "mean_score": 50.0,
            "active": True,
        }

    def test_a_path_dumps_as_a_string(self) -> None:
        """``Target.source_path`` is a Path, and JSON holds no Path."""
        payload = dump(SCHEMAS[Target](), INSTANCES[Target])
        assert payload["source_path"] == "src/sodbreak/targets/library/demo-one.md"


class TestSummarySchemas:
    def test_a_target_summary_drops_the_body(self) -> None:
        """The list page shows one line per target, and a body runs to pages."""
        payload = dump(TargetSummarySchema(), INSTANCES[Target])
        assert "body" not in payload
        assert payload["id"] == "demo-one"

    def test_a_cycle_summary_drops_the_stages(self) -> None:
        """A list row costs no stage query."""
        payload = dump(CycleSummarySchema(), INSTANCES[Cycle])
        assert "stages" not in payload
        assert payload["status"] == "done"

    def test_a_dump_only_schema_stays_out_of_the_registry(self) -> None:
        """A summary drops fields by design, so it cannot round trip."""
        for schema in (TargetSummarySchema, CycleSummarySchema, BandSchema, HealthSchema):
            assert schema not in SCHEMA_MODELS


class TestLoad:
    def test_an_unknown_field_is_dropped(self) -> None:
        """A client that posts an extra key gets a clean answer rather than a 422."""
        payload: dict[str, Any] = {"requests": 2, "nonsense": True}
        assert load(UsageSchema(), Usage, payload).requests == 2

    def test_a_bad_value_raises_a_marshmallow_error(self) -> None:
        """flask-smorest turns this into a 422 naming the field."""
        with pytest.raises(ma.ValidationError) as caught:
            load(VerdictSchema(), Verdict, {"target_id": "t", "council_id": "c", "level": 9})
        assert "level" in caught.value.messages

    def test_the_domain_validates_again(self) -> None:
        """The schema allows a value pydantic refuses, and pydantic still refuses it."""
        payload = {
            "owner": "",
            "acquired_at": _NOW.isoformat(),
            "expires_at": _NOW.isoformat(),
        }
        with pytest.raises(ValueError, match="owner"):
            load(LeaseSchema(), Lease, payload)


#: The registry, keyed by model, so a test can name a schema through its model.
SCHEMAS: dict[type[BaseModel], type[ma.Schema]] = {
    model: schema for schema, model in SCHEMA_MODELS.items()
}
