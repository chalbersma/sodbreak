"""Cover the queue of Act turns a person asked for.

Three properties carry more weight than the rest, and each one has a class below.

1. **A claimed turn leaves the status index.** The index is shared and sparse. A claimed
   turn that stayed in it would reach a second worker, and two agents would then write in
   one worktree.
2. **Two workers cannot claim one turn.** The read and the write are two calls, so the
   write is conditional. The loser reads ``None``.
3. **One cycle holds one waiting turn.** A person who presses the button twice would
   otherwise queue two turns on one conversation, and the second one would run against a
   history the first one changed.

Every test runs against the memory record store, so nothing reaches DynamoDB.
"""

from __future__ import annotations

import datetime as dt

import pytest

from sodbreak.loop.continuations import (
    MAX_MESSAGE,
    WAITING,
    ContinuationError,
    ContinuationQueue,
    continuation_record,
)
from sodbreak.models.cycle import Continuation, ContinuationStatus, CycleStatus
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import continuation_key, continuation_prefix, cycle_key
from sodbreak.storage.memory import MemoryRecordStore

CYCLE = "cy-1"
MESSAGE = "fix the lint error"


def seed_cycle(records: MemoryRecordStore, cycle_id: str = CYCLE) -> None:
    """Write one cycle record, so a turn has something to attach to.

    :meth:`~sodbreak.loop.continuations.ContinuationQueue.ask` refuses a cycle the store
    does not hold, so every happy path test needs this.

    :param records: The record store.
    :param cycle_id: The cycle id.
    """
    pk, sk = cycle_key(cycle_id)
    records.put(
        Record(
            pk=pk,
            sk=sk,
            kind=RecordKind.CYCLE,
            data={
                "id": cycle_id,
                "project_id": "sodbreak",
                "maturity": 1,
                "status": CycleStatus.DONE,
            },
        )
    )


class RacingStore(MemoryRecordStore):
    """A store that lets a second writer win one conditional write.

    The race the queue guards against lives between the read and the write, so no ordinary
    call sequence reproduces it. This store bumps the version once, right after a read, which
    is exactly what a second worker does in that window.

    :ivar race: Bump the version on the next read, then clear itself.
    """

    def __init__(self) -> None:
        """Build an empty store with the race turned off."""
        super().__init__()
        self.race = False

    def get(self, pk: str, sk: str) -> Record | None:
        """Read one record, and let a second writer win when asked.

        :param pk: The partition key.
        :param sk: The sort key.
        :returns: A copy of the record, or None when it is absent.
        """
        found = super().get(pk, sk)
        if found is not None and self.race:
            self.race = False
            super().put(found.model_copy(update={"version": found.version + 1}))
        return found


@pytest.fixture
def records() -> MemoryRecordStore:
    """Build an empty record store holding one cycle.

    :returns: The store.
    """
    store = MemoryRecordStore()
    seed_cycle(store)
    return store


@pytest.fixture
def queue(records: MemoryRecordStore) -> ContinuationQueue:
    """Build the queue over the seeded store.

    :param records: The record store.
    :returns: The queue.
    """
    return ContinuationQueue(records=records)


class TestTheRecord:
    """Two writers build this record, so one function builds it for both."""

    def test_a_waiting_turn_carries_the_index_status(self) -> None:
        ask = Continuation(id="c-1", cycle_id=CYCLE, message=MESSAGE)
        assert continuation_record(ask, version=1, waiting=True).status == WAITING

    def test_a_claimed_turn_carries_none(self) -> None:
        """A claimed turn that stayed in the index would reach a second worker."""
        ask = Continuation(id="c-1", cycle_id=CYCLE, message=MESSAGE)
        assert continuation_record(ask, version=2, waiting=False).status is None

    def test_the_record_names_its_kind(self) -> None:
        ask = Continuation(id="c-1", cycle_id=CYCLE, message=MESSAGE)
        assert continuation_record(ask, version=1, waiting=True).kind is RecordKind.CONTINUATION

    def test_the_record_sits_in_the_cycle_partition(self) -> None:
        """One query then returns a cycle and every turn a person asked it for."""
        ask = Continuation(id="c-1", cycle_id=CYCLE, message=MESSAGE)
        built = continuation_record(ask, version=1, waiting=True)
        assert (built.pk, built.sk) == continuation_key(CYCLE, "c-1")


class TestAsk:
    def test_the_turn_lands_in_the_store(
        self, queue: ContinuationQueue, records: MemoryRecordStore
    ) -> None:
        ask = queue.ask(CYCLE, MESSAGE)
        pk, sk = continuation_key(CYCLE, ask.id)
        assert records.get(pk, sk) is not None

    def test_the_turn_starts_queued(self, queue: ContinuationQueue) -> None:
        assert queue.ask(CYCLE, MESSAGE).status is ContinuationStatus.QUEUED

    def test_the_message_loses_its_padding(self, queue: ContinuationQueue) -> None:
        assert queue.ask(CYCLE, f"  {MESSAGE}\n").message == MESSAGE

    def test_the_turn_records_who_asked(self, queue: ContinuationQueue) -> None:
        assert queue.ask(CYCLE, MESSAGE, by="chris").asked_by == "chris"

    def test_a_blank_message_is_refused(self, queue: ContinuationQueue) -> None:
        with pytest.raises(ContinuationError, match="needs a message"):
            queue.ask(CYCLE, "   ")

    def test_a_long_message_is_refused(self, queue: ContinuationQueue) -> None:
        """The instruction replaces the built prompt, so it costs tokens on every request."""
        with pytest.raises(ContinuationError, match=str(MAX_MESSAGE)):
            queue.ask(CYCLE, "x" * (MAX_MESSAGE + 1))

    def test_a_message_at_the_bound_is_accepted(self, queue: ContinuationQueue) -> None:
        assert len(queue.ask(CYCLE, "x" * MAX_MESSAGE).message) == MAX_MESSAGE

    def test_an_unknown_cycle_is_refused(self, queue: ContinuationQueue) -> None:
        with pytest.raises(ContinuationError, match="no cycle exists"):
            queue.ask("cy-404", MESSAGE)

    def test_a_second_waiting_turn_is_refused(self, queue: ContinuationQueue) -> None:
        """The second one would run against a history the first one changed."""
        queue.ask(CYCLE, MESSAGE)
        with pytest.raises(ContinuationError, match="already waits"):
            queue.ask(CYCLE, "and the test too")

    def test_a_second_turn_is_allowed_once_the_first_one_ran(
        self, queue: ContinuationQueue
    ) -> None:
        queue.ask(CYCLE, MESSAGE)
        queue.finish(queue.claim())
        assert queue.ask(CYCLE, "and the test too").is_waiting()


class TestTheWaitingList:
    def test_a_waiting_turn_reaches_the_index(self, queue: ContinuationQueue) -> None:
        ask = queue.ask(CYCLE, MESSAGE)
        assert [one.id for one in queue.waiting()] == [ask.id]

    def test_the_queue_serves_the_oldest_ask_first(
        self, queue: ContinuationQueue, records: MemoryRecordStore
    ) -> None:
        """The status index sorts newest first, and a queue is not a stack."""
        seed_cycle(records, "cy-2")
        first = queue.ask(CYCLE, MESSAGE)
        second = queue.ask("cy-2", "and the test too")
        second_record = records.get(*continuation_key("cy-2", second.id))
        assert second_record is not None
        later = second.model_copy(update={"created_at": _later(first)})
        records.put(continuation_record(later, version=second_record.version, waiting=True))
        assert [one.id for one in queue.waiting()] == [first.id, second.id]

    def test_the_limit_bounds_the_list(
        self, queue: ContinuationQueue, records: MemoryRecordStore
    ) -> None:
        seed_cycle(records, "cy-2")
        queue.ask(CYCLE, MESSAGE)
        queue.ask("cy-2", "and the test too")
        assert len(queue.waiting(limit=1)) == 1

    def test_a_queued_work_item_never_reaches_the_list(
        self, queue: ContinuationQueue, records: MemoryRecordStore
    ) -> None:
        """``queued`` already means a work item, so the turn status is its own word."""
        records.put(
            Record(pk="WORK#SOD-1", sk="META", kind=RecordKind.WORK, data={}, status="queued")
        )
        queue.ask(CYCLE, MESSAGE)
        assert len(queue.waiting()) == 1


class TestClaim:
    def test_a_claim_marks_the_turn_running(self, queue: ContinuationQueue) -> None:
        queue.ask(CYCLE, MESSAGE)
        claimed = queue.claim()
        assert claimed is not None
        assert claimed.status is ContinuationStatus.RUNNING

    def test_a_claimed_turn_leaves_the_index(self, queue: ContinuationQueue) -> None:
        """A claimed turn still in the index would reach a second worker."""
        queue.ask(CYCLE, MESSAGE)
        queue.claim()
        assert queue.waiting() == []

    def test_an_empty_queue_claims_nothing(self, queue: ContinuationQueue) -> None:
        assert queue.claim() is None

    def test_a_second_claim_loses_the_race(self) -> None:
        """Two workers read one turn, and the conditional write settles it."""
        store = RacingStore()
        seed_cycle(store)
        racing = ContinuationQueue(records=store)
        racing.ask(CYCLE, MESSAGE)
        store.race = True
        assert racing.claim() is None

    def test_the_loser_leaves_the_turn_queued(self) -> None:
        """The winner has not finished yet, so the record still carries the index status."""
        store = RacingStore()
        seed_cycle(store)
        racing = ContinuationQueue(records=store)
        racing.ask(CYCLE, MESSAGE)
        store.race = True
        racing.claim()
        assert len(racing.waiting()) == 1

    def test_a_refused_turn_stays_queued(self, queue: ContinuationQueue) -> None:
        """A turn and a cycle work in one worktree, so a busy cycle waits for the next poll."""
        queue.ask(CYCLE, MESSAGE)
        assert queue.claim(accept=lambda _: False) is None
        assert len(queue.waiting()) == 1

    def test_the_claim_reads_past_a_refused_turn(
        self, queue: ContinuationQueue, records: MemoryRecordStore
    ) -> None:
        seed_cycle(records, "cy-2")
        queue.ask(CYCLE, MESSAGE)
        wanted = queue.ask("cy-2", "and the test too")
        claimed = queue.claim(accept=lambda one: one.cycle_id == "cy-2")
        assert claimed is not None
        assert claimed.id == wanted.id


class TestFinish:
    def test_a_success_reads_done(self, queue: ContinuationQueue) -> None:
        queue.ask(CYCLE, MESSAGE)
        assert queue.finish(queue.claim(), turn=1).status is ContinuationStatus.DONE

    def test_a_success_records_the_turn_number(self, queue: ContinuationQueue) -> None:
        """The page links the transcript the turn wrote, and the number names it."""
        queue.ask(CYCLE, MESSAGE)
        assert queue.finish(queue.claim(), turn=2).turn == 2

    def test_a_failure_reads_failed(self, queue: ContinuationQueue) -> None:
        queue.ask(CYCLE, MESSAGE)
        assert queue.finish(queue.claim(), error="git said no").status is ContinuationStatus.FAILED

    def test_a_failure_records_the_reason(self, queue: ContinuationQueue) -> None:
        queue.ask(CYCLE, MESSAGE)
        assert queue.finish(queue.claim(), error="git said no").error == "git said no"

    def test_a_finished_turn_stays_out_of_the_index(self, queue: ContinuationQueue) -> None:
        queue.ask(CYCLE, MESSAGE)
        queue.finish(queue.claim(), turn=1)
        assert queue.waiting() == []

    def test_a_lost_race_is_refused(self) -> None:
        """A turn another writer moved first raises rather than writing over it."""
        store = RacingStore()
        seed_cycle(store)
        racing = ContinuationQueue(records=store)
        racing.ask(CYCLE, MESSAGE)
        claimed = racing.claim()
        assert claimed is not None
        store.race = True
        with pytest.raises(ContinuationError, match="another writer"):
            racing.finish(claimed, turn=1)

    def test_a_deleted_turn_is_refused(
        self, queue: ContinuationQueue, records: MemoryRecordStore
    ) -> None:
        queue.ask(CYCLE, MESSAGE)
        claimed = queue.claim()
        assert claimed is not None
        records.delete(*continuation_key(CYCLE, claimed.id))
        with pytest.raises(ContinuationError, match="another writer"):
            queue.finish(claimed, turn=1)


class TestForCycle:
    def test_the_list_holds_every_turn(self, queue: ContinuationQueue) -> None:
        first = queue.ask(CYCLE, MESSAGE)
        queue.finish(queue.claim(), turn=1)
        second = queue.ask(CYCLE, "and the test too")
        assert {one.id for one in queue.for_cycle(CYCLE)} == {first.id, second.id}

    def test_the_list_holds_no_other_cycle(
        self, queue: ContinuationQueue, records: MemoryRecordStore
    ) -> None:
        seed_cycle(records, "cy-2")
        queue.ask(CYCLE, MESSAGE)
        assert queue.for_cycle("cy-2") == []

    def test_the_prefix_reads_no_conversation(
        self, queue: ContinuationQueue, records: MemoryRecordStore
    ) -> None:
        """``CONTINUATION`` and ``CONVERSATION`` share three letters and no more."""
        pk, _ = cycle_key(CYCLE)
        records.put(Record(pk=pk, sk="CONVERSATION#conv-1", kind=RecordKind.CONVERSATION, data={}))
        queue.ask(CYCLE, MESSAGE)
        assert len(records.query(pk, sk_prefix=continuation_prefix())) == 1

    def test_the_limit_bounds_the_list(self, queue: ContinuationQueue) -> None:
        queue.ask(CYCLE, MESSAGE)
        queue.finish(queue.claim(), turn=1)
        queue.ask(CYCLE, "and the test too")
        assert len(queue.for_cycle(CYCLE, limit=1)) == 1

    def test_the_waiting_turn_is_the_queued_one(self, queue: ContinuationQueue) -> None:
        queue.ask(CYCLE, MESSAGE)
        queue.finish(queue.claim(), turn=1)
        wanted = queue.ask(CYCLE, "and the test too")
        found = queue.waiting_for(CYCLE)
        assert found is not None
        assert found.id == wanted.id

    def test_a_cycle_with_no_waiting_turn_reads_none(self, queue: ContinuationQueue) -> None:
        queue.ask(CYCLE, MESSAGE)
        queue.finish(queue.claim(), turn=1)
        assert queue.waiting_for(CYCLE) is None


def _later(ask: Continuation) -> dt.datetime:
    """Return a timestamp one minute after one turn was asked for.

    The two asks in a sort test land in the same millisecond otherwise, and the order then
    depends on the dictionary rather than on the clock.

    :param ask: The earlier turn.
    :returns: The later timestamp.
    """
    base = ask.created_at or dt.datetime.now(tz=dt.UTC)
    return base + dt.timedelta(minutes=1)


class TestAProjectBoundQueue:
    """One worker serves every project, so the shared index has to be filtered."""

    @pytest.fixture
    def two_projects(self, records: MemoryRecordStore) -> ContinuationQueue:
        """Seed a second cycle in another project and queue a turn on each.

        :param records: The store, holding the ``sodbreak`` cycle already.
        :returns: A queue bound to no project, for asking.
        """
        pk, sk = cycle_key("cy-other")
        records.put(
            Record(
                pk=pk,
                sk=sk,
                kind=RecordKind.CYCLE,
                data={"id": "cy-other", "project_id": "other", "maturity": 1, "status": "done"},
            )
        )
        queue = ContinuationQueue(records=records)
        queue.ask(CYCLE, MESSAGE)
        queue.ask("cy-other", MESSAGE)
        return queue

    def test_an_unbound_queue_reads_every_project(self, two_projects: ContinuationQueue) -> None:
        assert {ask.project_id for ask in two_projects.waiting()} == {"sodbreak", "other"}

    def test_a_bound_queue_reads_its_own_project(
        self, two_projects: ContinuationQueue, records: MemoryRecordStore
    ) -> None:
        bound = ContinuationQueue(records=records, project_id="other")
        assert [ask.cycle_id for ask in bound.waiting()] == ["cy-other"]

    def test_a_bound_claim_takes_its_own_project(
        self, two_projects: ContinuationQueue, records: MemoryRecordStore
    ) -> None:
        bound = ContinuationQueue(records=records, project_id="other")
        claimed = bound.claim()
        assert claimed is not None
        assert claimed.cycle_id == "cy-other"
        assert [ask.cycle_id for ask in two_projects.waiting()] == [CYCLE]

    def test_an_older_turn_with_no_project_reaches_every_queue(
        self, records: MemoryRecordStore
    ) -> None:
        """Dropping it would strand it in the index forever."""
        ask = Continuation(id="old", cycle_id=CYCLE, message=MESSAGE)
        records.put(continuation_record(ask, version=1, waiting=True))
        bound = ContinuationQueue(records=records, project_id="other")
        assert [one.id for one in bound.waiting()] == ["old"]


class TestTheClaimStamp:
    """A page can say which worker runs a turn, because the claim writes the owner."""

    def test_a_claim_records_the_worker(self, queue: ContinuationQueue) -> None:
        queue.ask(CYCLE, MESSAGE)
        claimed = queue.claim(by="box-7")
        assert claimed is not None
        assert claimed.claimed_by == "box-7"
        assert queue.for_cycle(CYCLE)[0].claimed_by == "box-7"

    def test_the_stamp_survives_the_finish(self, queue: ContinuationQueue) -> None:
        queue.ask(CYCLE, MESSAGE)
        claimed = queue.claim(by="box-7")
        assert claimed is not None
        assert queue.finish(claimed, turn=1).claimed_by == "box-7"

    def test_a_claim_with_no_owner_leaves_the_field_empty(self, queue: ContinuationQueue) -> None:
        queue.ask(CYCLE, MESSAGE)
        claimed = queue.claim()
        assert claimed is not None
        assert claimed.claimed_by == ""


class TestTheAskKind:
    """Every kind travels as one record, and the worker dispatches on it."""

    def test_the_default_is_a_turn(self, queue: ContinuationQueue) -> None:
        from sodbreak.models.cycle import AskKind

        assert queue.ask(CYCLE, MESSAGE).kind is AskKind.TURN

    def test_the_kind_is_recorded(self, queue: ContinuationQueue) -> None:
        from sodbreak.models.cycle import AskKind

        asked = queue.ask(CYCLE, MESSAGE, kind=AskKind.REPORT)
        assert queue.for_cycle(CYCLE)[0].kind is AskKind.REPORT
        assert asked.kind is AskKind.REPORT

    def test_a_record_from_before_kinds_existed_reads_as_a_turn(self) -> None:
        from sodbreak.models.cycle import AskKind

        old = Continuation.model_validate({"id": "old", "cycle_id": CYCLE, "message": MESSAGE})
        assert old.kind is AskKind.TURN
        assert old.result_key == ""
        assert old.filed_issue_keys == []

    def test_the_errand_kinds_know_themselves(self) -> None:
        from sodbreak.models.cycle import AskKind

        assert [kind for kind in AskKind if kind.runs_an_errand] == [
            AskKind.REPORT,
            AskKind.TICKETS,
            AskKind.OPS,
        ]

    def test_one_waiting_ask_of_any_kind_blocks_a_second(self, queue: ContinuationQueue) -> None:
        from sodbreak.models.cycle import AskKind

        queue.ask(CYCLE, MESSAGE, kind=AskKind.OPS)
        with pytest.raises(ContinuationError, match="an ask already waits"):
            queue.ask(CYCLE, "and a turn")


class TestWhatAnErrandAskDelivered:
    def test_finish_records_the_report_the_issues_and_the_sentence(
        self, queue: ContinuationQueue
    ) -> None:
        from sodbreak.models.cycle import AskKind

        queue.ask(CYCLE, MESSAGE, kind=AskKind.TICKETS)
        claimed = queue.claim(by="box-7")
        assert claimed is not None
        done = queue.finish(
            claimed,
            result_key="reports/SOD-1/run-1.md",
            filed=["SOD-9", "SOD-10"],
            result_text="two issues cover the topic",
        )
        assert done.status is ContinuationStatus.DONE
        assert done.turn == 0
        assert done.result_key == "reports/SOD-1/run-1.md"
        assert done.filed_issue_keys == ["SOD-9", "SOD-10"]
        assert done.result_text == "two issues cover the topic"

    def test_a_plain_finish_keeps_what_the_record_holds(self, queue: ContinuationQueue) -> None:
        queue.ask(CYCLE, MESSAGE)
        claimed = queue.claim()
        assert claimed is not None
        done = queue.finish(claimed, turn=2)
        assert done.result_key == ""
        assert done.filed_issue_keys == []


class TestClaimOne:
    """An ephemeral worker takes the one ask it was started for, through the same lease."""

    def test_the_named_ask_is_claimed(self, queue: ContinuationQueue) -> None:
        first = queue.ask(CYCLE, MESSAGE)
        seed_cycle(queue.records, "cy-other")
        second = queue.ask("cy-other", MESSAGE)
        claimed = queue.claim_one(second.id, by="job-1")
        assert claimed is not None
        assert claimed.id == second.id
        assert claimed.claimed_by == "job-1"
        assert [ask.id for ask in queue.waiting()] == [first.id]

    def test_an_unknown_id_claims_nothing(self, queue: ContinuationQueue) -> None:
        queue.ask(CYCLE, MESSAGE)
        assert queue.claim_one("c-nope", by="job-1") is None
        assert len(queue.waiting()) == 1

    def test_a_refused_ask_stays_queued(self, queue: ContinuationQueue) -> None:
        ask = queue.ask(CYCLE, MESSAGE)
        assert queue.claim_one(ask.id, by="job-1", accept=lambda _ask: False) is None
        assert [one.id for one in queue.waiting()] == [ask.id]

    def test_a_second_claim_of_the_same_ask_finds_nothing(self, queue: ContinuationQueue) -> None:
        ask = queue.ask(CYCLE, MESSAGE)
        assert queue.claim_one(ask.id, by="job-1") is not None
        assert queue.claim_one(ask.id, by="job-2") is None
