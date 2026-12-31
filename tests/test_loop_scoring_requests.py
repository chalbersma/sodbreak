"""Cover the queue of scores a person asked for.

Four properties carry more weight than the rest, and each one has a class below.

1. **A claimed score leaves the status index.** The index is shared and sparse. A claimed
   request that stayed in it would reach a second worker, and two councils would then judge
   one unchanged tree and bill for both.
2. **Two workers cannot claim one request.** The read and the write are two calls, so the
   write is conditional. The loser reads ``None``.
3. **One target holds one request.** The key carries the target id. A person who presses the
   button twice overwrites their own ask rather than queueing a second council run.
4. **A sweep is one request of its own.** ``ALL`` occupies its own slot, so asking for the
   whole registry neither cancels nor duplicates an ask on one target.

Every test runs against the memory record store, so nothing reaches DynamoDB and no council
runs.
"""

from __future__ import annotations

import datetime as dt

import pytest

from sodbreak.loop.scoring_requests import (
    WAITING,
    ScoreRequestError,
    ScoreRequestQueue,
    score_request_record,
)
from sodbreak.models.score import ScoreRequest, ScoreRequestStatus
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import EVERY_TARGET, score_request_key, score_request_prefix
from sodbreak.storage.memory import MemoryRecordStore

PROJECT = "sodbreak"
TARGET = "zen-explicit"
OTHER = "zen-simple"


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
    """Build an empty record store.

    A score request attaches to nothing, so this needs no seeding. The target registry is a
    file on disk and the queue never reads it, which is what keeps these tests pure.

    :returns: The store.
    """
    return MemoryRecordStore()


@pytest.fixture
def queue(records: MemoryRecordStore) -> ScoreRequestQueue:
    """Build the queue over an empty store.

    :param records: The record store.
    :returns: The queue.
    """
    return ScoreRequestQueue(records=records, project_id=PROJECT)


def _age(
    queue: ScoreRequestQueue,
    records: MemoryRecordStore,
    ask: ScoreRequest,
    seconds: int,
) -> None:
    """Move one request's ask time, so two asks sort apart.

    Two asks in one test land in the same millisecond, and a sort over equal keys says
    nothing. So a test that cares about order moves one of them by hand.

    :param queue: The queue, for the project id.
    :param records: The record store.
    :param ask: The request to move.
    :param seconds: How far back to move it.
    """
    found = records.get(*score_request_key(queue.project_id, ask.target_id))
    assert found is not None
    when = (ask.created_at or dt.datetime.now(tz=dt.UTC)) - dt.timedelta(seconds=seconds)
    moved = ask.model_copy(update={"created_at": when})
    records.put(score_request_record(moved, version=found.version, waiting=True))


class TestTheRecord:
    """Two writers build this record, so one function builds it for both."""

    def test_a_waiting_score_carries_the_index_status(self) -> None:
        ask = ScoreRequest(project_id=PROJECT, target_id=TARGET)
        assert score_request_record(ask, version=1, waiting=True).status == WAITING

    def test_a_claimed_score_carries_none(self) -> None:
        """A claimed request that stayed in the index would reach a second worker."""
        ask = ScoreRequest(project_id=PROJECT, target_id=TARGET)
        assert score_request_record(ask, version=2, waiting=False).status is None

    def test_the_record_names_its_kind(self) -> None:
        ask = ScoreRequest(project_id=PROJECT, target_id=TARGET)
        built = score_request_record(ask, version=1, waiting=True)
        assert built.kind is RecordKind.SCORE_REQUEST

    def test_the_status_value_is_not_a_work_item_status(self) -> None:
        """One index holds both. ``queued`` already means a work item waiting for a cycle."""
        assert WAITING not in set(ScoreRequestStatus)

    def test_the_record_sits_in_the_project_partition(self) -> None:
        """One query then returns the project, its targets, its tickets and its asks."""
        ask = ScoreRequest(project_id=PROJECT, target_id=TARGET)
        built = score_request_record(ask, version=1, waiting=True)
        assert (built.pk, built.sk) == score_request_key(PROJECT, TARGET)

    def test_the_sort_key_carries_the_request_prefix(self) -> None:
        ask = ScoreRequest(project_id=PROJECT, target_id=TARGET)
        assert score_request_record(ask, version=1, waiting=True).sk.startswith(
            score_request_prefix()
        )


class TestAsk:
    def test_the_score_lands_in_the_store(
        self, queue: ScoreRequestQueue, records: MemoryRecordStore
    ) -> None:
        queue.ask(TARGET)
        assert records.get(*score_request_key(PROJECT, TARGET)) is not None

    def test_the_score_starts_queued(self, queue: ScoreRequestQueue) -> None:
        assert queue.ask(TARGET).status is ScoreRequestStatus.QUEUED

    def test_the_score_records_who_asked(self, queue: ScoreRequestQueue) -> None:
        assert queue.ask(TARGET, by="chris").asked_by == "chris"

    def test_the_score_carries_the_project(self, queue: ScoreRequestQueue) -> None:
        assert queue.ask(TARGET).project_id == PROJECT

    def test_no_target_asks_for_the_whole_registry(self, queue: ScoreRequestQueue) -> None:
        """The targets page has one button for the sweep and one per target."""
        assert queue.ask().target_id == EVERY_TARGET

    def test_the_ask_runs_no_council(self, queue: ScoreRequestQueue) -> None:
        """A web request answers in milliseconds and a council runs for minutes.

        The queue takes no assessor and no settings, so it cannot run one. This test says so
        where a reader will look, because the whole design rests on it.
        """
        assert not hasattr(queue, "assessor")

    def test_a_second_ask_overwrites_the_first(
        self, queue: ScoreRequestQueue, records: MemoryRecordStore
    ) -> None:
        """Two council runs against one unchanged tree would bill twice and answer once."""
        queue.ask(TARGET)
        queue.ask(TARGET, by="chris")
        found = records.query(*score_request_key(PROJECT, TARGET)[:1])
        assert [one.sk for one in found] == [score_request_key(PROJECT, TARGET)[1]]

    def test_a_second_ask_keeps_the_record_version_moving(
        self, queue: ScoreRequestQueue, records: MemoryRecordStore
    ) -> None:
        """A version that stood still would let a stale claim win its conditional write."""
        queue.ask(TARGET)
        queue.ask(TARGET)
        found = records.get(*score_request_key(PROJECT, TARGET))
        assert found is not None
        assert found.version == 2

    def test_a_second_ask_carries_the_new_time(self, queue: ScoreRequestQueue) -> None:
        """A kept timestamp would cut to the front of the queue on every re-ask."""
        first = queue.ask(TARGET)
        second = queue.ask(TARGET)
        assert first.created_at is not None
        assert second.created_at is not None
        assert second.created_at >= first.created_at

    def test_a_re_ask_returns_a_claimed_score_to_the_queue(self, queue: ScoreRequestQueue) -> None:
        """A claim that never finished is what a person pressing again is reacting to."""
        queue.ask(TARGET)
        queue.claim()
        queue.ask(TARGET)
        assert [one.target_id for one in queue.waiting()] == [TARGET]

    def test_two_targets_hold_two_asks(self, queue: ScoreRequestQueue) -> None:
        queue.ask(TARGET)
        queue.ask(OTHER)
        assert {one.target_id for one in queue.waiting()} == {TARGET, OTHER}

    def test_the_sweep_sits_beside_a_single_target(self, queue: ScoreRequestQueue) -> None:
        """``ALL`` occupies its own slot, so neither ask cancels the other."""
        queue.ask(TARGET)
        queue.ask()
        assert {one.target_id for one in queue.waiting()} == {TARGET, EVERY_TARGET}


class TestTheWaitingList:
    def test_a_waiting_score_reaches_the_index(self, queue: ScoreRequestQueue) -> None:
        queue.ask(TARGET)
        assert [one.target_id for one in queue.waiting()] == [TARGET]

    def test_an_empty_queue_returns_nothing(self, queue: ScoreRequestQueue) -> None:
        assert queue.waiting() == []

    def test_the_queue_serves_the_oldest_ask_first(
        self, queue: ScoreRequestQueue, records: MemoryRecordStore
    ) -> None:
        """The status index sorts newest first, and a queue is not a stack."""
        first = queue.ask(TARGET)
        second = queue.ask(OTHER)
        _age(queue, records, first, 60)
        assert [one.target_id for one in queue.waiting()] == [first.target_id, second.target_id]

    def test_the_limit_stops_the_list(self, queue: ScoreRequestQueue) -> None:
        queue.ask(TARGET)
        queue.ask(OTHER)
        assert len(queue.waiting(limit=1)) == 1

    def test_a_record_with_no_time_sorts_oldest(
        self, queue: ScoreRequestQueue, records: MemoryRecordStore
    ) -> None:
        """A record written before the field existed carries none, and a mixed sort raises."""
        queue.ask(TARGET)
        bare = ScoreRequest(project_id=PROJECT, target_id=OTHER)
        records.put(score_request_record(bare, version=1, waiting=True))
        assert [one.target_id for one in queue.waiting()] == [OTHER, TARGET]

    def test_a_claimed_score_leaves_the_index(self, queue: ScoreRequestQueue) -> None:
        queue.ask(TARGET)
        queue.claim()
        assert queue.waiting() == []

    def test_a_finished_score_stays_out_of_the_index(self, queue: ScoreRequestQueue) -> None:
        ask = queue.ask(TARGET)
        queue.finish(queue.claim() or ask)
        assert queue.waiting() == []


class TestPending:
    """The targets page reads every ask once and keys it by target."""

    def test_the_listing_holds_a_finished_score(self, queue: ScoreRequestQueue) -> None:
        """The page shows the last answer, so the listing is not the waiting list."""
        ask = queue.ask(TARGET)
        queue.finish(queue.claim() or ask)
        assert [one.target_id for one in queue.pending()] == [TARGET]

    def test_the_listing_leaves_other_records_alone(
        self, queue: ScoreRequestQueue, records: MemoryRecordStore
    ) -> None:
        """``SCORE#`` and ``TICKET#`` share a partition, so the prefix has to select."""
        pk, _ = score_request_key(PROJECT, TARGET)
        records.put(Record(pk=pk, sk="TICKET#zen-explicit", kind=RecordKind.TICKET, data={}))
        queue.ask(TARGET)
        assert [one.target_id for one in queue.pending()] == [TARGET]

    def test_an_empty_project_returns_nothing(self, queue: ScoreRequestQueue) -> None:
        assert queue.pending() == []

    def test_the_listing_reads_newest_first(
        self, queue: ScoreRequestQueue, records: MemoryRecordStore
    ) -> None:
        """A page shows the latest ask at the top, which is the opposite of the queue."""
        first = queue.ask(TARGET)
        second = queue.ask(OTHER)
        _age(queue, records, first, 60)
        assert [one.target_id for one in queue.pending()] == [
            second.target_id,
            first.target_id,
        ]


class TestGet:
    def test_an_unasked_target_returns_nothing(self, queue: ScoreRequestQueue) -> None:
        assert queue.get(TARGET) is None

    def test_the_asked_target_comes_back(self, queue: ScoreRequestQueue) -> None:
        queue.ask(TARGET)
        found = queue.get(TARGET)
        assert found is not None
        assert found.is_waiting()

    def test_no_target_reads_the_sweep(self, queue: ScoreRequestQueue) -> None:
        queue.ask()
        assert queue.get() is not None

    def test_the_sweep_is_not_one_target(self, queue: ScoreRequestQueue) -> None:
        queue.ask()
        assert queue.get(TARGET) is None


class TestClaim:
    def test_nothing_waiting_returns_nothing(self, queue: ScoreRequestQueue) -> None:
        assert queue.claim() is None

    def test_the_claim_moves_the_score_to_running(self, queue: ScoreRequestQueue) -> None:
        queue.ask(TARGET)
        claimed = queue.claim()
        assert claimed is not None
        assert claimed.status is ScoreRequestStatus.RUNNING

    def test_the_claim_takes_the_oldest_ask(
        self, queue: ScoreRequestQueue, records: MemoryRecordStore
    ) -> None:
        first = queue.ask(TARGET)
        queue.ask(OTHER)
        _age(queue, records, first, 60)
        claimed = queue.claim()
        assert claimed is not None
        assert claimed.target_id == TARGET

    def test_a_second_claim_takes_the_next_one(self, queue: ScoreRequestQueue) -> None:
        queue.ask(TARGET)
        queue.ask(OTHER)
        first = queue.claim()
        second = queue.claim()
        assert first is not None
        assert second is not None
        assert first.target_id != second.target_id

    def test_the_claim_keeps_who_asked(self, queue: ScoreRequestQueue) -> None:
        """The worker log line names the person, so the field survives the claim."""
        queue.ask(TARGET, by="chris")
        claimed = queue.claim()
        assert claimed is not None
        assert claimed.asked_by == "chris"

    def test_the_loser_of_a_race_reads_nothing(self) -> None:
        """Two councils on one target would bill twice and answer once."""
        store = RacingStore()
        queue = ScoreRequestQueue(records=store, project_id=PROJECT)
        queue.ask(TARGET)
        store.race = True
        assert queue.claim() is None

    def test_the_race_leaves_the_score_waiting(self) -> None:
        """The loser polls again, so the ask must still be there to find."""
        store = RacingStore()
        queue = ScoreRequestQueue(records=store, project_id=PROJECT)
        queue.ask(TARGET)
        store.race = True
        queue.claim()
        assert [one.target_id for one in queue.waiting()] == [TARGET]


class TestFinish:
    def test_a_finished_score_reads_done(self, queue: ScoreRequestQueue) -> None:
        queue.ask(TARGET)
        claimed = queue.claim()
        assert claimed is not None
        assert queue.finish(claimed, scored=1).status is ScoreRequestStatus.DONE

    def test_the_count_lands_on_the_record(self, queue: ScoreRequestQueue) -> None:
        """A sweep scores many targets, and the page says how many."""
        queue.ask()
        claimed = queue.claim()
        assert claimed is not None
        queue.finish(claimed, scored=7)
        found = queue.get()
        assert found is not None
        assert found.scored == 7

    def test_an_error_fails_the_score(self, queue: ScoreRequestQueue) -> None:
        queue.ask(TARGET)
        claimed = queue.claim()
        assert claimed is not None
        assert queue.finish(claimed, error="no provider").status is ScoreRequestStatus.FAILED

    def test_the_reason_lands_on_the_record(self, queue: ScoreRequestQueue) -> None:
        """A person reading the page needs to know why, not only that it failed."""
        queue.ask(TARGET)
        claimed = queue.claim()
        assert claimed is not None
        queue.finish(claimed, error="no provider")
        found = queue.get(TARGET)
        assert found is not None
        assert found.error == "no provider"

    def test_a_finished_score_reads_finished(self, queue: ScoreRequestQueue) -> None:
        queue.ask(TARGET)
        claimed = queue.claim()
        assert claimed is not None
        assert queue.finish(claimed).is_finished()

    def test_a_vanished_record_raises(self, queue: ScoreRequestQueue) -> None:
        """Nothing deletes one of these today. A caller still has to hear about it."""
        ask = ScoreRequest(project_id=PROJECT, target_id=TARGET)
        with pytest.raises(ScoreRequestError, match="another writer"):
            queue.finish(ask)

    def test_a_lost_race_raises(self) -> None:
        store = RacingStore()
        queue = ScoreRequestQueue(records=store, project_id=PROJECT)
        queue.ask(TARGET)
        claimed = queue.claim()
        assert claimed is not None
        store.race = True
        with pytest.raises(ScoreRequestError, match=TARGET):
            queue.finish(claimed)


class TestAnotherProjectsScores:
    """The index is shared, and a score runs one project's councils against its tree."""

    def test_the_waiting_list_holds_this_project_alone(
        self, queue: ScoreRequestQueue, records: MemoryRecordStore
    ) -> None:
        other = ScoreRequestQueue(records=records, project_id="other")
        queue.ask(TARGET)
        other.ask(TARGET)
        assert [ask.project_id for ask in queue.waiting()] == [PROJECT]
        assert [ask.project_id for ask in other.waiting()] == ["other"]

    def test_a_claim_takes_this_project_alone(
        self, queue: ScoreRequestQueue, records: MemoryRecordStore
    ) -> None:
        other = ScoreRequestQueue(records=records, project_id="other")
        other.ask(TARGET)
        assert queue.claim() is None
        claimed = other.claim(by="box-7")
        assert claimed is not None
        assert claimed.project_id == "other"
        assert claimed.claimed_by == "box-7"

    def test_the_stamp_survives_the_finish(self, queue: ScoreRequestQueue) -> None:
        queue.ask(TARGET)
        claimed = queue.claim(by="box-7")
        assert claimed is not None
        assert queue.finish(claimed, scored=1).claimed_by == "box-7"


class TestClaimOne:
    """An ephemeral worker takes the one score it was started for, through the same lease."""

    def test_the_named_target_is_claimed(self, queue: ScoreRequestQueue) -> None:
        queue.ask(TARGET)
        queue.ask()
        claimed = queue.claim_one(EVERY_TARGET, by="job-1")
        assert claimed is not None
        assert claimed.target_id == EVERY_TARGET
        assert claimed.claimed_by == "job-1"
        assert [ask.target_id for ask in queue.waiting()] == [TARGET]

    def test_an_unknown_target_claims_nothing(self, queue: ScoreRequestQueue) -> None:
        queue.ask(TARGET)
        assert queue.claim_one("nope", by="job-1") is None
        assert len(queue.waiting()) == 1

    def test_a_second_claim_finds_nothing(self, queue: ScoreRequestQueue) -> None:
        queue.ask(TARGET)
        assert queue.claim_one(TARGET, by="job-1") is not None
        assert queue.claim_one(TARGET, by="job-2") is None
