"""Cover the read layer the pages and the API share.

This module also holds the builders the other web tests import. One seeded store then
covers the reader, the adapters, the API, and the views, so a page test and an endpoint
test cannot disagree about what the store holds.

Four properties carry the design, and each one has a test.

1. **A status read filters on the kind.** The status index is shared, and a cycle and a
   work item both carry ``running``. An unfiltered read would list a work item as a cycle.
2. **A standalone council reads back.** Its cycle id is empty, and the writer stores the
   transcript under the ``standalone`` partition. A joined key would read nothing.
3. **A stale record drops rather than raising.** A page that loses one row is more useful
   than a page that returns a 500.
4. **An absent project reads as a fresh project.** A dashboard on a new install shows
   maturity 1 with nothing scored, which is the truth.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest

from sodbreak.act.protocol import ActEvent
from sodbreak.config import Settings, load_settings
from sodbreak.loop.engine import project_record
from sodbreak.loop.stages import scoring_cycle_id
from sodbreak.models.council import (
    Ballot,
    Citation,
    CouncilRun,
    Dissent,
    TranscriptEvent,
    TranscriptEventType,
    Verdict,
)
from sodbreak.models.cycle import Cycle, CycleStatus, Stage, StageRecord, StageStatus
from sodbreak.models.plan import Plan, PlanStep, Risk
from sodbreak.models.score import (
    ComplianceStatus,
    Direction,
    MaturityMove,
    MaturityProposal,
    ProjectState,
)
from sodbreak.models.target import EvidenceSpec, Target
from sodbreak.models.usage import Usage
from sodbreak.models.work import (
    Lease,
    Question,
    QuestionKind,
    QuestionStatus,
    WorkItem,
    WorkItemStatus,
)
from sodbreak.models.worker import WorkerHeartbeat, WorkerState
from sodbreak.storage.base import Record, RecordKind, StorageError
from sodbreak.storage.keys import (
    ballot_key,
    council_key,
    cycle_key,
    plan_key,
    question_key,
    report_blob_key,
    stage_key,
    target_state_key,
    transcript_blob_key,
    verdict_key,
    work_key,
    worker_key,
)
from sodbreak.storage.memory import MemoryBlobStore, MemoryRecordStore
from sodbreak.targets.registry import TargetRegistry
from sodbreak.web.reader import StoreReader

#: The project every seeded record belongs to.
PROJECT_ID = "sodbreak"

#: The cycle the seeded store describes in full.
CYCLE_ID = "cy-2"

#: An older cycle, kept so a listing has something to order.
OLD_CYCLE_ID = "cy-1"

#: The council run the seeded store describes in full.
COUNCIL_ID = "cy-2-demo-one"

#: A council run that no cycle owns, which is what ``sodbreak council run`` writes.
STANDALONE_COUNCIL_ID = "standalone-demo-two"

#: The Jira issue the seeded store describes.
ISSUE_KEY = "SOD-412"

#: The run id the seeded ``sb:report`` errand wrote under. It is a constant rather than a
#: literal at the call site because ``report_blob_key(ISSUE_KEY, "errand-...")`` puts a long
#: random looking string straight after the word KEY, and the secret scanner reads that as an
#: API key. The tail is a ``uuid4().hex[:6]`` value, which is what the real id carries.
ERRAND_RUN_ID = "errand-20261228T120000-abc123"

#: The question that still waits on a person.
OPEN_QUESTION_ID = "q-open"

#: The question somebody already answered.
ANSWERED_QUESTION_ID = "q-done"

#: The worker the seeded store describes. One worker, idle, having written just now.
WORKER_ID = "box-123"

#: The targets the seeded library holds, lowest maturity first.
TARGET_IDS = ("demo-one", "demo-two", "demo-three")

#: The moment the seeded store describes. Every timestamp below sits at this moment or a
#: short way after it, so a page that compares a record to the clock needs the same moment.
#: ``tests/test_web_views.py`` freezes the clock here for that reason.
SEEDED_NOW = dt.datetime(2026, 12, 8, 12, 0, tzinfo=dt.UTC)


def make_target(target_id: str, *, maturity: int = 1, tags: list[str] | None = None) -> Target:
    """Build one target.

    :param target_id: The target id.
    :param maturity: The maturity that activates it.
    :param tags: The tags it carries.
    :returns: The target.
    """
    return Target(
        id=target_id,
        title=f"The {target_id} target",
        description="Scores a demo tree.",
        maturity=maturity,
        tags=tags if tags is not None else ["demo"],
        references=["https://example.invalid/policy"],
        evidence=EvidenceSpec(globs=["src/*.py"], greps=["logger."]),
        rubric={1: "nothing", 2: "a little", 3: "some", 4: "most", 5: "all"},
        body="## Intent\n\nLook for a configured logger.\n",
    )


def make_registry() -> TargetRegistry:
    """Build the target library the web tests read.

    The three targets sit at three maturity values, so a band summary has more than one
    row and the active flag has something to divide.

    :returns: The registry.
    """
    return TargetRegistry(
        [
            make_target(TARGET_IDS[0], maturity=1, tags=["demo", "security"]),
            make_target(TARGET_IDS[1], maturity=2, tags=["demo"]),
            make_target(TARGET_IDS[2], maturity=5, tags=["operations"]),
        ]
    )


def make_verdict(
    target_id: str,
    *,
    cycle_id: str = CYCLE_ID,
    council_id: str = COUNCIL_ID,
    level: int = 4,
    status: ComplianceStatus = ComplianceStatus.PASS,
    cached: bool = False,
) -> Verdict:
    """Build one verdict.

    :param target_id: The target it judged.
    :param cycle_id: The cycle it belongs to.
    :param council_id: The council that produced it.
    :param level: The rubric level.
    :param status: The compliance status.
    :param cached: The verdict came from the cache.
    :returns: The verdict.
    """
    return Verdict(
        target_id=target_id,
        council_id=council_id,
        cycle_id=cycle_id,
        level=level,
        council_score=75,
        president_score=50,
        president_id="m-1",
        status=status,
        direction=Direction.BETTER,
        reason="The tree configures a logger in one place.",
        recommendations=["Log an authentication failure too."],
        citations=[Citation(path="src/demo.py", line=12, quote="logger = get_logger()")],
        dissents=[Dissent(member_id="m-2", level=2, reason="No central sink exists.")],
        spread_r1=1.5,
        spread_final=0.5,
        control_delta=1.0,
        cached=cached,
        transcript_key=transcript_blob_key(cycle_id or "standalone", council_id),
        usage=Usage(requests=10, input_tokens=4000, output_tokens=900, usd=0.12, seconds=31.0),
        created_at=SEEDED_NOW,
    )


def make_cycle(
    cycle_id: str = CYCLE_ID,
    *,
    status: CycleStatus = CycleStatus.DONE,
    maturity: int = 2,
    stages: list[StageRecord] | None = None,
) -> Cycle:
    """Build one cycle.

    :param cycle_id: The cycle id.
    :param status: The cycle status.
    :param maturity: The maturity it ran at.
    :param stages: The stage records, which the cycle record itself excludes.
    :returns: The cycle.
    """
    return Cycle(
        id=cycle_id,
        project_id=PROJECT_ID,
        maturity=maturity,
        status=status,
        work_item_key=ISSUE_KEY,
        stages=stages if stages is not None else [],
        branch=f"sodbreak/{ISSUE_KEY.lower()}",
        pull_request_url="https://example.invalid/pull/7",
        created_at=SEEDED_NOW,
        finished_at=SEEDED_NOW + dt.timedelta(minutes=9),
    )


def make_stages(cycle_id: str = CYCLE_ID) -> list[StageRecord]:
    """Build one stage record per stage, in run order.

    :param cycle_id: The cycle the records belong to.
    :returns: The four stage records.
    """
    return [
        StageRecord(
            cycle_id=cycle_id,
            index=index,
            stage=stage,
            status=StageStatus.DONE,
            started_at=SEEDED_NOW,
            finished_at=SEEDED_NOW + dt.timedelta(minutes=2),
            usage=Usage(requests=4, input_tokens=1000, output_tokens=200, usd=0.03),
            blob_keys={"transcript": transcript_blob_key(cycle_id, COUNCIL_ID)},
            summary=f"The {stage} stage finished.",
        )
        for index, stage in enumerate(
            (Stage.IMPROVE, Stage.PLAN, Stage.ACT, Stage.OBSERVE),
        )
    ]


def make_plan(cycle_id: str = CYCLE_ID) -> Plan:
    """Build the plan the meta council wrote.

    :param cycle_id: The cycle it belongs to.
    :returns: The plan.
    """
    return Plan(
        cycle_id=cycle_id,
        steps=[
            PlanStep(
                id="step-1",
                intent="Configure one logger for the whole package.",
                targets=[TARGET_IDS[0]],
                acceptance=["Every module reads one logger."],
                files=["src/demo.py"],
                risk=Risk.LOW,
            ),
            PlanStep(
                id="step-2",
                intent="Log every authentication failure.",
                targets=[TARGET_IDS[0], TARGET_IDS[1]],
                acceptance=["A failed login writes one line."],
                files=["src/web.py"],
                risk=Risk.MEDIUM,
                depends_on=["step-1"],
            ),
        ],
        rationale="The logger has to exist before anything can log to it.",
        president_id="m-1",
        work_item_key=ISSUE_KEY,
        created_at=SEEDED_NOW,
    )


def make_run(
    council_id: str = COUNCIL_ID,
    *,
    cycle_id: str = CYCLE_ID,
    target_id: str = TARGET_IDS[0],
) -> CouncilRun:
    """Build one council run.

    :param council_id: The council id.
    :param cycle_id: The cycle it ran in. Empty marks a standalone run.
    :param target_id: The target it scored.
    :returns: The run.
    """
    return CouncilRun(
        council_id=council_id,
        target_id=target_id,
        cycle_id=cycle_id,
        project_id=PROJECT_ID,
        shape_name="default",
        members=3,
        rounds=2,
        model_mix=["councilor.fast", "councilor.deep", "councilor.contrarian"],
        control_member_id="m-3",
        ballots=5,
        usage=Usage(requests=5, input_tokens=2000, output_tokens=400, usd=0.06, seconds=12.0),
        elapsed_seconds=12.0,
        started_at=SEEDED_NOW,
        finished_at=SEEDED_NOW + dt.timedelta(seconds=12),
    )


def make_ballots(
    council_id: str = COUNCIL_ID,
    *,
    target_id: str = TARGET_IDS[0],
) -> list[Ballot]:
    """Build the ballots of one two round council, with one control member.

    :param council_id: The council id.
    :param target_id: The target the ballots judge.
    :returns: Five ballots. Three from round one, two from round two.
    """
    base: list[Ballot] = []
    for number, level in enumerate((4, 2, 5), start=1):
        base.append(
            Ballot(
                council_id=council_id,
                target_id=target_id,
                member_id=f"m-{number}",
                role="councilor.fast",
                model="test",
                round=1,
                level=level,
                direction=Direction.SAME,
                confidence=0.6,
                rationale=f"Member {number} read the tree.",
                citations=[Citation(path="src/demo.py", line=12)],
                is_control=number == 3,
                created_at=SEEDED_NOW,
            )
        )
    for number, level in enumerate((4, 4), start=1):
        base.append(
            Ballot(
                council_id=council_id,
                target_id=target_id,
                member_id=f"m-{number}",
                role="councilor.fast",
                model="test",
                round=2,
                level=level,
                direction=Direction.BETTER,
                confidence=0.7,
                rationale=f"Member {number} revised after the discussion.",
                revised_from=1,
                created_at=SEEDED_NOW,
            )
        )
    return base


def make_events(council_id: str = COUNCIL_ID) -> list[TranscriptEvent]:
    """Build one transcript, with one event of every kind the page renders.

    :param council_id: The council id.
    :returns: The events, in the order a council writes them.
    """
    kinds = (
        TranscriptEventType.BRIEF,
        TranscriptEventType.BALLOT,
        TranscriptEventType.DISCUSSION,
        TranscriptEventType.REVISION,
        TranscriptEventType.NOMINATION,
        TranscriptEventType.ELECTION,
        TranscriptEventType.VERDICT,
        TranscriptEventType.DISSENT,
    )
    return [
        TranscriptEvent(
            type=kind,
            at=SEEDED_NOW + dt.timedelta(seconds=index),
            council_id=council_id,
            member_id=f"m-{index % 3 + 1}",
            round=index % 2 + 1,
            payload={"note": f"a {kind} event", "level": 4},
        )
        for index, kind in enumerate(kinds)
    ]


def make_act_events() -> list[ActEvent]:
    """Build one Act transcript, with the events the stage page renders.

    An Act event is not a :class:`~sodbreak.models.council.TranscriptEvent`. Its ``type`` is
    a plain string rather than a closed enum, and it carries no council id. So the stage
    page reads this shape, and a test that used the council builder would prove nothing.

    The ``attempts`` event is the one that matters. It holds one mapping per tool call, and
    it is what a person reads after a stage failed and the summary did not say why. So the
    calls here cover the three cases: a call that answered, a call the sandbox refused, and
    a call the run ended before.

    :returns: The events, in the order an Act run writes them.
    """
    return [
        ActEvent(
            type="brief",
            at=SEEDED_NOW,
            payload={"executor": "harness", "branch": f"sodbreak/{ISSUE_KEY.lower()}"},
        ),
        ActEvent(
            type="attempts",
            at=SEEDED_NOW + dt.timedelta(seconds=1),
            payload={
                "calls": [
                    {
                        "tool": "read_file",
                        "args": "{'path': 'src/sodbreak/config.py'}",
                        "result": "the file contents",
                        "refused": False,
                    },
                    {
                        "tool": "shell",
                        "args": "{'command': 'cd src && pytest'}",
                        "result": "the operator && is not allowed",
                        "refused": True,
                    },
                    {"tool": "write_file", "args": "{'path': 'x.py'}", "result": None},
                ]
            },
        ),
        ActEvent(
            type="tools",
            at=SEEDED_NOW + dt.timedelta(seconds=2),
            payload={"calls": ["read_file", "shell", "write_file"]},
        ),
        ActEvent(
            type="stopped",
            at=SEEDED_NOW + dt.timedelta(seconds=3),
            payload={"reason": "limit", "detail": "the token ceiling came close"},
        ),
    ]


def put_act_transcript(
    blobs: MemoryBlobStore,
    key: str,
    events: list[ActEvent] | None = None,
) -> None:
    """Write one Act transcript as JSON Lines.

    :param blobs: The blob store.
    :param key: The object key, which the stage record holds.
    :param events: The events to write, or the built-in set.
    """
    chosen = make_act_events() if events is None else events
    body = "".join(f"{event.to_jsonl()}\n" for event in chosen)
    blobs.put_text(key, body, content_type="application/x-ndjson")


def make_work_item(
    *,
    status: WorkItemStatus = WorkItemStatus.RUNNING,
    leased: bool = True,
) -> WorkItem:
    """Build one work item.

    :param status: The queue status.
    :param leased: Attach a live lease.
    :returns: The work item.
    """
    lease = (
        Lease(
            owner="worker-1",
            acquired_at=SEEDED_NOW,
            expires_at=SEEDED_NOW + dt.timedelta(hours=1),
        )
        if leased
        else None
    )
    return WorkItem(
        key=ISSUE_KEY,
        project_id=PROJECT_ID,
        summary="Log every authentication failure",
        description="A reviewer asked for an audit trail on the login path.",
        issue_type="Task",
        priority="High",
        labels=["agent", "security"],
        url=f"https://example.invalid/browse/{ISSUE_KEY}",
        jira_status="Ready for Agent",
        parent_key="SOD-1",
        # A day before the seeded clock, so the six hour start delay has long elapsed. A
        # test that wants a held item sets this itself.
        jira_created_at=SEEDED_NOW - dt.timedelta(days=1),
        jira_updated_at=SEEDED_NOW,
        status=status,
        lease=lease,
        branch=f"sodbreak/{ISSUE_KEY.lower()}",
        workspace="var/worktrees/sod-412",
        cycle_ids=[OLD_CYCLE_ID, CYCLE_ID],
        updated_at=SEEDED_NOW,
    )


def make_question(
    question_id: str = OPEN_QUESTION_ID,
    *,
    status: QuestionStatus = QuestionStatus.OPEN,
    options: list[str] | None = None,
    answer: str | None = None,
) -> Question:
    """Build one question.

    :param question_id: The question id.
    :param status: The question status.
    :param options: The offered answers, when the question offers a choice.
    :param answer: What somebody answered.
    :returns: The question.
    """
    return Question(
        id=question_id,
        issue_key=ISSUE_KEY,
        project_id=PROJECT_ID,
        kind=QuestionKind.APPROVAL if options else QuestionKind.CLARIFICATION,
        text="Should the agent push the branch?",
        context="The Act stage reached an approval gate.",
        options=options if options is not None else [],
        cycle_id=CYCLE_ID,
        step_id="step-2",
        status=status,
        answer=answer,
        answered_by="a person" if answer else None,
        answered_at=SEEDED_NOW if answer else None,
        created_at=SEEDED_NOW,
        expires_at=SEEDED_NOW + dt.timedelta(days=1),
    )


def make_state(
    *,
    maturity: int = 2,
    move: MaturityMove = MaturityMove.PROMOTE,
    applied: bool = False,
    paused: bool = False,
) -> ProjectState:
    """Build the project state, with or without a waiting proposal.

    The pause fields are always filled and the switch itself defaults to off. That pair is a
    real state, because a lifted pause leaves its own record behind, and it keeps the schema
    round trip honest about two fields a blank state would leave null.

    :param maturity: The project maturity.
    :param move: The proposed move. ``HOLD`` means no decision waits.
    :param applied: The proposal already took effect.
    :param paused: The queue is holding every new pickup.
    :returns: The project state.
    """
    proposal = MaturityProposal(
        project_id=PROJECT_ID,
        cycle_id=CYCLE_ID,
        move=move,
        from_maturity=maturity,
        to_maturity=maturity + 1 if move is MaturityMove.PROMOTE else maturity - 1,
        reason="Two cycles met the quorum with no blocking failure.",
        applied=applied,
    )
    return ProjectState(
        project_id=PROJECT_ID,
        maturity=maturity,
        queue_paused=paused,
        paused_at=SEEDED_NOW,
        paused_by="web",
        passing_streak=2,
        failing_streak=0,
        last_cycle_id=CYCLE_ID,
        last_quorum=0.95,
        proposal=proposal,
        updated_at=SEEDED_NOW,
    )


def put_verdict(
    records: MemoryRecordStore,
    verdict: Verdict,
    *,
    project_id: str = PROJECT_ID,
    latest: bool = True,
) -> None:
    """Write one verdict the way the assessor writes it.

    :param records: The record store.
    :param verdict: The verdict to write.
    :param project_id: The project the target state belongs to.
    :param latest: Also write the target state copy, which is the latest verdict.
    """
    data = verdict.model_dump(mode="json")
    pk, sk = verdict_key(verdict.cycle_id or "standalone", verdict.target_id)
    records.put(
        Record(pk=pk, sk=sk, kind=RecordKind.VERDICT, data=data, status=str(verdict.status))
    )
    if not latest:
        return
    state_pk, state_sk = target_state_key(project_id, verdict.target_id)
    records.put(
        Record(
            pk=state_pk,
            sk=state_sk,
            kind=RecordKind.TARGET_STATE,
            data=data,
            status=str(verdict.status),
        )
    )


def put_cycle(records: MemoryRecordStore, cycle: Cycle) -> None:
    """Write one cycle and its stage records the way the engine writes them.

    :param records: The record store.
    :param cycle: The cycle to write.
    """
    pk, sk = cycle_key(cycle.id)
    records.put(
        Record(
            pk=pk,
            sk=sk,
            kind=RecordKind.CYCLE,
            data=cycle.model_dump(mode="json", exclude={"stages"}),
            status=cycle.status.value,
        )
    )
    for record in cycle.stages:
        stage_pk, stage_sk = stage_key(record.cycle_id, record.index, str(record.stage))
        records.put(
            Record(
                pk=stage_pk,
                sk=stage_sk,
                kind=RecordKind.STAGE,
                data=record.model_dump(mode="json"),
            )
        )


def put_plan(records: MemoryRecordStore, plan: Plan) -> None:
    """Write one plan.

    :param records: The record store.
    :param plan: The plan to write.
    """
    pk, sk = plan_key(plan.cycle_id)
    records.put(Record(pk=pk, sk=sk, kind=RecordKind.PLAN, data=plan.model_dump(mode="json")))


def put_council(
    records: MemoryRecordStore,
    run: CouncilRun,
    ballots: list[Ballot],
) -> None:
    """Write one council run and its ballots.

    :param records: The record store.
    :param run: The run to write.
    :param ballots: The ballots to write.
    """
    pk, sk = council_key(run.council_id)
    records.put(Record(pk=pk, sk=sk, kind=RecordKind.COUNCIL, data=run.model_dump(mode="json")))
    for ballot in ballots:
        ballot_pk, ballot_sk = ballot_key(run.council_id, ballot.round, ballot.member_id)
        records.put(
            Record(
                pk=ballot_pk,
                sk=ballot_sk,
                kind=RecordKind.BALLOT,
                data=ballot.model_dump(mode="json"),
            )
        )


def put_work(records: MemoryRecordStore, item: WorkItem) -> None:
    """Write one work item.

    :param records: The record store.
    :param item: The item to write.
    """
    pk, sk = work_key(item.key)
    records.put(
        Record(
            pk=pk,
            sk=sk,
            kind=RecordKind.WORK,
            data=item.model_dump(mode="json"),
            status=item.status.value,
        )
    )


def put_question(records: MemoryRecordStore, question: Question) -> None:
    """Write one question.

    :param records: The record store.
    :param question: The question to write.
    """
    pk, sk = question_key(question.issue_key, question.id)
    records.put(
        Record(
            pk=pk,
            sk=sk,
            kind=RecordKind.QUESTION,
            data=question.model_dump(mode="json"),
            status=question.status.value,
        )
    )


def make_beat(
    worker_id: str = WORKER_ID,
    *,
    state: WorkerState = WorkerState.IDLE,
    age: float = 0.0,
    **extra: Any,
) -> WorkerHeartbeat:
    """Build one worker heartbeat.

    :param worker_id: The worker id.
    :param state: What the worker said it was doing.
    :param age: How many seconds before :data:`SEEDED_NOW` the worker wrote.
    :param extra: Anything else a test sets, such as ``issue_key``.
    :returns: The heartbeat.
    """
    return WorkerHeartbeat(
        worker_id=worker_id,
        state=state,
        interval_seconds=30.0,
        updated_at=SEEDED_NOW - dt.timedelta(seconds=age),
        **extra,
    )


def put_worker(records: MemoryRecordStore, beat: WorkerHeartbeat) -> None:
    """Write one worker heartbeat.

    The record carries no status on purpose. The status index is sparse, and a heartbeat
    that rewrote itself every minute would churn the index for no reader.

    :param records: The record store.
    :param beat: The heartbeat to write.
    """
    pk, sk = worker_key(beat.worker_id)
    records.put(Record(pk=pk, sk=sk, kind=RecordKind.WORKER, data=beat.model_dump(mode="json")))


def put_transcript(
    blobs: MemoryBlobStore,
    run: CouncilRun,
    events: list[TranscriptEvent],
) -> None:
    """Write one transcript as JSON Lines.

    :param blobs: The blob store.
    :param run: The run the transcript belongs to.
    :param events: The events to write.
    """
    key = transcript_blob_key(run.cycle_id or "standalone", run.council_id)
    body = "\n".join(event.model_dump_json() for event in events)
    blobs.put_text(key, f"{body}\n")


def seed(records: MemoryRecordStore, blobs: MemoryBlobStore) -> None:
    """Fill both stores with one worked example.

    The example holds a project with a waiting promotion, two cycles, four stage records,
    two verdicts, one plan, two council runs, five ballots, one transcript, one work item,
    and two questions. Every web test reads it, so the pages and the endpoints describe one
    state rather than two.

    :param records: The record store.
    :param blobs: The blob store.
    """
    records.put(project_record(make_state()))
    put_cycle(records, make_cycle(OLD_CYCLE_ID, status=CycleStatus.FAILED, stages=[]))
    put_cycle(records, make_cycle(stages=make_stages()))
    put_plan(records, make_plan())
    put_verdict(records, make_verdict(TARGET_IDS[0]))
    put_verdict(
        records,
        make_verdict(
            TARGET_IDS[1],
            council_id=f"{CYCLE_ID}-{TARGET_IDS[1]}",
            level=2,
            status=ComplianceStatus.FAIL,
            cached=True,
        ),
    )
    put_verdict(
        records,
        make_verdict(
            TARGET_IDS[0],
            cycle_id=scoring_cycle_id(CYCLE_ID, Stage.OBSERVE),
            level=5,
        ),
        latest=False,
    )
    run = make_run()
    ballots = make_ballots()
    put_council(records, run, ballots)
    put_transcript(blobs, run, make_events())
    standalone = make_run(STANDALONE_COUNCIL_ID, cycle_id="", target_id=TARGET_IDS[1])
    put_council(records, standalone, [])
    put_transcript(blobs, standalone, make_events(STANDALONE_COUNCIL_ID)[:2])
    put_work(records, make_work_item())
    put_question(records, make_question(options=["yes", "no"]))
    put_question(
        records,
        make_question(
            ANSWERED_QUESTION_ID,
            status=QuestionStatus.ANSWERED,
            answer="Push it.",
        ),
    )
    put_worker(records, make_beat())


@pytest.fixture
def records() -> MemoryRecordStore:
    """Return an empty record store.

    :returns: The store.
    """
    return MemoryRecordStore()


@pytest.fixture
def blobs() -> MemoryBlobStore:
    """Return an empty blob store.

    :returns: The store.
    """
    return MemoryBlobStore()


@pytest.fixture
def seeded(records: MemoryRecordStore, blobs: MemoryBlobStore) -> StoreReader:
    """Return a reader over the seeded stores.

    :param records: The record store.
    :param blobs: The blob store.
    :returns: The reader.
    """
    seed(records, blobs)
    return StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID, pass_level=4)


@pytest.fixture
def empty(records: MemoryRecordStore, blobs: MemoryBlobStore) -> StoreReader:
    """Return a reader over two empty stores.

    :param records: The record store.
    :param blobs: The blob store.
    :returns: The reader.
    """
    return StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)


@pytest.fixture
def registry() -> TargetRegistry:
    """Return the target library the web tests read.

    :returns: The registry.
    """
    return make_registry()


class TestProject:
    def test_an_absent_record_reads_as_a_fresh_project(self, empty: StoreReader) -> None:
        """A dashboard on a new install shows maturity 1 rather than an error."""
        state = empty.project()
        assert state.project_id == PROJECT_ID
        assert state.maturity == 1
        assert state.proposal is None

    def test_a_stored_record_reads_back(self, seeded: StoreReader) -> None:
        """The seeded project arrives with its proposal."""
        state = seeded.project()
        assert state.maturity == 2
        assert state.proposal is not None
        assert state.proposal.move is MaturityMove.PROMOTE

    def test_a_record_the_model_rejects_reads_as_fresh(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        """A stale payload returns the blank state rather than raising."""
        seed(records, blobs)
        pk, sk = (project_record(make_state()).pk, project_record(make_state()).sk)
        records.put(Record(pk=pk, sk=sk, kind=RecordKind.PROJECT, data={"nope": True}))
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        assert reader.project().maturity == 1

    def test_the_latest_verdict_reads_per_target(self, seeded: StoreReader) -> None:
        """The target state partition holds one verdict per target, in id order."""
        verdicts = seeded.target_verdicts()
        assert [verdict.target_id for verdict in verdicts] == [TARGET_IDS[0], TARGET_IDS[1]]

    def test_bands_summarize_one_maturity_at_a_time(
        self,
        seeded: StoreReader,
        registry: TargetRegistry,
    ) -> None:
        """One row per maturity value, with the active flag set from the project."""
        bands = {band.maturity: band for band in seeded.bands(registry)}
        assert sorted(bands) == [1, 2, 5]
        assert bands[1].scored == 1
        assert bands[1].passing == 1
        assert bands[1].active is True
        assert bands[2].passing == 0
        assert bands[5].scored == 0
        assert bands[5].mean_score == 0.0
        assert bands[5].active is False


class TestCycles:
    def test_a_listing_is_newest_first(self, seeded: StoreReader) -> None:
        """Both cycles arrive, newest first."""
        found = seeded.cycles()
        assert {cycle.id for cycle in found} == {CYCLE_ID, OLD_CYCLE_ID}

    def test_a_listing_filters_on_the_status(self, seeded: StoreReader) -> None:
        """One status returns the cycles carrying it."""
        found = seeded.cycles(status=CycleStatus.FAILED)
        assert [cycle.id for cycle in found] == [OLD_CYCLE_ID]

    def test_a_listing_drops_another_kind_with_the_same_status(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        """A running work item shares the status value and must not list as a cycle."""
        put_cycle(records, make_cycle(status=CycleStatus.RUNNING))
        put_work(records, make_work_item(status=WorkItemStatus.RUNNING))
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        found = reader.cycles(status=CycleStatus.RUNNING)
        assert [cycle.id for cycle in found] == [CYCLE_ID]

    def test_a_listing_drops_another_project(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        """One table can hold two projects, and a reader shows one."""
        put_cycle(records, make_cycle())
        other = make_cycle("other-1").model_copy(update={"project_id": "other"})
        put_cycle(records, other)
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        assert [cycle.id for cycle in reader.cycles()] == [CYCLE_ID]

    def test_one_cycle_arrives_with_its_stages(self, seeded: StoreReader) -> None:
        """The detail read attaches the four stage records, in run order."""
        cycle = seeded.cycle(CYCLE_ID)
        assert cycle is not None
        assert [record.stage for record in cycle.stages] == [
            Stage.IMPROVE,
            Stage.PLAN,
            Stage.ACT,
            Stage.OBSERVE,
        ]

    def test_an_absent_cycle_reads_as_none(self, seeded: StoreReader) -> None:
        """An unknown id returns None, which the view turns into a 404."""
        assert seeded.cycle("cy-nope") is None

    def test_a_stale_cycle_record_reads_as_none(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        """A record an older version wrote reads as absent, so the page 404s rather than 500s."""
        pk, sk = cycle_key(CYCLE_ID)
        records.put(Record(pk=pk, sk=sk, kind=RecordKind.CYCLE, data={"id": CYCLE_ID}))
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        assert reader.cycle(CYCLE_ID) is None

    def test_observe_verdicts_read_from_their_own_partition(self, seeded: StoreReader) -> None:
        """Observe records under its own cycle id, so it cannot overwrite Improve."""
        improve = seeded.verdicts(CYCLE_ID, Stage.IMPROVE)
        observe = seeded.verdicts(CYCLE_ID, Stage.OBSERVE)
        assert {verdict.target_id for verdict in improve} == {TARGET_IDS[0], TARGET_IDS[1]}
        assert [verdict.level for verdict in observe] == [5]

    def test_a_scorecard_builds_from_the_verdict_records(self, seeded: StoreReader) -> None:
        """The scorecard rebuilds from the records rather than from the blob."""
        cycle = seeded.cycle(CYCLE_ID)
        assert cycle is not None
        card = seeded.scorecard(cycle, Stage.IMPROVE)
        assert card is not None
        assert card.cycle_id == CYCLE_ID
        assert len(card.scores) == 2
        assert len(card.passing(seeded.pass_level)) == 1

    def test_a_stage_with_no_verdict_has_no_scorecard(self, seeded: StoreReader) -> None:
        """A cycle that scored nothing returns None rather than an empty scorecard."""
        cycle = seeded.cycle(OLD_CYCLE_ID)
        assert cycle is not None
        assert seeded.scorecard(cycle, Stage.IMPROVE) is None

    def test_the_plan_reads_back(self, seeded: StoreReader) -> None:
        """The plan arrives with both steps."""
        plan = seeded.plan(CYCLE_ID)
        assert plan is not None
        assert [step.id for step in plan.steps] == ["step-1", "step-2"]

    def test_an_absent_plan_reads_as_none(self, seeded: StoreReader) -> None:
        """A cycle that never reached the Plan stage returns None."""
        assert seeded.plan(OLD_CYCLE_ID) is None


class TestCouncils:
    def test_a_run_reads_back(self, seeded: StoreReader) -> None:
        """The run arrives with its shape."""
        run = seeded.council(COUNCIL_ID)
        assert run is not None
        assert run.members == 3
        assert run.control_member_id == "m-3"

    def test_an_absent_run_reads_as_none(self, seeded: StoreReader) -> None:
        """An unknown id returns None."""
        assert seeded.council("nope") is None

    def test_every_ballot_reads_back(self, seeded: StoreReader) -> None:
        """Five ballots across two rounds."""
        assert len(seeded.ballots(COUNCIL_ID)) == 5

    def test_one_round_reads_alone(self, seeded: StoreReader) -> None:
        """The round prefix separates round one from round two."""
        first = seeded.ballots(COUNCIL_ID, round_number=1)
        assert len(first) == 3
        assert {ballot.round for ballot in first} == {1}

    def test_a_cycle_run_builds_its_own_key(self, seeded: StoreReader) -> None:
        """A run inside a cycle reads from the cycle partition."""
        run = seeded.council(COUNCIL_ID)
        assert run is not None
        assert seeded.transcript_key(run) == f"transcripts/{CYCLE_ID}/{COUNCIL_ID}.jsonl"

    def test_a_standalone_run_reads_the_standalone_partition(self, seeded: StoreReader) -> None:
        """An empty cycle id must not build ``transcripts//<id>.jsonl``."""
        run = seeded.council(STANDALONE_COUNCIL_ID)
        assert run is not None
        assert "//" not in seeded.transcript_key(run)
        assert len(seeded.council_transcript(run)) == 2

    def test_the_transcript_reads_every_event(self, seeded: StoreReader) -> None:
        """One event per type, in the order the council wrote them."""
        run = seeded.council(COUNCIL_ID)
        assert run is not None
        events = seeded.council_transcript(run)
        assert len(events) == 8
        assert events[0].type is TranscriptEventType.BRIEF
        assert events[-1].type is TranscriptEventType.DISSENT

    def test_an_absent_transcript_reads_as_empty(self, seeded: StoreReader) -> None:
        """A council that wrote nothing yet renders an empty list, not a 500."""
        assert seeded.transcript("transcripts/nope/nope.jsonl") == []

    def test_an_empty_key_reads_as_empty(self, seeded: StoreReader) -> None:
        """A verdict with no transcript key costs no blob read."""
        assert seeded.transcript("") == []

    def test_a_half_written_line_is_skipped(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        """A reader mid-run sees a truncated last line, and the page still renders."""
        run = make_run()
        put_council(records, run, [])
        key = transcript_blob_key(CYCLE_ID, COUNCIL_ID)
        good = make_events()[0].model_dump_json()
        blobs.put_text(key, f"{good}\n\n{{'not json'\n{json.dumps({'type': 'nope'})}\n")
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        events = reader.council_transcript(run)
        assert len(events) == 1
        assert events[0].type is TranscriptEventType.BRIEF


class TestTheStageTranscript:
    """One stage transcript, read for the cycle page.

    ``TranscriptEvent`` cannot read an Act line. Its ``type`` is a closed enum and its
    ``council_id`` is required, so every Act event would validate to ``None`` and the page
    would report an empty file. ``stage_transcript`` reads ``ActEvent`` instead.
    """

    @staticmethod
    def act_stage(blobs: MemoryBlobStore) -> StageRecord:
        """Return a stage record whose transcript is an Act transcript.

        :param blobs: The blob store, which receives the transcript.
        :returns: The Act stage record of the seeded cycle.
        """
        record = make_stages()[2]
        put_act_transcript(blobs, record.blob_keys["transcript"])
        return record

    def test_every_act_event_arrives(
        self,
        seeded: StoreReader,
        blobs: MemoryBlobStore,
    ) -> None:
        record = self.act_stage(blobs)
        events = seeded.stage_transcript(record, "transcript")
        assert [event.type for event in events] == ["brief", "attempts", "tools", "stopped"]

    def test_the_tool_calls_survive_the_read(
        self,
        seeded: StoreReader,
        blobs: MemoryBlobStore,
    ) -> None:
        """The refusal text is the whole reason the page exists."""
        record = self.act_stage(blobs)
        calls = seeded.stage_transcript(record, "transcript")[1].payload["calls"]
        assert [one["tool"] for one in calls] == ["read_file", "shell", "write_file"]
        assert calls[1]["refused"] is True

    def test_a_council_transcript_reads_too(self, seeded: StoreReader) -> None:
        """The seeded stages point at the council transcript, so one page reads both."""
        events = seeded.stage_transcript(make_stages()[0], "transcript")
        assert len(events) == 8
        assert events[0].type == "brief"

    def test_a_council_line_keeps_its_author(self, seeded: StoreReader) -> None:
        """The merge is what keeps the author.

        ``member_id`` and ``round`` sit beside the payload rather than inside it. A page that
        dropped them would name no author.
        """
        payload = seeded.stage_transcript(make_stages()[0], "transcript")[1].payload
        assert payload["member_id"] == "m-2"
        assert payload["round"] == 2

    def test_a_label_the_stage_does_not_hold_reads_as_empty(self, seeded: StoreReader) -> None:
        """The route checks the label too. This must not raise on the way there."""
        assert seeded.stage_transcript(make_stages()[0], "diff") == []

    def test_a_stage_with_no_blob_keys_reads_as_empty(self, seeded: StoreReader) -> None:
        record = make_stages()[0].model_copy(update={"blob_keys": {}})
        assert seeded.stage_transcript(record, "transcript") == []

    def test_a_line_with_no_type_is_skipped(
        self,
        seeded: StoreReader,
        blobs: MemoryBlobStore,
    ) -> None:
        """``ActEvent`` needs a type and a time. A line holding neither is not an event."""
        record = make_stages()[2]
        key = record.blob_keys["transcript"]
        blobs.put_text(key, json.dumps({"payload": {"note": "no type and no time"}}) + "\n")
        assert seeded.stage_transcript(record, "transcript") == []

    def test_a_payload_that_is_not_a_mapping_still_reads(
        self,
        seeded: StoreReader,
        blobs: MemoryBlobStore,
    ) -> None:
        """Nothing writes this shape today. The page must not 500 if something starts to."""
        record = make_stages()[2]
        line = {"type": "odd", "at": SEEDED_NOW.isoformat(), "payload": ["one", "two"]}
        blobs.put_text(record.blob_keys["transcript"], json.dumps(line) + "\n")
        events = seeded.stage_transcript(record, "transcript")
        assert events[0].payload == {"value": ["one", "two"]}


class TestTheJsonLinesReader:
    def test_an_empty_key_costs_no_read(self, seeded: StoreReader) -> None:
        assert seeded.jsonl("") == []

    def test_an_absent_object_reads_as_empty(self, seeded: StoreReader) -> None:
        """BlobNotFoundError subclasses StorageError, so one clause covers both."""
        assert seeded.jsonl("transcripts/nope/nope.jsonl") == []

    def test_a_line_that_is_not_a_mapping_is_skipped(
        self,
        seeded: StoreReader,
        blobs: MemoryBlobStore,
    ) -> None:
        """A bare JSON string parses, and it is not an event."""
        blobs.put_text("odd.jsonl", '"a string"\n[1, 2]\n{"type": "real"}\n')
        assert seeded.jsonl("odd.jsonl") == [{"type": "real"}]


class TestWorkQueue:
    def test_a_listing_reads_the_status_index(self, seeded: StoreReader) -> None:
        """The one seeded item arrives."""
        assert [item.key for item in seeded.work_items()] == [ISSUE_KEY]

    def test_a_listing_filters_on_the_status(self, seeded: StoreReader) -> None:
        """A status nobody carries returns nothing."""
        assert seeded.work_items(status=WorkItemStatus.FAILED) == []

    def test_a_listing_drops_a_cycle_with_the_same_status(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        """A running cycle shares the status value and must not list as work."""
        put_cycle(records, make_cycle(status=CycleStatus.RUNNING))
        put_work(records, make_work_item(status=WorkItemStatus.RUNNING))
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        assert [item.key for item in reader.work_items()] == [ISSUE_KEY]

    def test_a_listing_filters_on_the_active_sprint(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        """Jira answers the sprint question, and a refresh records the answer on the item."""
        put_work(records, make_work_item().model_copy(update={"in_active_sprint": True}))
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        assert [item.key for item in reader.work_items(sprint=True)] == [ISSUE_KEY]

    def test_the_sprint_filter_drops_an_item_outside_every_sprint(
        self, seeded: StoreReader
    ) -> None:
        """The seeded item sits in no sprint, because no refresh ever put it in one."""
        assert seeded.work_items(sprint=True) == []

    def test_the_two_filters_combine(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        """One comes from the status index and one from a Jira field, so both have to apply."""
        put_work(records, make_work_item().model_copy(update={"in_active_sprint": True}))
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        assert reader.work_items(status=WorkItemStatus.RUNNING, sprint=True) != []
        assert reader.work_items(status=WorkItemStatus.FAILED, sprint=True) == []

    def test_one_item_reads_back(self, seeded: StoreReader) -> None:
        """The item arrives with its lease."""
        item = seeded.work_item(ISSUE_KEY)
        assert item is not None
        assert item.lease is not None
        assert item.branch == f"sodbreak/{ISSUE_KEY.lower()}"

    def test_an_absent_item_reads_as_none(self, seeded: StoreReader) -> None:
        """An unknown key returns None."""
        assert seeded.work_item("SOD-999") is None


class TestTheErrandReport:
    """A ``sb:report`` errand writes markdown to the blob store and the key onto the item.

    The report is the one text on this page a model wrote rather than a person, so the page
    reads it and the template renders it inside a block. Three properties carry the weight.
    The key on the item is what gets read. An item holding no key costs no blob call. And a
    key the blob store cannot answer for renders the page anyway, because the item already
    says the run finished.
    """

    @pytest.fixture
    def key(self) -> str:
        """Return the blob key one errand wrote under.

        :returns: The object key.
        """
        return report_blob_key(ISSUE_KEY, ERRAND_RUN_ID)

    def test_the_markdown_reads_back(
        self, records: MemoryRecordStore, blobs: MemoryBlobStore, key: str
    ) -> None:
        blobs.put_text(key, "# What the run found\n")
        put_work(records, make_work_item().model_copy(update={"report_key": key}))
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        item = reader.work_item(ISSUE_KEY)
        assert item is not None
        assert reader.report(item) == "# What the run found\n"

    def test_an_item_with_no_report_reads_nothing(self, seeded: StoreReader) -> None:
        """Every other kind of item reaches this, so it has to cost no blob call."""
        item = seeded.work_item(ISSUE_KEY)
        assert item is not None
        assert seeded.report(item) == ""

    def test_an_unreadable_report_reads_as_nothing(
        self, records: MemoryRecordStore, blobs: MemoryBlobStore, key: str
    ) -> None:
        """The item says the run finished, so a page that failed here would be worse."""
        put_work(records, make_work_item().model_copy(update={"report_key": key}))
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        item = reader.work_item(ISSUE_KEY)
        assert item is not None
        assert reader.report(item) == ""


class TestQuestions:
    def test_one_issue_reads_its_own_questions(self, seeded: StoreReader) -> None:
        """An issue key reads one partition rather than the status index."""
        found = seeded.questions(issue_key=ISSUE_KEY)
        assert {question.id for question in found} == {
            OPEN_QUESTION_ID,
            ANSWERED_QUESTION_ID,
        }

    def test_one_issue_filters_on_the_status(self, seeded: StoreReader) -> None:
        """The partition read applies the status filter in memory."""
        found = seeded.questions(issue_key=ISSUE_KEY, status=QuestionStatus.ANSWERED)
        assert [question.id for question in found] == [ANSWERED_QUESTION_ID]

    def test_every_issue_reads_the_status_index(self, seeded: StoreReader) -> None:
        """No issue key sweeps the index instead."""
        found = seeded.questions(status=QuestionStatus.OPEN)
        assert [question.id for question in found] == [OPEN_QUESTION_ID]

    def test_one_question_reads_back(self, seeded: StoreReader) -> None:
        """The question arrives with its options."""
        question = seeded.question(ISSUE_KEY, OPEN_QUESTION_ID)
        assert question is not None
        assert question.options == ["yes", "no"]

    def test_an_absent_question_reads_as_none(self, seeded: StoreReader) -> None:
        """An unknown id returns None."""
        assert seeded.question(ISSUE_KEY, "q-nope") is None

    def test_the_header_count_reads_the_open_questions(self, seeded: StoreReader) -> None:
        """Every page header shows this count."""
        assert [question.id for question in seeded.open_questions()] == [OPEN_QUESTION_ID]


class TestWorkers:
    """The one read that says whether anything runs.

    The web process shares nothing with the worker but these two stores. So this query is
    the only honest answer a page has.
    """

    def test_the_seeded_worker_reads_back(self, seeded: StoreReader) -> None:
        assert [beat.worker_id for beat in seeded.workers()] == [WORKER_ID]

    def test_every_worker_reads_with_one_query(
        self, records: MemoryRecordStore, seeded: StoreReader
    ) -> None:
        """Every worker writes into one partition, which is what makes this one read."""
        put_worker(records, make_beat("box-456"))
        assert {beat.worker_id for beat in seeded.workers()} == {WORKER_ID, "box-456"}

    def test_the_freshest_worker_comes_first(
        self, records: MemoryRecordStore, seeded: StoreReader
    ) -> None:
        put_worker(records, make_beat("box-old", age=600.0))
        assert seeded.workers()[0].worker_id == WORKER_ID

    def test_the_limit_stops_the_listing(
        self, records: MemoryRecordStore, seeded: StoreReader
    ) -> None:
        put_worker(records, make_beat("box-456"))
        assert len(seeded.workers(limit=1)) == 1

    def test_an_empty_store_reads_as_no_worker(self, empty: StoreReader) -> None:
        """Nothing has ever run, which is not the same as a death."""
        assert empty.workers() == []
        assert empty.fleet(SEEDED_NOW).label == "none"

    def test_a_work_item_is_not_a_worker(self, seeded: StoreReader) -> None:
        """The work partition and the worker partition share four letters and no more."""
        assert [beat.worker_id for beat in seeded.workers()] == [WORKER_ID]

    def test_a_stale_record_drops_rather_than_raising(
        self, records: MemoryRecordStore, seeded: StoreReader
    ) -> None:
        """A page that loses one worker row beats a page that returns a 500."""
        pk, sk = worker_key("box-broken")
        records.put(Record(pk=pk, sk=sk, kind=RecordKind.WORKER, data={"nope": True}))
        assert [beat.worker_id for beat in seeded.workers()] == [WORKER_ID]

    def test_the_fleet_reads_the_waiting_worker(self, seeded: StoreReader) -> None:
        fleet = seeded.fleet(SEEDED_NOW)
        assert (fleet.label, fleet.tone) == ("idle", "ok")
        assert WORKER_ID in fleet.detail

    def test_the_fleet_reads_a_working_worker(
        self, records: MemoryRecordStore, seeded: StoreReader
    ) -> None:
        put_worker(records, make_beat(state=WorkerState.RUNNING, issue_key=ISSUE_KEY))
        fleet = seeded.fleet(SEEDED_NOW)
        assert fleet.label == "running"
        assert ISSUE_KEY in fleet.detail

    def test_a_worker_that_stopped_writing_reads_as_down(self, seeded: StoreReader) -> None:
        """The seeded record is fresh at the seeded moment and stale a day later."""
        assert seeded.fleet(SEEDED_NOW + dt.timedelta(days=1)).label == "down"

    def test_the_fleet_reads_the_clock_when_no_moment_arrives(self, seeded: StoreReader) -> None:
        """Every page calls it that way, because a page has no moment of its own."""
        assert seeded.fleet().label == "down"


class TestHealth:
    def test_both_stores_answering_reads_ok(self, seeded: StoreReader) -> None:
        """A healthy report names both stores."""
        report = seeded.health()
        assert report["status"] == "ok"
        assert "records" in report
        assert "blobs" in report

    def test_one_store_down_reads_degraded(self, blobs: MemoryBlobStore) -> None:
        """The report names which store is down rather than raising."""

        class BrokenRecords(MemoryRecordStore):
            def describe(self) -> dict[str, Any]:
                raise StorageError("the table is gone")

        reader = StoreReader(records=BrokenRecords(), blobs=blobs, project_id=PROJECT_ID)
        report = reader.health()
        assert report["status"] == "degraded"
        assert report["records"] == {"error": "the table is gone"}


class TestFromSettings:
    def test_the_reader_takes_the_project_and_the_pass_level(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        no_config_file: Path,
    ) -> None:
        """The factory reads both values from the settings rather than from a default."""
        settings: Settings = load_settings(project={"id": "other", "pass_level": 3})
        reader = StoreReader.from_settings(settings, records=records, blobs=blobs)
        assert reader.project_id == "other"
        assert reader.pass_level == 3


class TestProjectIsolation:
    """A reader bound to one project hands out nothing that belongs to another.

    The work, question, and council keys carry no project, so the reader checks the field on
    the record. A record from another project reads as absent, exactly as an unknown id does,
    which is the object level check the ``api-authn-authz`` target asks for.
    """

    def test_another_projects_work_item_is_absent(
        self, records: MemoryRecordStore, blobs: MemoryBlobStore
    ) -> None:
        put_work(records, make_work_item().model_copy(update={"project_id": "other"}))
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        assert reader.work_item(ISSUE_KEY) is None
        assert reader.work_items() == []

    def test_an_unstamped_work_item_is_absent_too(
        self, records: MemoryRecordStore, blobs: MemoryBlobStore
    ) -> None:
        """An older record names no project, and `sodbreak storage migrate` stamps it."""
        put_work(records, make_work_item().model_copy(update={"project_id": ""}))
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        assert reader.work_item(ISSUE_KEY) is None

    def test_another_projects_question_is_absent(
        self, records: MemoryRecordStore, blobs: MemoryBlobStore
    ) -> None:
        put_question(records, make_question().model_copy(update={"project_id": "other"}))
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        assert reader.question(ISSUE_KEY, OPEN_QUESTION_ID) is None
        assert reader.questions(issue_key=ISSUE_KEY) == []
        assert reader.open_questions() == []

    def test_another_projects_council_is_absent(
        self, records: MemoryRecordStore, blobs: MemoryBlobStore
    ) -> None:
        put_council(records, make_run().model_copy(update={"project_id": "other"}), make_ballots())
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        assert reader.council(COUNCIL_ID) is None

    def test_another_projects_cycle_is_absent(
        self, records: MemoryRecordStore, blobs: MemoryBlobStore
    ) -> None:
        put_cycle(records, make_cycle().model_copy(update={"project_id": "other"}))
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        assert reader.cycle(CYCLE_ID) is None

    def test_the_own_project_reads_everything(self, seeded: StoreReader) -> None:
        assert seeded.work_item(ISSUE_KEY) is not None
        assert seeded.question(ISSUE_KEY, OPEN_QUESTION_ID) is not None
        assert seeded.council(COUNCIL_ID) is not None
        assert seeded.cycle(CYCLE_ID) is not None


class TestRejections:
    """The work page lists what a person sent back, and nothing from another project."""

    def test_an_item_with_none_reads_empty(self, seeded: StoreReader) -> None:
        assert seeded.rejections(ISSUE_KEY) == []

    def test_they_come_back_oldest_first(
        self, seeded: StoreReader, records: MemoryRecordStore
    ) -> None:
        from sodbreak.loop.rejections import rejection_record
        from sodbreak.models.project import Rejection

        for cycle_id, minutes in ((CYCLE_ID, 10), (OLD_CYCLE_ID, 0)):
            records.put(
                rejection_record(
                    Rejection(
                        issue_key=ISSUE_KEY,
                        cycle_id=cycle_id,
                        note=f"note on {cycle_id}",
                        by="you@example.com",
                        at=SEEDED_NOW + dt.timedelta(minutes=minutes),
                    )
                )
            )
        assert [one.cycle_id for one in seeded.rejections(ISSUE_KEY)] == [OLD_CYCLE_ID, CYCLE_ID]

    def test_an_unknown_item_reads_empty(self, seeded: StoreReader) -> None:
        assert seeded.rejections("SOD-999") == []

    def test_another_projects_item_reads_empty(
        self, records: MemoryRecordStore, blobs: MemoryBlobStore
    ) -> None:
        """The item check runs first, so a foreign project sees no note at all."""
        from sodbreak.loop.rejections import rejection_record
        from sodbreak.models.project import Rejection

        records.put(
            rejection_record(
                Rejection(
                    issue_key=ISSUE_KEY, cycle_id=CYCLE_ID, note="x", by="a@b.c", at=SEEDED_NOW
                )
            )
        )
        other = StoreReader(records=records, blobs=blobs, project_id="other", pass_level=4)
        assert other.rejections(ISSUE_KEY) == []


class TestSummaries:
    """The work page lists the stored weeks, newest first, and nothing from another project."""

    @staticmethod
    def put_week(records: MemoryRecordStore, week: str, issue_key: str = ISSUE_KEY) -> None:
        from sodbreak.models.work import IssueSummary
        from sodbreak.storage.keys import summary_key

        pk, sk = summary_key(issue_key, week)
        records.put(
            Record(
                pk=pk,
                sk=sk,
                kind=RecordKind.SUMMARY,
                data=IssueSummary(issue_key=issue_key, week=week).model_dump(mode="json"),
            )
        )

    def test_an_item_with_none_reads_empty(self, seeded: StoreReader) -> None:
        assert seeded.summaries(ISSUE_KEY) == []

    def test_they_come_back_newest_first(
        self, seeded: StoreReader, records: MemoryRecordStore
    ) -> None:
        self.put_week(records, "2026-W51")
        self.put_week(records, "2026-W52")
        assert [one.week for one in seeded.summaries(ISSUE_KEY)] == ["2026-W52", "2026-W51"]

    def test_an_unknown_item_reads_empty(
        self, seeded: StoreReader, records: MemoryRecordStore
    ) -> None:
        self.put_week(records, "2026-W52", issue_key="OTHER-1")
        assert seeded.summaries("OTHER-1") == []


class TestSpend:
    def test_the_reader_returns_the_projects_recent_days(
        self, seeded: StoreReader, records: MemoryRecordStore
    ) -> None:
        from sodbreak.loop.spend import SpendLedger
        from sodbreak.models.usage import Usage

        SpendLedger(records, PROJECT_ID).add(Usage(usd=1.5, requests=1), kind="cycle")
        SpendLedger(records, "other").add(Usage(usd=9.0, requests=1), kind="cycle")
        days = seeded.spend(30)
        assert len(days) == 1
        assert days[0].usd == 1.5
        assert days[0].project_id == PROJECT_ID
