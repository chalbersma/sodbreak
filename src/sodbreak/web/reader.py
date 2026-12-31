"""The read layer the web application and the API share.

Every page and every endpoint reads through :class:`StoreReader`. One read layer means the
API and the HTML views cannot disagree about what a cycle holds, and it keeps Flask code
free of key building.

The reader reads and never writes. A write belongs to the loop, to the worker, or to
:class:`~sodbreak.jira.feedback.FeedbackChannel`. So a bug in a template cannot change a
stored record.

Two facts about the status index shape this module.

The index is shared, so a status value is not unique to one kind.
:class:`~sodbreak.models.cycle.CycleStatus` and
:class:`~sodbreak.models.work.WorkItemStatus` both carry ``running``, ``blocked``, ``done``,
and ``failed``. So every status read here filters on :attr:`Record.kind` as well.

The index holds no "every cycle" key. So a listing sweeps one status at a time and merges
the results. That costs one query per status, which is a handful of reads rather than a
scan over a growing table.

:var CYCLE_STATUSES: The statuses a cycle listing sweeps.
:var WORK_STATUSES: The statuses a work queue listing sweeps.
:var QUESTION_STATUSES: The statuses a question listing sweeps.
:var DEFAULT_LIMIT: How many rows a listing returns when the caller names no limit.
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ValidationError

from sodbreak.act.protocol import ActEvent
from sodbreak.councils.assessment import STANDALONE
from sodbreak.logging import get_logger
from sodbreak.loop.spend import SpendLedger
from sodbreak.loop.stages import scorecard_from, scoring_cycle_id
from sodbreak.models.council import Ballot, CouncilRun, TranscriptEvent, Verdict
from sodbreak.models.cycle import Cycle, CycleStatus, Stage, StageRecord
from sodbreak.models.plan import Plan
from sodbreak.models.project import Rejection
from sodbreak.models.score import ProjectState, Scorecard
from sodbreak.models.spend import DailySpend
from sodbreak.models.work import IssueSummary, Question, QuestionStatus, WorkItem, WorkItemStatus
from sodbreak.models.worker import WorkerFleet, WorkerHeartbeat
from sodbreak.storage.base import Record, RecordKind, StorageError
from sodbreak.storage.keys import (
    WORKER_PARTITION,
    ballot_round_prefix,
    council_key,
    cycle_key,
    plan_key,
    project_key,
    question_key,
    question_prefix,
    rejection_prefix,
    stage_prefix,
    summary_prefix,
    target_state_key,
    transcript_blob_key,
    verdict_prefix,
    work_key,
    worker_prefix,
)

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.config import Settings
    from sodbreak.storage.base import BlobStore, RecordStore
    from sodbreak.targets.registry import TargetRegistry

__all__ = [
    "CYCLE_STATUSES",
    "DEFAULT_LIMIT",
    "QUESTION_STATUSES",
    "WORK_STATUSES",
    "MaturityBand",
    "StoreReader",
]

LOGGER = get_logger(__name__)

#: The statuses a cycle listing sweeps.
CYCLE_STATUSES: tuple[CycleStatus, ...] = tuple(CycleStatus)

#: The statuses a work queue listing sweeps.
WORK_STATUSES: tuple[WorkItemStatus, ...] = tuple(WorkItemStatus)

#: The statuses a question listing sweeps.
QUESTION_STATUSES: tuple[QuestionStatus, ...] = tuple(QuestionStatus)

#: How many rows a listing returns when the caller names no limit.
DEFAULT_LIMIT = 25


@dataclass(frozen=True, slots=True)
class MaturityBand:
    """What one maturity band looks like on the dashboard.

    The dashboard plots a band rather than one project average. Raising maturity activates
    new targets, and a new target starts low by definition. One average would therefore
    collapse right after a success, which reads as a bug and discourages the thing the
    loop is for.

    :ivar maturity: The band, from 1 to 10.
    :ivar targets: How many targets sit in the band.
    :ivar scored: How many of them carry a recorded verdict.
    :ivar passing: How many of them pass at the configured pass level.
    :ivar mean_score: The mean 0 to 100 score across the scored targets.
    :ivar active: True when the band is at or below the project maturity.
    """

    maturity: int
    targets: int
    scored: int
    passing: int
    mean_score: float
    active: bool


@dataclass(slots=True)
class StoreReader:
    """Read what the loop recorded, for one project.

    Every read that names an object checks the object against :attr:`project_id`. A cycle,
    a council, a work item, and a question each carry the project they belong to, and a
    reader bound to another project returns ``None`` for them, exactly as it does for an id
    that exists nowhere. So a page cannot forget the object check, because the reader never
    hands it the object.

    The three store-wide reads, :meth:`health`, :meth:`workers`, and :meth:`fleet`, name no
    project. A worker serves every project, so its heartbeat belongs to none.

    :ivar records: The record store.
    :ivar blobs: The blob store, which holds the transcripts.
    :ivar project_id: Which project to read. One table holds several, and this is required
        rather than defaulted, so a reader bound to no project fails at construction rather
        than reading another project's records.
    :ivar pass_level: The rubric level that counts as a pass.
    """

    records: RecordStore
    blobs: BlobStore
    project_id: str
    pass_level: int = 4

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        records: RecordStore,
        blobs: BlobStore,
    ) -> StoreReader:
        """Build the reader from the resolved settings.

        :param settings: The resolved settings.
        :param records: The record store.
        :param blobs: The blob store.
        :returns: The reader.
        """
        return cls(
            records=records,
            blobs=blobs,
            project_id=settings.project.id,
            pass_level=settings.project.pass_level,
        )

    # --- the project -------------------------------------------------------------------

    def project(self) -> ProjectState:
        """Read the project record.

        An absent record returns a state at the lowest maturity rather than ``None``. A
        dashboard on a fresh install then renders a project with nothing scored, which is
        the truth, instead of an error page.

        :returns: The project state.
        """
        blank = ProjectState(project_id=self.project_id)
        pk, sk = project_key(self.project_id)
        found = self.records.get(pk, sk)
        if found is None:
            return blank
        return _validated(ProjectState, found.data) or blank

    def target_verdicts(self) -> list[Verdict]:
        """Read the latest verdict for every target, in target id order.

        The target state record holds it, so this is one query rather than a walk over
        every cycle.

        :returns: The verdicts, in target id order.
        """
        pk, prefix = target_state_key(self.project_id, "")
        return _models(Verdict, self.records.query(pk, sk_prefix=prefix))

    def bands(self, registry: TargetRegistry) -> list[MaturityBand]:
        """Summarize the project one maturity band at a time.

        :param registry: The loaded target library.
        :returns: One band per maturity value the library uses, lowest first.
        """
        latest = {verdict.target_id: verdict for verdict in self.target_verdicts()}
        maturity = self.project().maturity
        bands: list[MaturityBand] = []
        for level, targets in sorted(registry.by_maturity().items()):
            scored = [latest[target.id] for target in targets if target.id in latest]
            passing = [verdict for verdict in scored if verdict.level >= self.pass_level]
            mean = sum(verdict.council_score for verdict in scored) / len(scored) if scored else 0.0
            bands.append(
                MaturityBand(
                    maturity=level,
                    targets=len(targets),
                    scored=len(scored),
                    passing=len(passing),
                    mean_score=mean,
                    active=level <= maturity,
                )
            )
        return bands

    # --- cycles ------------------------------------------------------------------------

    def cycles(
        self,
        *,
        status: CycleStatus | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> list[Cycle]:
        """List cycles, newest first.

        A listed cycle holds no stage record. :meth:`cycle` reads those, because a list
        page shows one line per cycle and four stage records per row would cost a query
        per row.

        :param status: One status, or ``None`` for every status.
        :param limit: Stop after this many cycles.
        :returns: The cycles, newest first.
        """
        wanted = (status,) if status is not None else CYCLE_STATUSES
        found = self._by_status(RecordKind.CYCLE, wanted, limit)
        return [cycle for cycle in _models(Cycle, found) if cycle.project_id == self.project_id]

    def cycle(self, cycle_id: str) -> Cycle | None:
        """Read one cycle with its stage records.

        :param cycle_id: The cycle id.
        :returns: The cycle, or ``None`` when the store holds none.
        """
        pk, sk = cycle_key(cycle_id)
        found = self.records.get(pk, sk)
        if found is None:
            return None
        cycle = _validated(Cycle, found.data)
        if cycle is None or cycle.project_id != self.project_id:
            return None
        cycle.stages = _models(StageRecord, self.records.query(pk, sk_prefix=stage_prefix()))
        return cycle

    def verdicts(self, cycle_id: str, stage: Stage = Stage.IMPROVE) -> list[Verdict]:
        """Read the verdicts one scoring stage wrote.

        Observe records under its own cycle id, so a caller names the stage rather than
        the id. :func:`sodbreak.loop.stages.scoring_cycle_id` holds that rule.

        :param cycle_id: The cycle id.
        :param stage: Which scoring stage to read.
        :returns: The verdicts, in target id order.
        """
        pk, _ = cycle_key(scoring_cycle_id(cycle_id, stage))
        return _models(Verdict, self.records.query(pk, sk_prefix=verdict_prefix()))

    def scorecard(self, cycle: Cycle, stage: Stage = Stage.IMPROVE) -> Scorecard | None:
        """Build the scorecard of one scoring stage.

        The engine writes a scorecard blob, and this rebuilds it from the verdict records
        instead. The records are the durable copy, and
        :func:`sodbreak.loop.stages.scorecard_from` is the one mapping from a verdict onto
        a score.

        :param cycle: The cycle to read.
        :param stage: Which scoring stage to read.
        :returns: The scorecard, or ``None`` when the stage recorded no verdict.
        """
        verdicts = self.verdicts(cycle.id, stage)
        if not verdicts:
            return None
        return scorecard_from(
            verdicts,
            cycle_id=cycle.id,
            project_id=cycle.project_id,
            maturity=cycle.maturity,
        )

    def plan(self, cycle_id: str) -> Plan | None:
        """Read the plan the meta council wrote for one cycle.

        :param cycle_id: The cycle id.
        :returns: The plan, or ``None`` when the Plan stage recorded none.
        """
        pk, sk = plan_key(cycle_id)
        found = self.records.get(pk, sk)
        return None if found is None else _validated(Plan, found.data)

    # --- councils ----------------------------------------------------------------------

    def council(self, council_id: str) -> CouncilRun | None:
        """Read one council run.

        :param council_id: The council id.
        :returns: The run, or ``None`` when the store holds none.
        """
        pk, sk = council_key(council_id)
        found = self.records.get(pk, sk)
        run = None if found is None else _validated(CouncilRun, found.data)
        if run is None or run.project_id != self.project_id:
            return None
        return run

    def ballots(self, council_id: str, *, round_number: int | None = None) -> list[Ballot]:
        """Read the ballots of one council.

        :param council_id: The council id.
        :param round_number: One round, or ``None`` for every round.
        :returns: The ballots, in round then member order.
        """
        pk, _ = council_key(council_id)
        prefix = ballot_round_prefix(round_number)
        return _models(Ballot, self.records.query(pk, sk_prefix=prefix))

    def transcript_key(self, run: CouncilRun) -> str:
        """Return the blob key of one council transcript.

        A standalone run carries an empty cycle id, and the writer stores it under the
        ``standalone`` partition. So a caller that joined the id into the key itself would
        build ``transcripts//<id>.jsonl`` and read nothing. One method holds the rule.

        :param run: The council run.
        :returns: The object key.
        """
        return transcript_blob_key(run.cycle_id or STANDALONE, run.council_id)

    def council_transcript(self, run: CouncilRun) -> list[TranscriptEvent]:
        """Read the transcript of one council run.

        :param run: The council run.
        :returns: The events, in the order the council wrote them.
        """
        return self.transcript(self.transcript_key(run))

    def transcript(self, key: str) -> list[TranscriptEvent]:
        """Read one council transcript from the blob store.

        :param key: The object key, which :attr:`Verdict.transcript_key` holds.
        :returns: The events, in the order the council wrote them.
        """
        events: list[TranscriptEvent] = []
        for line in self.jsonl(key):
            event = _validated(TranscriptEvent, line)
            if event is not None:
                events.append(event)
        return events

    def stage_transcript(self, record: StageRecord, label: str) -> list[ActEvent]:
        """Read one transcript a stage recorded.

        A council transcript and an Act transcript are both JSON Lines holding a type, a
        time, and a payload. :class:`~sodbreak.models.council.TranscriptEvent` cannot read
        an Act line, because its ``type`` is a closed enum and it needs a council id. So
        this reads into :class:`~sodbreak.act.protocol.ActEvent`, whose ``type`` is a plain
        string.

        Any other top level value joins the payload. A council line carries ``member_id``
        and ``round`` beside the payload, and dropping them would render a council
        transcript with the author missing. So one page reads both shapes.

        :param record: The stage that holds the key.
        :param label: Which blob key to read, such as ``transcript``.
        :returns: The events, in the order the stage wrote them, or an empty list when the
            stage recorded no such key.
        """
        events: list[ActEvent] = []
        for line in self.jsonl(record.blob_keys.get(label, "")):
            payload = line.pop("payload", {})
            kept = {key: line.pop(key) for key in ("type", "at") if key in line}
            if not isinstance(payload, dict):
                payload = {"value": payload}
            event = _validated(ActEvent, {**kept, "payload": {**line, **payload}})
            if event is not None:
                events.append(event)
        return events

    def jsonl(self, key: str) -> list[dict[str, Any]]:
        """Read one JSON Lines object and return the lines it holds.

        A line this reader cannot parse is skipped rather than raising, because a half
        written last line is what a reader sees mid-run. The htmx poll on the council page
        then shows the events so far and picks up the rest on the next poll.

        :param key: The object key, or an empty string for nothing to read.
        :returns: One mapping per readable line, in file order.
        """
        if not key:
            return []
        try:
            text = self.blobs.get_text(key)
        except StorageError:
            # BlobNotFoundError subclasses StorageError, so one clause covers an absent
            # transcript and an unreachable bucket. A page renders either way.
            return []
        lines: list[dict[str, Any]] = []
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                lines.append(parsed)
        return lines

    # --- the work queue ----------------------------------------------------------------

    def work_items(
        self,
        *,
        status: WorkItemStatus | None = None,
        sprint: bool = False,
        limit: int = DEFAULT_LIMIT,
    ) -> list[WorkItem]:
        """List work items, newest first.

        The sprint filter runs here rather than in the index, because sprint membership is
        not a status and the table carries one status index. It drops items the index
        already returned, so the limit counts items before the filter. A page asking for
        both a status and a sprint can therefore return fewer than the limit while more
        matching items exist. That is the cost of filtering a status index on a second
        field, and the alternative is a query Jira answers rather than the store.

        :param status: One status, or ``None`` for every status.
        :param sprint: Keep only the items Jira reports in an open sprint.
        :param limit: Stop after this many items.
        :returns: The items, newest first.
        """
        wanted = (status,) if status is not None else WORK_STATUSES
        found = [
            item
            for item in _models(WorkItem, self._by_status(RecordKind.WORK, wanted, limit))
            if item.project_id == self.project_id
        ]
        return [item for item in found if item.in_active_sprint] if sprint else found

    def work_item(self, issue_key: str) -> WorkItem | None:
        """Read one work item.

        :param issue_key: The Jira issue key, such as ``SOD-412``.
        :returns: The item, or ``None`` when the store holds none for this project.
        """
        pk, sk = work_key(issue_key)
        found = self.records.get(pk, sk)
        item = None if found is None else _validated(WorkItem, found.data)
        if item is None or item.project_id != self.project_id:
            return None
        return item

    def spend(self, days: int = 90) -> list[DailySpend]:
        """Read what this project spent over the last so many days, oldest first.

        :param days: How many calendar days back from today, today included.
        :returns: The days that hold a record.
        """
        return SpendLedger(self.records, self.project_id).recent(days)

    def summaries(self, issue_key: str) -> list[IssueSummary]:
        """Read every stored week of one item, newest first.

        The work page lists them so a person sees which weeks have a comment, how many
        rows each holds, and can ask for one to be posted again.

        :param issue_key: The Jira issue key.
        :returns: The weeks. Empty when the item is absent or no week was recorded.
        """
        if self.work_item(issue_key) is None:
            return []
        pk, _ = work_key(issue_key)
        found = _models(IssueSummary, self.records.query(pk, sk_prefix=summary_prefix()))
        return sorted(found, key=lambda week: week.week, reverse=True)

    def rejections(self, issue_key: str) -> list[Rejection]:
        """Read every rejection a person wrote on one item, oldest first.

        The work page lists them beside the cycles, so a reader sees what was delivered
        and why it was sent back. The item itself is read first, so an issue another
        project owns answers with nothing, as :meth:`work_item` does.

        :param issue_key: The Jira issue key.
        :returns: The rejections. Empty when the item is absent or nobody rejected a cycle.
        """
        if self.work_item(issue_key) is None:
            return []
        pk, _ = work_key(issue_key)
        found = [
            rejection
            for record in self.records.query(pk, sk_prefix=rejection_prefix())
            if record.kind is RecordKind.REJECTION
            and (rejection := _validated(Rejection, record.data)) is not None
        ]
        found.sort(key=lambda rejection: rejection.at)
        return found

    def report(self, item: WorkItem) -> str:
        """Read the markdown one ``sb:report`` errand wrote.

        The text is what a model wrote, so the template renders it inside a block rather
        than as markup. See the module docstring of :mod:`sodbreak.web.views.work`.

        An unreadable report returns an empty string rather than raising. The work item
        already says the run finished, and a page that said so and then failed would be
        worse than a page that says the report is gone.

        :param item: The work item the errand ran for.
        :returns: The markdown, or an empty string when the item holds no report and when
            the blob store cannot answer for one.
        """
        if not item.report_key:
            return ""
        try:
            return self.blobs.get_text(item.report_key)
        except StorageError:
            # BlobNotFoundError subclasses StorageError, so one clause covers a report the
            # store never got and a bucket it cannot reach.
            LOGGER.warning("the report for %s is unreadable at %s", item.key, item.report_key)
            return ""

    def questions(
        self,
        *,
        issue_key: str | None = None,
        status: QuestionStatus | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> list[Question]:
        """List questions.

        An issue key reads one work partition, which returns every question on that issue
        in id order. No issue key reads the status index instead, which returns the newest
        questions across every issue.

        :param issue_key: One issue, or ``None`` for every issue.
        :param status: One status, or ``None`` for every status.
        :param limit: Stop after this many questions.
        :returns: The questions.
        """
        if issue_key is None:
            wanted = (status,) if status is not None else QUESTION_STATUSES
            found = _models(Question, self._by_status(RecordKind.QUESTION, wanted, limit))
            return [question for question in found if question.project_id == self.project_id]
        pk, _ = work_key(issue_key)
        found = [
            question
            for question in _models(Question, self.records.query(pk, sk_prefix=question_prefix()))
            if question.project_id == self.project_id
        ]
        if status is not None:
            found = [question for question in found if question.status is status]
        return found[:limit]

    def question(self, issue_key: str, question_id: str) -> Question | None:
        """Read one question.

        :param issue_key: The Jira issue key.
        :param question_id: The question id.
        :returns: The question, or ``None`` when the store holds none for this project.
        """
        pk, sk = question_key(issue_key, question_id)
        found = self.records.get(pk, sk)
        question = None if found is None else _validated(Question, found.data)
        if question is None or question.project_id != self.project_id:
            return None
        return question

    def open_questions(self, limit: int = DEFAULT_LIMIT) -> list[Question]:
        """List the questions that still wait on a person.

        Every page header shows this count, so it gets its own method.

        :param limit: Stop after this many questions.
        :returns: The open questions, newest first.
        """
        return self.questions(status=QuestionStatus.OPEN, limit=limit)

    # --- the workers ---------------------------------------------------------------------

    def workers(self, limit: int = DEFAULT_LIMIT) -> list[WorkerHeartbeat]:
        """Read what every worker last said about itself.

        The web process shares nothing with a worker but the two stores, so this query is
        the only way a page can say whether anything runs. One query returns every worker,
        because every worker writes into one partition.

        A heartbeat carries no status, so the status index never holds one. That is why
        this reads a partition rather than a status.

        :param limit: Stop after this many workers.
        :returns: The heartbeats, the freshest first.
        """
        found = _models(
            WorkerHeartbeat,
            self.records.query(WORKER_PARTITION, sk_prefix=worker_prefix()),
        )
        found.sort(key=lambda beat: beat.updated_at, reverse=True)
        return found[:limit]

    def fleet(self, now: dt.datetime | None = None) -> WorkerFleet:
        """Reduce every worker to the one word the page header shows.

        :param now: The current time. ``None`` reads the clock.
        :returns: The fleet.
        """
        return WorkerFleet.of(self.workers(), now or dt.datetime.now(tz=dt.UTC))

    # --- health ------------------------------------------------------------------------

    def health(self) -> dict[str, Any]:
        """Report whether both stores answer.

        The report says ``degraded`` rather than raising, because a readiness probe needs
        the body to name which store is down. A raised exception says only that the
        process is up.

        :returns: A JSON ready mapping holding one entry per store.
        """
        report: dict[str, Any] = {"status": "ok"}
        for name, store in (("records", self.records), ("blobs", self.blobs)):
            try:
                report[name] = store.describe()
            except StorageError as exc:
                report[name] = {"error": str(exc)}
                report["status"] = "degraded"
        return report

    # --- internals ---------------------------------------------------------------------

    def _by_status(self, kind: RecordKind, statuses: tuple[Any, ...], limit: int) -> list[Record]:
        """Read one kind of record across several statuses, newest first.

        The status index is shared across kinds, so the ``kind`` filter is what keeps a
        blocked work item out of a cycle listing.

        :param kind: The record kind to keep.
        :param statuses: The status values to sweep.
        :param limit: Stop after this many records.
        :returns: The records, newest first.
        """
        found: list[Record] = []
        for status in statuses:
            found += [
                record
                for record in self.records.query_status(str(status), limit=limit)
                if record.kind is kind
            ]
        found.sort(key=lambda record: record.updated_at, reverse=True)
        return found[:limit]


def _validated[Model: BaseModel](model: type[Model], data: dict[str, Any]) -> Model | None:
    """Build one model from stored data, or return ``None``.

    A record the current model rejects returns ``None`` rather than raising. A page that
    drops one stale row is more useful than one that returns a 500, and the loop already
    treats a stale record as absent.

    :param model: The model class.
    :param data: The stored payload.
    :returns: The model, or ``None`` when the payload does not match it.
    """
    try:
        return model.model_validate(data)
    except ValidationError:
        return None


def _models[Model: BaseModel](model: type[Model], records: list[Record]) -> list[Model]:
    """Build models from stored records, dropping any the model rejects.

    :param model: The model class.
    :param records: The records to read.
    :returns: The models, in the order the records arrived.
    """
    built = [_validated(model, record.data) for record in records]
    return [item for item in built if item is not None]
