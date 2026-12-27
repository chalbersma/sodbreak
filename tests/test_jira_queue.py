"""Tests for the work queue lease and the question channel.

The lease is a concurrency primitive, so the tests treat it as one. Two queue objects with
different owners share one record store and race for one issue. Exactly one wins. That is
the property the whole worker design rests on, and a fake that always succeeds would hide a
break in it.

``time-machine`` moves the clock rather than injecting one. The lease logic then reads the
same :func:`datetime.datetime.now` call it reads in production, so no test-only code path
exists for the expiry.

:class:`~test_jira_client.FakeApi` arrives from the client tests rather than from a second
copy here. ``tests`` holds no ``__init__.py``, so pytest puts the directory on the path and
the module imports as a top level name.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING

import pytest
import time_machine

from sodbreak.config import load_settings
from sodbreak.jira.client import JiraClient
from sodbreak.jira.feedback import DENIAL, FeedbackChannel, answer_pattern, marker_for
from sodbreak.jira.queue import WorkQueue, work_record, worker_id
from sodbreak.models.work import QuestionKind, QuestionStatus, WorkItemStatus
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import question_key, work_key
from sodbreak.storage.memory import MemoryRecordStore
from test_jira_client import FakeApi, an_issue

if TYPE_CHECKING:
    from pathlib import Path

START = dt.datetime(2026, 12, 8, 9, 0, tzinfo=dt.UTC)


class LosingStore(MemoryRecordStore):
    """A record store that can refuse every compare-and-set write.

    A real race needs two writers in one instant, which a single threaded test cannot
    stage reliably. This store models the losing side of that race, so the path a loser
    takes gets tested rather than assumed. Set :attr:`lose` after the setup writes land.
    """

    def __init__(self) -> None:
        """Build the store with the conditional write still working."""
        super().__init__()
        self.lose = False

    def put_if_unchanged(self, record: Record, expected_version: int | None) -> bool:
        """Write one record, or refuse while :attr:`lose` holds.

        :param record: The record to write.
        :param expected_version: The version the stored record must carry.
        :returns: True on success. False while :attr:`lose` holds.
        """
        if self.lose:
            return False
        return super().put_if_unchanged(record, expected_version)


@pytest.fixture
def records() -> MemoryRecordStore:
    """Build an empty record store.

    :returns: The store.
    """
    return MemoryRecordStore()


@pytest.fixture
def api() -> FakeApi:
    """Build a Jira API fake holding one ready issue.

    :returns: The fake.
    """
    return FakeApi([{"issues": [an_issue("SOD-1")], "total": 1}])


@pytest.fixture
def client(api: FakeApi) -> JiraClient:
    """Build a Jira client over the fake API.

    The query carries a value, because :meth:`JiraClient.search` refuses an empty one. The
    tracked configuration file leaves the query blank, so a real client needs either
    ``config/sodbreak.local.toml`` or ``SODBREAK_JIRA_JQL``.

    :param api: The fake API.
    :returns: The client.
    """
    return JiraClient(url="https://jira.example.invalid", api=api, _jql="project = SOD")


@pytest.fixture
def queue(client: JiraClient, records: MemoryRecordStore) -> WorkQueue:
    """Build a queue owned by one worker.

    :param client: The Jira client.
    :param records: The record store.
    :returns: The queue.
    """
    return WorkQueue(client=client, records=records, lease_seconds=600, owner="worker-a")


class TestTheWorkerId:
    """One worker needs a name that two pods never share."""

    def test_it_holds_the_host_and_the_process(self) -> None:
        found = worker_id()
        assert "-" in found
        assert found.rsplit("-", 1)[1].isdigit()

    def test_an_empty_owner_gets_filled_in(
        self, client: JiraClient, records: MemoryRecordStore
    ) -> None:
        assert WorkQueue(client=client, records=records).owner != ""


class TestTheWorkRecord:
    """Two writers build this record, so the shape gets its own tests.

    The worker writes it through :class:`WorkQueue`. The web process writes it through
    :class:`~sodbreak.web.writer.StoreWriter` when a person requeues a failed item. Two
    copies of the shape would drift, and the status field is the one that would hurt.
    """

    def test_it_keys_on_the_issue(self, queue: WorkQueue) -> None:
        item = queue.refresh()[0]
        pk, sk = work_key(item.key)
        record = work_record(item, version=0)
        assert (record.pk, record.sk) == (pk, sk)

    def test_it_carries_the_work_kind(self, queue: WorkQueue) -> None:
        assert work_record(queue.refresh()[0], version=0).kind is RecordKind.WORK

    def test_the_status_goes_on_the_record(self, queue: WorkQueue) -> None:
        """An item written without it leaves the index and vanishes from every queue page."""
        item = queue.refresh()[0]
        assert work_record(item, version=0).status == item.status.value

    def test_it_writes_the_version_it_is_given(self, queue: WorkQueue) -> None:
        """The conditional write reads it, so a wrong value loses every race."""
        assert work_record(queue.refresh()[0], version=7).version == 7

    def test_the_payload_round_trips(self, queue: WorkQueue) -> None:
        item = queue.refresh()[0]
        assert work_record(item, version=0).data["key"] == item.key


class TestRefreshingTheQueue:
    """A refresh writes what Jira says, and nothing else."""

    def test_a_new_issue_lands_in_the_store(
        self, queue: WorkQueue, records: MemoryRecordStore
    ) -> None:
        found = queue.refresh()
        assert [item.key for item in found] == ["SOD-1"]
        pk, sk = work_key("SOD-1")
        assert records.get(pk, sk) is not None

    def test_a_new_issue_starts_queued(self, queue: WorkQueue) -> None:
        assert queue.refresh()[0].status is WorkItemStatus.QUEUED

    def test_the_status_reaches_the_index(
        self, queue: WorkQueue, records: MemoryRecordStore
    ) -> None:
        """The dashboard reads the status index rather than scanning the table."""
        queue.refresh()
        assert len(records.query_status("queued")) == 1

    def test_a_refresh_keeps_a_live_lease(self, queue: WorkQueue, api: FakeApi) -> None:
        """This is the trap. A refresh that overwrote the lease would drop it every poll."""
        queue.refresh()
        leased = queue.claim("SOD-1")
        assert leased is not None
        api.pages.append({"issues": [an_issue("SOD-1")], "total": 1})
        again = queue.refresh()[0]
        assert again.status is WorkItemStatus.LEASED
        assert again.lease is not None
        assert again.lease.owner == "worker-a"
        assert again.branch == "sodbreak/sod-1"

    def test_a_refresh_updates_the_jira_side(self, queue: WorkQueue, api: FakeApi) -> None:
        queue.refresh()
        api.pages.append(
            {
                "issues": [an_issue("SOD-1", summary="A new summary", labels=["urgent"])],
                "total": 1,
            }
        )
        again = queue.refresh()[0]
        assert again.summary == "A new summary"
        assert again.labels == ["urgent"]

    def test_an_empty_query_writes_nothing(
        self, client: JiraClient, records: MemoryRecordStore, api: FakeApi
    ) -> None:
        api.pages = [{"issues": [], "total": 0}]
        queue = WorkQueue(client=client, records=records, owner="worker-a")
        assert queue.refresh() == []

    def test_the_configured_query_reaches_jira(
        self, records: MemoryRecordStore, api: FakeApi
    ) -> None:
        """A refresh with no argument has to use the configured query."""
        client = JiraClient(url="https://jira.example.invalid", api=api, _jql="project = SOD")
        queue = WorkQueue(client=client, records=records, owner="worker-a")
        queue.refresh()
        assert client.default_jql == "project = SOD"
        assert api.calls[0][1]["jql"] == "project = SOD"

    def test_an_explicit_query_wins(self, queue: WorkQueue, api: FakeApi) -> None:
        queue.refresh("key = SOD-9")
        assert api.calls[0][1]["jql"] == "key = SOD-9"


class TestClaimingAnIssue:
    """One lease, one winner."""

    def test_a_claim_sets_the_lease_and_the_branch(self, queue: WorkQueue) -> None:
        queue.refresh()
        leased = queue.claim("SOD-1")
        assert leased is not None
        assert leased.status is WorkItemStatus.LEASED
        assert leased.lease is not None
        assert leased.lease.owner == "worker-a"
        assert leased.branch == "sodbreak/sod-1"

    def test_an_unknown_issue_cannot_be_claimed(self, queue: WorkQueue) -> None:
        assert queue.claim("SOD-404") is None

    def test_a_held_issue_refuses_a_second_claim(
        self, queue: WorkQueue, client: JiraClient, records: MemoryRecordStore
    ) -> None:
        queue.refresh()
        assert queue.claim("SOD-1") is not None
        other = WorkQueue(client=client, records=records, owner="worker-b")
        assert other.claim("SOD-1") is None

    def test_a_finished_issue_refuses_a_claim(self, queue: WorkQueue) -> None:
        queue.refresh()
        queue.set_status("SOD-1", WorkItemStatus.DONE, release=True)
        assert queue.claim("SOD-1") is None

    def test_the_branch_prefix_comes_from_configuration(
        self, client: JiraClient, records: MemoryRecordStore
    ) -> None:
        queue = WorkQueue(client=client, records=records, owner="worker-a", branch_prefix="bots/")
        queue.refresh()
        leased = queue.claim("SOD-1")
        assert leased is not None
        assert leased.branch == "bots/sod-1"

    def test_a_lost_race_returns_none(
        self, queue: WorkQueue, client: JiraClient, records: MemoryRecordStore
    ) -> None:
        """Two workers read one unclaimed issue. The compare-and-set breaks the tie."""
        queue.refresh()
        other = WorkQueue(client=client, records=records, owner="worker-b")
        held = queue.stored("SOD-1")
        assert held is not None
        assert other.claim("SOD-1") is not None
        # The first worker now holds a stale version, so its write must lose.
        item, version = held
        assert queue.save(item, expected_version=version) is False

    def test_next_item_claims_the_first_free_issue(self, queue: WorkQueue) -> None:
        claimed = queue.next_item()
        assert claimed is not None
        assert claimed.key == "SOD-1"

    def test_next_item_skips_a_held_issue(
        self, queue: WorkQueue, client: JiraClient, records: MemoryRecordStore, api: FakeApi
    ) -> None:
        api.pages = [{"issues": [an_issue("SOD-1"), an_issue("SOD-2")], "total": 2}]
        other = WorkQueue(client=client, records=records, owner="worker-b")
        queue.refresh()
        assert other.claim("SOD-1") is not None
        api.pages = [{"issues": [an_issue("SOD-1"), an_issue("SOD-2")], "total": 2}]
        claimed = queue.next_item()
        assert claimed is not None
        assert claimed.key == "SOD-2"

    def test_nothing_claimable_returns_none(
        self, queue: WorkQueue, client: JiraClient, records: MemoryRecordStore, api: FakeApi
    ) -> None:
        other = WorkQueue(client=client, records=records, owner="worker-b")
        queue.refresh()
        assert other.claim("SOD-1") is not None
        api.pages = [{"issues": [an_issue("SOD-1")], "total": 1}]
        assert queue.next_item() is None


class TestTheLeaseClock:
    """A crashed worker must release its issue, and a long run must keep its claim."""

    def test_a_lapsed_lease_frees_the_issue(
        self, queue: WorkQueue, client: JiraClient, records: MemoryRecordStore
    ) -> None:
        with time_machine.travel(START, tick=False) as traveller:
            queue.refresh()
            assert queue.claim("SOD-1") is not None
            traveller.move_to(START + dt.timedelta(seconds=601))
            other = WorkQueue(client=client, records=records, owner="worker-b")
            taken = other.claim("SOD-1")
        assert taken is not None
        assert taken.lease is not None
        assert taken.lease.owner == "worker-b"

    def test_a_live_lease_still_holds(
        self, queue: WorkQueue, client: JiraClient, records: MemoryRecordStore
    ) -> None:
        with time_machine.travel(START, tick=False) as traveller:
            queue.refresh()
            queue.claim("SOD-1")
            traveller.move_to(START + dt.timedelta(seconds=599))
            other = WorkQueue(client=client, records=records, owner="worker-b")
            assert other.claim("SOD-1") is None

    def test_a_renewal_pushes_the_expiry_out(self, queue: WorkQueue) -> None:
        """A long Act run outlives one lease period, so it renews rather than reacquires."""
        with time_machine.travel(START, tick=False) as traveller:
            queue.refresh()
            leased = queue.claim("SOD-1")
            assert leased is not None and leased.lease is not None
            first = leased.lease.expires_at
            traveller.move_to(START + dt.timedelta(seconds=300))
            renewed = queue.renew("SOD-1")
        assert renewed is not None
        assert renewed.lease is not None
        assert renewed.lease.expires_at > first
        assert renewed.lease.acquired_at == leased.lease.acquired_at

    def test_another_worker_cannot_renew_my_lease(
        self, queue: WorkQueue, client: JiraClient, records: MemoryRecordStore
    ) -> None:
        queue.refresh()
        queue.claim("SOD-1")
        other = WorkQueue(client=client, records=records, owner="worker-b")
        assert other.renew("SOD-1") is None

    def test_an_unleased_issue_cannot_be_renewed(self, queue: WorkQueue) -> None:
        queue.refresh()
        assert queue.renew("SOD-1") is None

    def test_an_unknown_issue_cannot_be_renewed(self, queue: WorkQueue) -> None:
        assert queue.renew("SOD-404") is None

    def test_a_lapsed_lease_shows_up_for_recovery(self, queue: WorkQueue) -> None:
        """A supervisor reads this list to recover what a crashed worker left behind."""
        with time_machine.travel(START, tick=False) as traveller:
            queue.refresh()
            queue.claim("SOD-1")
            assert queue.expired() == []
            traveller.move_to(START + dt.timedelta(seconds=601))
            lapsed = queue.expired()
        assert [item.key for item in lapsed] == ["SOD-1"]


class TestLosingTheRace:
    """Every write goes through a compare-and-set, so every write can lose."""

    @pytest.fixture
    def store(self) -> LosingStore:
        """Build a store that can refuse a conditional write.

        :returns: The store.
        """
        return LosingStore()

    @pytest.fixture
    def queue(self, client: JiraClient, store: LosingStore) -> WorkQueue:
        """Build a queue over the losing store, already holding one issue.

        :param client: The Jira client.
        :param store: The losing store.
        :returns: The queue.
        """
        built = WorkQueue(client=client, records=store, lease_seconds=600, owner="worker-a")
        built.refresh()
        return built

    def test_a_claim_that_loses_returns_none(self, queue: WorkQueue, store: LosingStore) -> None:
        store.lose = True
        assert queue.claim("SOD-1") is None

    def test_a_renewal_that_loses_returns_none(self, queue: WorkQueue, store: LosingStore) -> None:
        queue.claim("SOD-1")
        store.lose = True
        assert queue.renew("SOD-1") is None

    def test_a_status_change_that_loses_returns_none(
        self, queue: WorkQueue, store: LosingStore
    ) -> None:
        store.lose = True
        assert queue.set_status("SOD-1", WorkItemStatus.RUNNING) is None

    def test_next_item_gives_up_when_every_claim_loses(
        self, queue: WorkQueue, store: LosingStore, api: FakeApi
    ) -> None:
        store.lose = True
        api.pages.append({"issues": [an_issue("SOD-1")], "total": 1})
        assert queue.next_item() is None


class TestMovingAnIssueAlong:
    """The status changes a worker makes as it runs."""

    def test_a_status_change_lands(self, queue: WorkQueue) -> None:
        queue.refresh()
        queue.claim("SOD-1")
        updated = queue.set_status("SOD-1", WorkItemStatus.RUNNING)
        assert updated is not None
        assert updated.status is WorkItemStatus.RUNNING
        assert updated.lease is not None

    def test_a_release_drops_the_lease(self, queue: WorkQueue) -> None:
        queue.refresh()
        queue.claim("SOD-1")
        released = queue.release("SOD-1")
        assert released is not None
        assert released.status is WorkItemStatus.QUEUED
        assert released.lease is None

    def test_a_released_issue_is_claimable_again(
        self, queue: WorkQueue, client: JiraClient, records: MemoryRecordStore
    ) -> None:
        queue.refresh()
        queue.claim("SOD-1")
        queue.release("SOD-1")
        other = WorkQueue(client=client, records=records, owner="worker-b")
        assert other.claim("SOD-1") is not None

    def test_a_cycle_id_joins_the_history(self, queue: WorkQueue) -> None:
        queue.refresh()
        queue.set_status("SOD-1", WorkItemStatus.RUNNING, cycle_id="cycle-1")
        updated = queue.set_status("SOD-1", WorkItemStatus.DONE, cycle_id="cycle-2")
        assert updated is not None
        assert updated.cycle_ids == ["cycle-1", "cycle-2"]

    def test_the_same_cycle_id_is_not_recorded_twice(self, queue: WorkQueue) -> None:
        queue.refresh()
        queue.set_status("SOD-1", WorkItemStatus.RUNNING, cycle_id="cycle-1")
        updated = queue.set_status("SOD-1", WorkItemStatus.BLOCKED, cycle_id="cycle-1")
        assert updated is not None
        assert updated.cycle_ids == ["cycle-1"]

    def test_an_unknown_issue_takes_no_status(self, queue: WorkQueue) -> None:
        assert queue.set_status("SOD-404", WorkItemStatus.DONE) is None

    def test_a_release_clears_the_token_multiplier(
        self, queue: WorkQueue, records: MemoryRecordStore
    ) -> None:
        """A raised ceiling covers one attempt. The attempt ends when the lease drops."""
        queue.refresh()
        held = queue.stored("SOD-1")
        assert held is not None
        item, version = held
        queue.save(item.model_copy(update={"token_multiplier": 2.0}), expected_version=version)
        queue.claim("SOD-1")
        done = queue.set_status("SOD-1", WorkItemStatus.DONE, release=True)
        assert done is not None
        assert done.token_multiplier is None

    def test_a_blocked_issue_keeps_the_token_multiplier(self, queue: WorkQueue) -> None:
        """A blocked cycle resumes, and it needs the ceiling it started with."""
        queue.refresh()
        held = queue.stored("SOD-1")
        assert held is not None
        item, version = held
        queue.save(item.model_copy(update={"token_multiplier": 2.0}), expected_version=version)
        queue.claim("SOD-1")
        blocked = queue.set_status("SOD-1", WorkItemStatus.BLOCKED)
        assert blocked is not None
        assert blocked.token_multiplier == 2.0

    def test_reading_by_status(self, queue: WorkQueue) -> None:
        queue.refresh()
        queue.claim("SOD-1")
        assert [item.key for item in queue.by_status(WorkItemStatus.LEASED)] == ["SOD-1"]
        assert queue.by_status(WorkItemStatus.DONE) == []

    def test_a_record_of_another_kind_is_not_a_work_item(
        self, queue: WorkQueue, records: MemoryRecordStore
    ) -> None:
        """One index holds every kind of record, so the kind has to filter the read."""
        queue.refresh()
        pk, sk = question_key("SOD-1", "q1")
        records.put(
            Record(pk=pk, sk=sk, kind=RecordKind.QUESTION, data={}, status="queued", version=0)
        )
        assert [item.key for item in queue.by_status(WorkItemStatus.QUEUED)] == ["SOD-1"]

    def test_building_from_settings(
        self, client: JiraClient, records: MemoryRecordStore, no_config_file: Path
    ) -> None:
        settings = load_settings(
            None,
            jira={"lease_seconds": 120},
            forge={"org": "acme", "repo": "widgets", "branch_prefix": "bots/"},
        )
        queue = WorkQueue.from_settings(settings, client=client, records=records)
        assert queue.lease_seconds == 120
        assert queue.branch_prefix == "bots/"
        assert queue.owner != ""


class TestAskingAQuestion:
    """A question reaches the record store first, and Jira second."""

    @pytest.fixture
    def channel(self, client: JiraClient, records: MemoryRecordStore) -> FeedbackChannel:
        """Build a channel that posts to Jira.

        :param client: The Jira client.
        :param records: The record store.
        :returns: The channel.
        """
        return FeedbackChannel(client=client, records=records)

    def test_the_record_lands(self, channel: FeedbackChannel, records: MemoryRecordStore) -> None:
        asked = channel.ask("SOD-1", "Which database?", question_id="q1")
        pk, sk = question_key("SOD-1", "q1")
        assert records.get(pk, sk) is not None
        assert asked.status is QuestionStatus.OPEN

    def test_the_comment_carries_the_marker_and_the_format(
        self, channel: FeedbackChannel, api: FakeApi
    ) -> None:
        """A person who has to guess the reply format answers in prose, and the poll misses."""
        channel.ask("SOD-1", "Which database?", question_id="q1")
        body = api.added[0][1]
        assert marker_for("q1") in body
        assert "sodbreak answer q1:" in body

    def test_the_comment_id_is_recorded(self, channel: FeedbackChannel) -> None:
        asked = channel.ask("SOD-1", "Which database?", question_id="q1")
        stored = channel.get("SOD-1", "q1")
        assert stored is not None
        assert stored.jira_comment_id == asked.jira_comment_id
        assert stored.jira_comment_id == "101"

    def test_the_options_and_the_context_reach_the_comment(
        self, channel: FeedbackChannel, api: FakeApi
    ) -> None:
        channel.ask(
            "SOD-1",
            "Promote to maturity 2?",
            kind=QuestionKind.PROMOTION,
            context="Nine of ten targets pass.",
            options=["yes", "no"],
            question_id="q1",
        )
        body = api.added[0][1]
        assert "Nine of ten targets pass." in body
        assert "yes, no" in body

    def test_an_expiry_is_stated_in_the_comment(
        self, channel: FeedbackChannel, api: FakeApi
    ) -> None:
        with time_machine.travel(START, tick=False):
            channel.ask("SOD-1", "Which database?", expires_in=60, question_id="q1")
        assert "counts as a refusal" in api.added[0][1]

    def test_a_dry_run_posts_no_comment(
        self, client: JiraClient, records: MemoryRecordStore, api: FakeApi
    ) -> None:
        """A dry run must reach no real board, and the record still has to exist."""
        channel = FeedbackChannel(client=client, records=records, comment_on_question=False)
        channel.ask("SOD-1", "Which database?", question_id="q1")
        assert api.added == []
        assert channel.get("SOD-1", "q1") is not None

    def test_a_generated_id_is_unique(self, channel: FeedbackChannel) -> None:
        first = channel.ask("SOD-1", "One?")
        second = channel.ask("SOD-1", "Two?")
        assert first.id != second.id

    def test_an_unreadable_comment_answer_leaves_the_record_alone(
        self, records: MemoryRecordStore
    ) -> None:
        class Odd(FakeApi):
            def issue_add_comment(self, issue_key: str, comment: str) -> object:
                return "created"

        client = JiraClient(url="https://jira.example.invalid", api=Odd())
        channel = FeedbackChannel(client=client, records=records)
        asked = channel.ask("SOD-1", "Which database?", question_id="q1")
        assert asked.jira_comment_id is None

    def test_building_from_settings(
        self, client: JiraClient, records: MemoryRecordStore, no_config_file: Path
    ) -> None:
        settings = load_settings(None, jira={"comment_on_question": False})
        channel = FeedbackChannel.from_settings(settings, client=client, records=records)
        assert channel.comment_on_question is False


class TestAnsweringThroughTheWebUi:
    """The first door. The web UI writes straight onto the record."""

    @pytest.fixture
    def channel(self, client: JiraClient, records: MemoryRecordStore) -> FeedbackChannel:
        """Build a channel that posts no comment.

        :param client: The Jira client.
        :param records: The record store.
        :returns: The channel.
        """
        return FeedbackChannel(client=client, records=records, comment_on_question=False)

    def test_an_answer_lands(self, channel: FeedbackChannel) -> None:
        channel.ask("SOD-1", "Which database?", question_id="q1")
        answered = channel.answer("SOD-1", "q1", "DynamoDB", by="a-person")
        assert answered is not None
        assert answered.answer == "DynamoDB"
        assert answered.answered_by == "a-person"
        assert answered.status is QuestionStatus.ANSWERED

    def test_an_answered_question_leaves_the_open_list(self, channel: FeedbackChannel) -> None:
        channel.ask("SOD-1", "Which database?", question_id="q1")
        channel.answer("SOD-1", "q1", "DynamoDB")
        assert channel.open_questions("SOD-1") == []
        assert len(channel.questions("SOD-1")) == 1

    def test_a_second_answer_is_refused(self, channel: FeedbackChannel) -> None:
        """The first answer may already have changed what the loop did."""
        channel.ask("SOD-1", "Which database?", question_id="q1")
        channel.answer("SOD-1", "q1", "DynamoDB")
        assert channel.answer("SOD-1", "q1", "Postgres") is None

    def test_an_unknown_question_is_refused(self, channel: FeedbackChannel) -> None:
        assert channel.answer("SOD-1", "nope", "DynamoDB") is None

    def test_an_answer_outside_the_options_is_refused(self, channel: FeedbackChannel) -> None:
        channel.ask("SOD-1", "Promote?", options=["yes", "no"], question_id="q1")
        assert channel.answer("SOD-1", "q1", "maybe") is None
        assert channel.answer("SOD-1", "q1", "yes") is not None

    def test_questions_from_two_issues_stay_apart(self, channel: FeedbackChannel) -> None:
        channel.ask("SOD-1", "One?", question_id="q1")
        channel.ask("SOD-2", "Two?", question_id="q2")
        assert [question.id for question in channel.questions("SOD-1")] == ["q1"]

    def test_withdrawing_closes_a_question(self, channel: FeedbackChannel) -> None:
        channel.ask("SOD-1", "Which database?", question_id="q1")
        withdrawn = channel.withdraw("SOD-1", "q1")
        assert withdrawn is not None
        assert withdrawn.status is QuestionStatus.WITHDRAWN
        assert channel.open_questions("SOD-1") == []

    def test_withdrawing_twice_is_refused(self, channel: FeedbackChannel) -> None:
        channel.ask("SOD-1", "Which database?", question_id="q1")
        channel.withdraw("SOD-1", "q1")
        assert channel.withdraw("SOD-1", "q1") is None

    def test_withdrawing_an_unknown_question_is_refused(self, channel: FeedbackChannel) -> None:
        assert channel.withdraw("SOD-1", "nope") is None


class TestAnsweringThroughJira:
    """The second door. A person comments, and the poller reads it."""

    @pytest.fixture
    def channel(self, client: JiraClient, records: MemoryRecordStore) -> FeedbackChannel:
        """Build a channel that posts to Jira.

        :param client: The Jira client.
        :param records: The record store.
        :returns: The channel.
        """
        return FeedbackChannel(client=client, records=records)

    def test_the_pattern_finds_an_answer_line(self) -> None:
        found = answer_pattern("q1").search("Good question.\nsodbreak answer q1: DynamoDB\n")
        assert found is not None
        assert found.group(1).strip() == "DynamoDB"

    def test_the_pattern_ignores_another_question(self) -> None:
        assert answer_pattern("q1").search("sodbreak answer q2: DynamoDB") is None

    def test_the_pattern_reads_any_letter_case(self) -> None:
        found = answer_pattern("q1").search("Sodbreak Answer q1: DynamoDB")
        assert found is not None

    def test_a_comment_answer_lands(self, channel: FeedbackChannel, api: FakeApi) -> None:
        channel.ask("SOD-1", "Which database?", question_id="q1")
        api.comments["SOD-1"].append(
            {
                "id": "200",
                "body": "sodbreak answer q1: DynamoDB",
                "author": {"displayName": "A Person"},
            }
        )
        answered = channel.poll("SOD-1")
        assert [question.answer for question in answered] == ["DynamoDB"]
        assert answered[0].answered_by == "A Person"

    def test_the_bots_own_comment_is_not_an_answer(self, channel: FeedbackChannel) -> None:
        """The posted question holds the reply format, so a naive match would answer itself."""
        channel.ask("SOD-1", "Which database?", question_id="q1")
        assert channel.poll("SOD-1") == []

    def test_no_open_question_makes_no_jira_call(
        self, channel: FeedbackChannel, api: FakeApi
    ) -> None:
        """A worker with nothing waiting must not poll a real board on every loop turn."""
        before = len(api.calls)
        assert channel.poll("SOD-1") == []
        assert len(api.calls) == before

    def test_one_poll_covers_every_open_question(
        self, channel: FeedbackChannel, api: FakeApi
    ) -> None:
        channel.ask("SOD-1", "One?", question_id="q1")
        channel.ask("SOD-1", "Two?", question_id="q2")
        api.comments["SOD-1"].append(
            {"id": "200", "body": "sodbreak answer q1: yes\nsodbreak answer q2: no"}
        )
        reads = [call for call in api.calls if call[0] == "issue_get_comments"]
        answered = channel.poll("SOD-1")
        after = [call for call in api.calls if call[0] == "issue_get_comments"]
        assert len(answered) == 2
        assert len(after) == len(reads) + 1

    def test_an_answer_outside_the_options_is_ignored(
        self, channel: FeedbackChannel, api: FakeApi
    ) -> None:
        channel.ask("SOD-1", "Promote?", options=["yes", "no"], question_id="q1")
        api.comments["SOD-1"].append({"id": "200", "body": "sodbreak answer q1: maybe"})
        assert channel.poll("SOD-1") == []

    def test_an_anonymous_comment_is_attributed_to_jira(
        self, channel: FeedbackChannel, api: FakeApi
    ) -> None:
        channel.ask("SOD-1", "Which database?", question_id="q1")
        api.comments["SOD-1"].append({"id": "200", "body": "sodbreak answer q1: DynamoDB"})
        answered = channel.poll("SOD-1")
        assert answered[0].answered_by == "jira"


class TestExpiringAQuestion:
    """What keeps an unattended worker moving."""

    @pytest.fixture
    def channel(self, client: JiraClient, records: MemoryRecordStore) -> FeedbackChannel:
        """Build a channel that posts no comment.

        :param client: The Jira client.
        :param records: The record store.
        :returns: The channel.
        """
        return FeedbackChannel(client=client, records=records, comment_on_question=False)

    def test_a_lapsed_question_becomes_a_denial(self, channel: FeedbackChannel) -> None:
        with time_machine.travel(START, tick=False) as traveller:
            channel.ask("SOD-1", "Run this command?", expires_in=60, question_id="q1")
            assert channel.expire("SOD-1") == []
            traveller.move_to(START + dt.timedelta(seconds=61))
            expired = channel.expire("SOD-1")
        assert [question.answer for question in expired] == [DENIAL]
        assert expired[0].status is QuestionStatus.EXPIRED

    def test_a_question_with_no_expiry_waits(self, channel: FeedbackChannel) -> None:
        with time_machine.travel(START, tick=False) as traveller:
            channel.ask("SOD-1", "Which database?", question_id="q1")
            traveller.move_to(START + dt.timedelta(days=30))
            assert channel.expire("SOD-1") == []

    def test_an_answered_question_never_expires(self, channel: FeedbackChannel) -> None:
        with time_machine.travel(START, tick=False) as traveller:
            channel.ask("SOD-1", "Which database?", expires_in=60, question_id="q1")
            channel.answer("SOD-1", "q1", "DynamoDB")
            traveller.move_to(START + dt.timedelta(seconds=61))
            assert channel.expire("SOD-1") == []

    def test_an_expired_question_takes_no_later_answer(self, channel: FeedbackChannel) -> None:
        with time_machine.travel(START, tick=False) as traveller:
            channel.ask("SOD-1", "Run this command?", expires_in=60, question_id="q1")
            traveller.move_to(START + dt.timedelta(seconds=61))
            channel.expire("SOD-1")
            assert channel.answer("SOD-1", "q1", "yes") is None


class TestAChannelWithNoJiraClient:
    """What the web process runs on.

    The web UI answers a question, and it holds no Jira credential. So the record store is
    the required collaborator and the client is not. Every method still answers, and the
    two that reach Jira skip that call rather than raising.
    """

    @pytest.fixture
    def channel(self, records: MemoryRecordStore) -> FeedbackChannel:
        """Build a channel with no client.

        :param records: The record store.
        :returns: The channel.
        """
        return FeedbackChannel(records=records)

    def test_the_records_arrive_first(self, records: MemoryRecordStore) -> None:
        """The record store is positional, so the web process needs no keyword."""
        assert FeedbackChannel(records).client is None

    def test_asking_writes_the_record(
        self,
        channel: FeedbackChannel,
        records: MemoryRecordStore,
    ) -> None:
        """A question with no comment still blocks a cycle, which is the point of it."""
        asked = channel.ask("SOD-1", "Which database?", question_id="q1")
        pk, sk = question_key("SOD-1", "q1")
        assert records.get(pk, sk) is not None
        assert asked.status is QuestionStatus.OPEN

    def test_asking_posts_no_comment(self, channel: FeedbackChannel) -> None:
        """No client means no call, so the comment id stays empty."""
        assert channel.ask("SOD-1", "Which database?", question_id="q1").jira_comment_id is None

    def test_answering_works(self, channel: FeedbackChannel) -> None:
        """This is the path the web form takes."""
        channel.ask("SOD-1", "Which database?", question_id="q1")
        answered = channel.answer("SOD-1", "q1", "DynamoDB", by="a person")
        assert answered is not None
        assert answered.status is QuestionStatus.ANSWERED
        assert answered.answered_by == "a person"

    def test_an_answer_outside_the_options_is_refused(self, channel: FeedbackChannel) -> None:
        """The check sits here, so a hand built form post fails closed too."""
        channel.ask("SOD-1", "Push it?", options=["yes", "no"], question_id="q1")
        assert channel.answer("SOD-1", "q1", "maybe") is None

    def test_polling_answers_nothing(self, channel: FeedbackChannel) -> None:
        """A poll with no client returns an empty list rather than raising."""
        channel.ask("SOD-1", "Which database?", question_id="q1")
        assert channel.poll("SOD-1") == []

    def test_polling_leaves_the_question_open(self, channel: FeedbackChannel) -> None:
        """A skipped poll must not close anything, because nobody answered."""
        channel.ask("SOD-1", "Which database?", question_id="q1")
        channel.poll("SOD-1")
        assert len(channel.open_questions("SOD-1")) == 1

    def test_expiring_still_works(self, channel: FeedbackChannel) -> None:
        """The expiry reads the clock and the store, so it needs no client at all."""
        with time_machine.travel(START, tick=False) as traveller:
            channel.ask("SOD-1", "Run this command?", expires_in=60, question_id="q1")
            traveller.move_to(START + dt.timedelta(seconds=61))
            expired = channel.expire("SOD-1")
        assert [question.answer for question in expired] == [DENIAL]

    def test_the_settings_factory_takes_no_client(self, no_config_file: Path) -> None:
        """``create_app`` calls it this way, with the records and nothing else."""
        settings = load_settings(None)
        channel = FeedbackChannel.from_settings(settings, records=MemoryRecordStore())
        assert channel.client is None
