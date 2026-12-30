"""Cover every write the web process owns, apart from the answer.

The web process reads almost everything and writes ten things. The answer path belongs to
:class:`~sodbreak.jira.feedback.FeedbackChannel`, so this module covers the other nine: the
maturity decision, the requeue, the early start, the wait release, the turn, the ticket, the
score, the maturity goal, and the queue switch.

Each of the three queued writes is covered twice over, and this module owns the smaller half.
:mod:`tests.test_loop_continuations` covers the turn queue, so :class:`TestSay` covers only
the delegation. :mod:`tests.test_jira_groom` covers the filing, so :class:`TestRequestTicket`
covers only the record and the refusals. :mod:`tests.test_loop_scoring_requests` covers the
score queue, so :class:`TestRequestScore` does the same.

Each refusal gets its own test, because each one shows a person a different sentence and a
form has nowhere else to say why.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from sodbreak.jira.groom import GroomChannel
from sodbreak.loop.continuations import ContinuationError
from sodbreak.loop.engine import project_record
from sodbreak.models.cycle import CycleStatus
from sodbreak.models.score import (
    MAX_MATURITY,
    MIN_MATURITY,
    MaturityMove,
    ProjectState,
)
from sodbreak.models.work import (
    WAIT_LABEL,
    FrameworkTicket,
    TicketState,
    WorkItem,
    WorkItemStatus,
)
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import EVERY_TARGET, project_key, score_request_key, work_key
from sodbreak.storage.memory import MemoryRecordStore
from sodbreak.targets.registry import TargetRegistry
from sodbreak.web.writer import (
    MAX_TOKEN_MULTIPLIER,
    REJECTED,
    TOKEN_MULTIPLIERS,
    MaturityError,
    PauseError,
    ProposalError,
    RejectError,
    RequeueError,
    ScoreError,
    StartNowError,
    StoreWriter,
    TicketError,
    WaitError,
)
from test_jira_groom import (
    TARGET_ID as TICKET_TARGET_ID,
)
from test_jira_groom import (
    make_settings,
    seed_failing,
)
from test_jira_groom import (
    make_target as make_ticket_target,
)
from test_jira_groom import (
    make_verdict as make_ticket_verdict,
)
from test_web_reader import (
    CYCLE_ID,
    ISSUE_KEY,
    PROJECT_ID,
    SEEDED_NOW,
    make_cycle,
    make_state,
    make_work_item,
    put_cycle,
    put_work,
)

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def records() -> MemoryRecordStore:
    """Return an empty record store.

    :returns: The store.
    """
    return MemoryRecordStore()


@pytest.fixture
def writer(records: MemoryRecordStore) -> StoreWriter:
    """Return a writer over the store.

    :param records: The record store.
    :returns: The writer.
    """
    return StoreWriter(records=records, project_id=PROJECT_ID)


def seed_state(records: MemoryRecordStore, state: ProjectState) -> None:
    """Write one project record.

    :param records: The record store.
    :param state: The state to write.
    """
    records.put(project_record(state))


def read_work(records: MemoryRecordStore) -> Record:
    """Read the work record back.

    The test reads the record rather than the item, because the status field on the record
    is the thing that keeps the item in the status index.

    :param records: The record store.
    :returns: The stored record.
    """
    pk, sk = work_key(ISSUE_KEY)
    found = records.get(pk, sk)
    assert found is not None
    return found


def read_state(records: MemoryRecordStore) -> ProjectState:
    """Read the project record back.

    :param records: The record store.
    :returns: The stored state.
    """
    pk, sk = project_key(PROJECT_ID)
    found = records.get(pk, sk)
    assert found is not None
    return ProjectState.model_validate(found.data)


class TestConfirm:
    def test_it_raises_the_maturity(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """This is the one decision a person has to make, so it has to work."""
        seed_state(records, make_state(maturity=2))
        moved = writer.confirm_proposal()
        assert moved.maturity == 3

    def test_it_writes_the_new_state(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """The next cycle reads the record, not the return value."""
        seed_state(records, make_state(maturity=2))
        writer.confirm_proposal()
        assert read_state(records).maturity == 3

    def test_it_marks_the_proposal_applied(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """An applied proposal stops the dashboard asking again."""
        seed_state(records, make_state(maturity=2))
        writer.confirm_proposal()
        proposal = read_state(records).proposal
        assert proposal is not None
        assert proposal.applied

    def test_it_carries_out_a_demotion_too(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """A project that regresses has to be able to go down. Confirm covers both moves."""
        seed_state(records, make_state(maturity=5, move=MaturityMove.DEMOTE))
        assert writer.confirm_proposal().maturity == 4

    def test_a_second_confirm_is_refused(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """A replayed form must not raise the maturity twice."""
        seed_state(records, make_state(maturity=2))
        writer.confirm_proposal()
        with pytest.raises(ProposalError, match="already applied"):
            writer.confirm_proposal()

    def test_a_second_confirm_leaves_the_maturity_alone(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """The refusal has to happen before the write, not after it."""
        seed_state(records, make_state(maturity=2))
        writer.confirm_proposal()
        with pytest.raises(ProposalError):
            writer.confirm_proposal()
        assert read_state(records).maturity == 3


class TestReject:
    def test_it_leaves_the_maturity_alone(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """A refusal is the whole point of ``project.promote_confirm``."""
        seed_state(records, make_state(maturity=2))
        assert writer.reject_proposal().maturity == 2
        assert read_state(records).maturity == 2

    def test_it_writes_the_refusal(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """The next cycle may raise the same proposal, so a reader needs the record."""
        seed_state(records, make_state(maturity=2))
        writer.reject_proposal()
        stored = read_state(records).proposal
        assert stored is not None
        assert stored.applied
        assert REJECTED in stored.reason

    def test_it_marks_the_proposal_held_and_applied(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """``HOLD`` plus applied is what stops the dashboard asking a second time."""
        seed_state(records, make_state(maturity=2))
        held = writer.reject_proposal().proposal
        assert held is not None
        assert held.move is MaturityMove.HOLD
        assert held.applied
        assert held.to_maturity == held.from_maturity

    def test_the_reason_names_who_refused_it(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """A refusal with no name tells the next reader nothing."""
        seed_state(records, make_state(maturity=2))
        held = writer.reject_proposal(by="a person").proposal
        assert held is not None
        assert held.reason.startswith(f"{REJECTED} a person")

    def test_the_reason_keeps_the_original_text(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """What the loop proposed matters as much as the refusal."""
        seed_state(records, make_state(maturity=2))
        held = writer.reject_proposal().proposal
        assert held is not None
        assert "met the quorum" in held.reason

    def test_it_moves_the_timestamp(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """The dashboard orders on it, so a stale value hides the decision."""
        state = make_state(maturity=2)
        seed_state(records, state)
        assert writer.reject_proposal().updated_at > state.updated_at

    def test_a_second_refusal_is_refused(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """The first refusal set ``HOLD``, and no decision waits on a held proposal."""
        seed_state(records, make_state(maturity=2))
        writer.reject_proposal()
        with pytest.raises(ProposalError, match="waiting on a decision"):
            writer.reject_proposal()


class TestRefusals:
    @pytest.mark.parametrize("decide", ["confirm_proposal", "reject_proposal"])
    def test_a_missing_project_record_is_refused(
        self,
        writer: StoreWriter,
        decide: str,
    ) -> None:
        """A store with no cycle in it has nothing to decide."""
        with pytest.raises(ProposalError, match="no project record exists"):
            getattr(writer, decide)()

    @pytest.mark.parametrize("decide", ["confirm_proposal", "reject_proposal"])
    def test_a_state_with_no_proposal_is_refused(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        decide: str,
    ) -> None:
        """Most cycles propose nothing, so this is the ordinary case."""
        state = make_state(maturity=2).model_copy(update={"proposal": None})
        seed_state(records, state)
        with pytest.raises(ProposalError, match="waiting on a decision"):
            getattr(writer, decide)()

    @pytest.mark.parametrize("decide", ["confirm_proposal", "reject_proposal"])
    def test_a_held_proposal_is_refused(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        decide: str,
    ) -> None:
        """A ``HOLD`` proposal records a decision rather than asking for one."""
        seed_state(records, make_state(maturity=2, move=MaturityMove.HOLD))
        with pytest.raises(ProposalError, match="waiting on a decision"):
            getattr(writer, decide)()

    @pytest.mark.parametrize("decide", ["confirm_proposal", "reject_proposal"])
    def test_an_applied_proposal_is_refused(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        decide: str,
    ) -> None:
        """The loop applies a proposal itself when ``promote_confirm`` is off."""
        seed_state(records, make_state(maturity=2, applied=True))
        with pytest.raises(ProposalError, match="already applied"):
            getattr(writer, decide)()

    @pytest.mark.parametrize("decide", ["confirm_proposal", "reject_proposal"])
    def test_a_refusal_writes_nothing(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        decide: str,
    ) -> None:
        """A refused decision must leave the record exactly as it was."""
        seed_state(records, make_state(maturity=2, applied=True))
        before = read_state(records)
        with pytest.raises(ProposalError):
            getattr(writer, decide)()
        assert read_state(records) == before

    @pytest.mark.parametrize("decide", ["confirm_proposal", "reject_proposal"])
    def test_an_unreadable_record_raises(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        decide: str,
    ) -> None:
        """A record written by an older version fails validation rather than half applying."""
        pk, sk = project_key(PROJECT_ID)
        records.put(Record(pk=pk, sk=sk, kind=RecordKind.PROJECT, data={"project_id": PROJECT_ID}))
        with pytest.raises(Exception, match="maturity"):
            getattr(writer, decide)()


class TestTheDefaults:
    def test_the_project_id_is_required(self, records: MemoryRecordStore) -> None:
        """A writer bound to no project would write into another project's records."""
        with pytest.raises(TypeError):
            StoreWriter(records=records)  # type: ignore[call-arg]

    def test_the_author_defaults_to_the_web(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """The form passes no name, and the record still says where it came from."""
        seed_state(records, make_state(maturity=2))
        held = writer.reject_proposal().proposal
        assert held is not None
        assert held.reason.startswith(f"{REJECTED} web")


class TestRequeue:
    def test_a_failed_item_returns_to_the_queue(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """This is the whole point. A failed item is unclaimable until something moves it."""
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        assert writer.requeue(ISSUE_KEY).status is WorkItemStatus.QUEUED

    def test_the_record_carries_the_new_status(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """The status index reads the record field, so the payload alone is not enough.

        An item written without it leaves ``gsi_status``. It would then vanish from every
        queue page while still sitting in the table.
        """
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        writer.requeue(ISSUE_KEY)
        assert read_work(records).status == WorkItemStatus.QUEUED.value

    def test_it_drops_the_lease(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """A cycle that raised mid run can leave a lease behind, and a lease blocks a claim."""
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=True))
        assert writer.requeue(ISSUE_KEY).lease is None

    def test_the_worker_can_claim_it_again(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """The test asserts the outcome a person wants rather than the fields behind it."""
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=True))
        item = WorkItem.model_validate(read_work(records).data)
        assert not item.is_claimable(SEEDED_NOW)
        assert writer.requeue(ISSUE_KEY).is_claimable(SEEDED_NOW)

    def test_it_keeps_the_cycle_history(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """The failed cycle stays recorded. The worker runs a new one beside it."""
        held = make_work_item(status=WorkItemStatus.FAILED, leased=False)
        put_work(records, held)
        assert writer.requeue(ISSUE_KEY).cycle_ids == held.cycle_ids

    def test_it_bumps_the_version(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """The write is conditional, so the next writer needs the version to move."""
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        before = read_work(records).version
        writer.requeue(ISSUE_KEY)
        assert read_work(records).version == before + 1

    def test_a_missing_item_raises(self, writer: StoreWriter) -> None:
        """A typed issue key reaches here, and the message has to name it."""
        with pytest.raises(RequeueError, match=ISSUE_KEY):
            writer.requeue(ISSUE_KEY)

    @pytest.mark.parametrize(
        "status",
        [
            WorkItemStatus.QUEUED,
            WorkItemStatus.LEASED,
            WorkItemStatus.RUNNING,
            WorkItemStatus.BLOCKED,
            WorkItemStatus.DONE,
        ],
    )
    def test_only_a_failed_item_qualifies(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        status: WorkItemStatus,
    ) -> None:
        """A running item belongs to a worker. Clearing it would let a second one claim it."""
        put_work(records, make_work_item(status=status, leased=False))
        with pytest.raises(RequeueError, match=status.value):
            writer.requeue(ISSUE_KEY)

    def test_a_refused_requeue_changes_nothing(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """A stale page posts this button, so the refusal has to leave the record alone."""
        put_work(records, make_work_item(status=WorkItemStatus.RUNNING, leased=True))
        before = read_work(records)
        with pytest.raises(RequeueError):
            writer.requeue(ISSUE_KEY)
        assert read_work(records) == before

    def test_a_lost_race_raises(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Two people pressing the button at once must not both report success."""
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        monkeypatch.setattr(records, "put_if_unchanged", lambda *_args: False)
        with pytest.raises(RequeueError, match="Reload"):
            writer.requeue(ISSUE_KEY)

    def test_the_author_reaches_the_log(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The API and the form both write here, so the log line says which one asked."""
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        with caplog.at_level("INFO"):
            writer.requeue(ISSUE_KEY, by="api")
        assert any(record.by == "api" for record in caplog.records if hasattr(record, "by"))


class TestTheTokenMultiplier:
    """A retry may ask for a bigger token ceiling, because the last run ran out of one."""

    def test_a_plain_requeue_asks_for_nothing(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        assert writer.requeue(ISSUE_KEY).token_multiplier is None

    def test_a_multiplier_lands_on_the_item(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """The engine reads this field, so a requeue that drops it buys the retry nothing."""
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        assert writer.requeue(ISSUE_KEY, token_multiplier=2.0).token_multiplier == 2.0

    def test_the_record_carries_it(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        writer.requeue(ISSUE_KEY, token_multiplier=1.5)
        pk, sk = work_key(ISSUE_KEY)
        found = records.get(pk, sk)
        assert found is not None
        assert found.data["token_multiplier"] == 1.5

    def test_one_times_the_ceiling_stores_as_absent(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """The form always sends a value, and its first choice means no change.

        Storing 1.0 would make the engine build a copy of the budget with the same numbers
        in it, and it would make the work page claim a raise nobody asked for.
        """
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        assert writer.requeue(ISSUE_KEY, token_multiplier=1.0).token_multiplier is None

    def test_a_multiplier_above_the_ceiling_is_refused(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """The form cannot send this. An API caller is not a form."""
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        with pytest.raises(RequeueError, match="refused"):
            writer.requeue(ISSUE_KEY, token_multiplier=MAX_TOKEN_MULTIPLIER + 0.1)

    @pytest.mark.parametrize("value", [0.0, -1.0])
    def test_a_multiplier_at_or_below_zero_is_refused(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        value: float,
    ) -> None:
        """Zero tokens would make the cycle fail at its first stage boundary."""
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        with pytest.raises(RequeueError, match="above zero"):
            writer.requeue(ISSUE_KEY, token_multiplier=value)

    def test_a_refused_multiplier_writes_nothing(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """A refusal must leave the item failed, not queued under the old ceiling."""
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        before = read_work(records)
        with pytest.raises(RequeueError):
            writer.requeue(ISSUE_KEY, token_multiplier=99.0)
        assert read_work(records) == before

    def test_the_multiplier_reaches_the_log(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A raised ceiling is a spend decision, so the log line records it."""
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        with caplog.at_level("INFO"):
            writer.requeue(ISSUE_KEY, token_multiplier=3.0)
        assert any(
            record.token_multiplier == 3.0
            for record in caplog.records
            if hasattr(record, "token_multiplier")
        )

    def test_every_offered_choice_is_accepted(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """The form offers these four, so the writer must take all four."""
        for value, _label in TOKEN_MULTIPLIERS:
            put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
            writer.requeue(ISSUE_KEY, token_multiplier=value)

    def test_the_largest_choice_is_the_ceiling(self) -> None:
        """A choice the form offers and the writer refuses would be a dead option."""
        assert max(value for value, _label in TOKEN_MULTIPLIERS) == MAX_TOKEN_MULTIPLIER

    def test_the_first_choice_changes_nothing(self) -> None:
        """A select renders its first choice by default, so that one must be the plain retry."""
        assert TOKEN_MULTIPLIERS[0][0] == 1.0


class TestTheOriginRefresh:
    """A retry may ask to start from the commit origin holds.

    The engine reads this field and resets the work branch. A requeue that dropped it would
    leave a person's hand written fix invisible, which is the whole defect the flag fixes.
    """

    def test_a_plain_requeue_asks_for_nothing(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """The default has to be off. The refresh discards work."""
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        assert writer.requeue(ISSUE_KEY).refresh_from_origin is False

    def test_the_flag_lands_on_the_item(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        assert writer.requeue(ISSUE_KEY, refresh_from_origin=True).refresh_from_origin is True

    def test_the_record_carries_it(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """The worker reads the record rather than the return value."""
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        writer.requeue(ISSUE_KEY, refresh_from_origin=True)
        pk, sk = work_key(ISSUE_KEY)
        found = records.get(pk, sk)
        assert found is not None
        assert found.data["refresh_from_origin"] is True

    def test_a_set_flag_clears_on_a_plain_retry(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """A second retry with the box unchecked must not inherit the first one's answer."""
        put_work(
            records,
            make_work_item(status=WorkItemStatus.FAILED, leased=False).model_copy(
                update={"refresh_from_origin": True}
            ),
        )
        assert writer.requeue(ISSUE_KEY).refresh_from_origin is False

    def test_the_flag_reaches_the_log(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Discarding work is a decision, so the log line records who asked."""
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        with caplog.at_level("INFO"):
            writer.requeue(ISSUE_KEY, refresh_from_origin=True)
        assert any(
            record.refresh_from_origin is True
            for record in caplog.records
            if hasattr(record, "refresh_from_origin")
        )

    def test_both_options_travel_together(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """A retry may want more tokens and a fresh branch at once."""
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        queued = writer.requeue(ISSUE_KEY, token_multiplier=2.0, refresh_from_origin=True)
        assert queued.token_multiplier == 2.0
        assert queued.refresh_from_origin is True

    def test_a_refused_requeue_writes_nothing(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """A refusal must not leave the flag set on a still failed item."""
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        before = read_work(records)
        with pytest.raises(RequeueError):
            writer.requeue(ISSUE_KEY, token_multiplier=99.0, refresh_from_origin=True)
        assert read_work(records) == before


class TestTheCommitDiscard:
    """The opposite move. The refresh takes what origin holds, and this throws it away.

    A cycle can leave a branch worse than it found it. A half applied plan step, or three
    commits that solve the wrong problem, sit on the branch and every later cycle builds on
    them. So a person asks for the default branch instead.
    """

    def test_a_plain_requeue_asks_for_nothing(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """The default has to be off. The discard throws every commit away."""
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        assert writer.requeue(ISSUE_KEY).discard_commits is False

    def test_the_flag_lands_on_the_item(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        assert writer.requeue(ISSUE_KEY, discard_commits=True).discard_commits is True

    def test_the_record_carries_it(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """The worker reads the record rather than the return value."""
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        writer.requeue(ISSUE_KEY, discard_commits=True)
        pk, sk = work_key(ISSUE_KEY)
        found = records.get(pk, sk)
        assert found is not None
        assert found.data["discard_commits"] is True

    def test_a_set_flag_clears_on_a_plain_retry(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """A second retry with the box unchecked must not inherit the first one's answer."""
        put_work(
            records,
            make_work_item(status=WorkItemStatus.FAILED, leased=False).model_copy(
                update={"discard_commits": True}
            ),
        )
        assert writer.requeue(ISSUE_KEY).discard_commits is False

    def test_the_flag_reaches_the_log(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """This discards more work than any other web write, so the log records it."""
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        with caplog.at_level("INFO"):
            writer.requeue(ISSUE_KEY, discard_commits=True)
        assert any(
            record.discard_commits is True
            for record in caplog.records
            if hasattr(record, "discard_commits")
        )

    def test_both_resets_together_are_refused(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """They ask for opposite moves, so a person who ticked both has not decided."""
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        with pytest.raises(RequeueError, match="Pick one"):
            writer.requeue(ISSUE_KEY, refresh_from_origin=True, discard_commits=True)

    def test_the_refusal_writes_nothing(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        before = read_work(records)
        with pytest.raises(RequeueError):
            writer.requeue(ISSUE_KEY, refresh_from_origin=True, discard_commits=True)
        assert read_work(records) == before


class TestStartNow:
    """A person says the writing is finished, and the issue stops waiting.

    A new issue waits ``jira.start_delay_seconds`` after Jira created it. This write sets
    one flag. It runs no cycle, because a web request answers in milliseconds and a cycle
    runs for minutes. The worker reads the flag on its next poll.
    """

    DELAY = 21600

    @staticmethod
    def _held(records: MemoryRecordStore) -> WorkItem:
        """Write one queued item that Jira created just now.

        :param records: The record store.
        :returns: The item as it was written.
        """
        item = make_work_item(status=WorkItemStatus.QUEUED, leased=False).model_copy(
            update={"jira_created_at": SEEDED_NOW}
        )
        put_work(records, item)
        return item

    def test_the_wait_drops(self, writer: StoreWriter, records: MemoryRecordStore) -> None:
        """This is the whole point. The worker skips a held item until something waives it."""
        held = self._held(records)
        assert held.is_held(SEEDED_NOW, self.DELAY) is True
        assert writer.start_now(ISSUE_KEY).is_held(SEEDED_NOW, self.DELAY) is False

    def test_the_flag_lands_on_the_item(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        self._held(records)
        assert writer.start_now(ISSUE_KEY).skip_start_delay is True

    def test_the_record_carries_it(self, writer: StoreWriter, records: MemoryRecordStore) -> None:
        """The worker reads the record rather than the returned model."""
        self._held(records)
        writer.start_now(ISSUE_KEY)
        assert read_work(records).data["skip_start_delay"] is True

    def test_the_status_stays_queued(self, writer: StoreWriter, records: MemoryRecordStore) -> None:
        """A status change would move the item in the index and start nothing in return."""
        self._held(records)
        assert writer.start_now(ISSUE_KEY).status is WorkItemStatus.QUEUED
        assert read_work(records).status == WorkItemStatus.QUEUED.value

    def test_the_create_time_stays(self, writer: StoreWriter, records: MemoryRecordStore) -> None:
        """The flag waives the wait. It does not rewrite what Jira recorded."""
        self._held(records)
        assert writer.start_now(ISSUE_KEY).jira_created_at == SEEDED_NOW

    def test_it_bumps_the_version(self, writer: StoreWriter, records: MemoryRecordStore) -> None:
        """The write is conditional, so the next writer needs the version to move."""
        self._held(records)
        before = read_work(records).version
        writer.start_now(ISSUE_KEY)
        assert read_work(records).version == before + 1

    def test_a_missing_item_raises(self, writer: StoreWriter) -> None:
        """A typed issue key reaches here, and the message has to name it."""
        with pytest.raises(StartNowError, match=ISSUE_KEY):
            writer.start_now(ISSUE_KEY)

    @pytest.mark.parametrize(
        "status",
        [
            WorkItemStatus.LEASED,
            WorkItemStatus.RUNNING,
            WorkItemStatus.BLOCKED,
            WorkItemStatus.DONE,
            WorkItemStatus.FAILED,
        ],
    )
    def test_only_a_queued_item_qualifies(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        status: WorkItemStatus,
    ) -> None:
        """A leased item already started, and a failed one needs a requeue instead."""
        put_work(records, make_work_item(status=status, leased=False))
        with pytest.raises(StartNowError, match=status.value):
            writer.start_now(ISSUE_KEY)

    def test_a_refused_start_changes_nothing(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        """A stale page posts this button after a worker has claimed the item."""
        put_work(records, make_work_item(status=WorkItemStatus.RUNNING, leased=True))
        before = read_work(records)
        with pytest.raises(StartNowError):
            writer.start_now(ISSUE_KEY)
        assert read_work(records) == before

    def test_a_lost_race_raises(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Two people pressing the button at once must not both report success."""
        self._held(records)
        monkeypatch.setattr(records, "put_if_unchanged", lambda *_args: False)
        with pytest.raises(StartNowError, match="Reload"):
            writer.start_now(ISSUE_KEY)

    def test_a_second_call_is_harmless(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        """A replayed post reaches here, and the flag already reads true."""
        self._held(records)
        writer.start_now(ISSUE_KEY)
        assert writer.start_now(ISSUE_KEY).skip_start_delay is True

    def test_an_item_that_waits_on_nothing_still_answers(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        """A page can be stale by minutes, and refusing here would teach a person nothing."""
        put_work(records, make_work_item(status=WorkItemStatus.QUEUED, leased=False))
        assert writer.start_now(ISSUE_KEY).skip_start_delay is True

    def test_the_author_reaches_the_log(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Three surfaces write here, so the log line says which one asked."""
        self._held(records)
        with caplog.at_level("INFO"):
            writer.start_now(ISSUE_KEY, by="cli")
        assert any(record.by == "cli" for record in caplog.records if hasattr(record, "by"))


class TestReleaseWait:
    """A person lets one waiting issue run once, and the label stays where it is.

    This write differs from :class:`TestStartNow` on exactly one point. A waived start delay
    never needs waiving again, because the clock runs out. A label does not run out, so the
    release covers one run and the queue clears the flag when the lease drops.
    """

    @staticmethod
    def _waiting(records: MemoryRecordStore) -> WorkItem:
        """Write one queued item a person labelled ``sb:wait``.

        :param records: The record store.
        :returns: The item as it was written.
        """
        item = make_work_item(status=WorkItemStatus.QUEUED, leased=False).model_copy(
            update={"labels": ["security", WAIT_LABEL]}
        )
        put_work(records, item)
        return item

    def test_the_wait_drops(self, writer: StoreWriter, records: MemoryRecordStore) -> None:
        """This is the whole point. The worker skips a waiting item until a person releases it."""
        waiting = self._waiting(records)
        assert waiting.is_waiting() is True
        assert writer.release_wait(ISSUE_KEY).is_waiting() is False

    def test_the_flag_lands_on_the_item(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        self._waiting(records)
        assert writer.release_wait(ISSUE_KEY).skip_wait_label is True

    def test_the_record_carries_it(self, writer: StoreWriter, records: MemoryRecordStore) -> None:
        """The worker reads the record rather than the returned model."""
        self._waiting(records)
        writer.release_wait(ISSUE_KEY)
        assert read_work(records).data["skip_wait_label"] is True

    def test_the_label_stays_on_the_item(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        """No Jira field is written here, so taking the label off is a board decision."""
        self._waiting(records)
        assert WAIT_LABEL in writer.release_wait(ISSUE_KEY).labels

    def test_the_status_stays_queued(self, writer: StoreWriter, records: MemoryRecordStore) -> None:
        """A status change would move the item in the index and start nothing in return."""
        self._waiting(records)
        assert writer.release_wait(ISSUE_KEY).status is WorkItemStatus.QUEUED
        assert read_work(records).status == WorkItemStatus.QUEUED.value

    def test_it_bumps_the_version(self, writer: StoreWriter, records: MemoryRecordStore) -> None:
        """The write is conditional, so the next writer needs the version to move."""
        self._waiting(records)
        before = read_work(records).version
        writer.release_wait(ISSUE_KEY)
        assert read_work(records).version == before + 1

    def test_a_missing_item_raises(self, writer: StoreWriter) -> None:
        """A typed issue key reaches here, and the message has to name it."""
        with pytest.raises(WaitError, match=ISSUE_KEY):
            writer.release_wait(ISSUE_KEY)

    def test_an_item_with_no_label_raises(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        """Nothing holds it, so a release would set a flag that answers no question.

        This differs from :meth:`TestStartNow.test_an_item_that_waits_on_nothing_still_answers`
        on purpose. A delay that already elapsed leaves the flag meaningless and harmless. A
        flag set against a label that is not there survives until the next lease drop, and it
        would waive the label a person adds in between.
        """
        put_work(records, make_work_item(status=WorkItemStatus.QUEUED, leased=False))
        with pytest.raises(WaitError, match=WAIT_LABEL):
            writer.release_wait(ISSUE_KEY)

    def test_the_label_test_ignores_case(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        """A person types the label by hand, and Jira keeps whatever case they typed."""
        item = make_work_item(status=WorkItemStatus.QUEUED, leased=False).model_copy(
            update={"labels": ["SB:Wait"]}
        )
        put_work(records, item)
        assert writer.release_wait(ISSUE_KEY).skip_wait_label is True

    @pytest.mark.parametrize(
        "status",
        [
            WorkItemStatus.LEASED,
            WorkItemStatus.RUNNING,
            WorkItemStatus.BLOCKED,
            WorkItemStatus.DONE,
            WorkItemStatus.FAILED,
        ],
    )
    def test_only_a_queued_item_qualifies(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        status: WorkItemStatus,
    ) -> None:
        """A leased item already runs, and a failed one needs a requeue instead."""
        item = make_work_item(status=status, leased=False).model_copy(
            update={"labels": [WAIT_LABEL]}
        )
        put_work(records, item)
        with pytest.raises(WaitError, match=status.value):
            writer.release_wait(ISSUE_KEY)

    def test_a_refused_release_changes_nothing(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        """A stale page posts this button after a worker has claimed the item."""
        item = make_work_item(status=WorkItemStatus.RUNNING, leased=True).model_copy(
            update={"labels": [WAIT_LABEL]}
        )
        put_work(records, item)
        before = read_work(records)
        with pytest.raises(WaitError):
            writer.release_wait(ISSUE_KEY)
        assert read_work(records) == before

    def test_a_lost_race_raises(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Two people pressing the button at once must not both report success."""
        self._waiting(records)
        monkeypatch.setattr(records, "put_if_unchanged", lambda *_args: False)
        with pytest.raises(WaitError, match="Reload"):
            writer.release_wait(ISSUE_KEY)

    def test_a_second_call_is_harmless(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        """A replayed post reaches here, and the flag already reads true."""
        self._waiting(records)
        writer.release_wait(ISSUE_KEY)
        assert writer.release_wait(ISSUE_KEY).skip_wait_label is True

    def test_the_author_reaches_the_log(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """More than one surface writes here, so the log line says which one asked."""
        self._waiting(records)
        with caplog.at_level("INFO"):
            writer.release_wait(ISSUE_KEY, by="cli")
        assert any(record.by == "cli" for record in caplog.records if hasattr(record, "by"))


class TestSay:
    def test_a_turn_is_queued(self, writer: StoreWriter, records: MemoryRecordStore) -> None:
        put_cycle(records, make_cycle())
        assert writer.say(CYCLE_ID, "fix the lint error").is_waiting()

    def test_the_turn_records_who_asked(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """The API and the form both write here, so the record says which one did."""
        put_cycle(records, make_cycle())
        assert writer.say(CYCLE_ID, "fix the lint error", by="api").asked_by == "api"

    def test_the_default_says_the_form_asked(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        put_cycle(records, make_cycle())
        assert writer.say(CYCLE_ID, "fix the lint error").asked_by == "web"

    def test_a_refusal_reaches_the_caller(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """The view flashes this sentence, so the writer must not swallow it."""
        put_cycle(records, make_cycle())
        writer.say(CYCLE_ID, "fix the lint error")
        with pytest.raises(ContinuationError):
            writer.say(CYCLE_ID, "and the test too")

    def test_the_queue_starts_empty(self, writer: StoreWriter) -> None:
        assert writer.said(CYCLE_ID) == []

    def test_said_reads_the_queued_turn(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        put_cycle(records, make_cycle())
        asked = writer.say(CYCLE_ID, "fix the lint error")
        assert [one.id for one in writer.said(CYCLE_ID)] == [asked.id]

    def test_said_bounds_the_list(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        put_cycle(records, make_cycle())
        writer.say(CYCLE_ID, "fix the lint error")
        assert len(writer.said(CYCLE_ID, limit=1)) == 1

    def test_two_readers_share_one_queue(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
    ) -> None:
        """The worker builds its own queue over the same store, so the records must match."""
        put_cycle(records, make_cycle())
        asked = writer.say(CYCLE_ID, "fix the lint error")
        other = StoreWriter(records=records, project_id=PROJECT_ID)
        assert [one.id for one in other.said(CYCLE_ID)] == [asked.id]


class TestRequestTicket:
    """Cover the one write that reaches outside this project.

    The channel this process holds carries no queue, so every test here writes a record and
    reaches no Jira board. :mod:`tests.test_jira_groom` covers the filing itself.
    """

    def ticket_writer(
        self,
        records: MemoryRecordStore,
        no_config_file: Path,
        **jira: Any,
    ) -> StoreWriter:
        """Return a writer carrying a web safe groom channel.

        :param records: The record store.
        :param no_config_file: Keeps a developer's own config file out of the test.
        :param jira: Values that replace the defaults in the ``[jira]`` section.
        :returns: The writer.
        """
        channel = GroomChannel.from_settings(
            make_settings(no_config_file, **jira),
            records=records,
            targets=TargetRegistry([make_ticket_target()]),
        )
        return StoreWriter(records=records, project_id=PROJECT_ID, groom=channel)

    def test_a_failing_target_records_a_request(
        self,
        records: MemoryRecordStore,
        no_config_file: Path,
    ) -> None:
        """This is the whole route from the button to the worker."""
        seed_failing(records, make_ticket_verdict(level=2))
        writer = self.ticket_writer(records, no_config_file)
        ticket = writer.request_ticket(TICKET_TARGET_ID, by="a person")
        assert ticket.state is TicketState.REQUESTED
        assert ticket.requested_by == "a person"
        assert ticket.target_id == TICKET_TARGET_ID

    def test_the_request_reaches_the_store(
        self,
        records: MemoryRecordStore,
        no_config_file: Path,
    ) -> None:
        """The worker reads the record, so an unwritten request files nothing."""
        seed_failing(records, make_ticket_verdict(level=2))
        writer = self.ticket_writer(records, no_config_file)
        writer.request_ticket(TICKET_TARGET_ID)
        assert writer.groom is not None
        held = writer.groom.get(TICKET_TARGET_ID)
        assert held is not None
        assert held.state is TicketState.REQUESTED
        assert held.requested_by == "web"

    def test_a_repeat_request_is_safe(
        self,
        records: MemoryRecordStore,
        no_config_file: Path,
    ) -> None:
        """A person who presses twice must not get two issues."""
        seed_failing(records, make_ticket_verdict(level=2))
        writer = self.ticket_writer(records, no_config_file)
        first = writer.request_ticket(TICKET_TARGET_ID)
        second = writer.request_ticket(TICKET_TARGET_ID)
        assert second.state is TicketState.REQUESTED
        assert second.created_at == first.created_at
        assert writer.groom is not None
        assert len(writer.groom.tickets()) == 1

    def test_no_channel_refuses(self, writer: StoreWriter) -> None:
        """A process built with no channel must say so rather than raise an attribute error."""
        with pytest.raises(TicketError, match="cannot request"):
            writer.request_ticket(TICKET_TARGET_ID)

    def test_an_unknown_target_refuses(
        self,
        records: MemoryRecordStore,
        no_config_file: Path,
    ) -> None:
        """An id nobody loaded names no policy, so there is nothing to write about."""
        writer = self.ticket_writer(records, no_config_file)
        with pytest.raises(TicketError, match="no target 'nope' is loaded"):
            writer.request_ticket("nope")

    def test_a_passing_target_refuses(
        self,
        records: MemoryRecordStore,
        no_config_file: Path,
    ) -> None:
        """A stale page shows the button after a cycle raised the target."""
        seed_failing(records, make_ticket_verdict(level=4))
        writer = self.ticket_writer(records, no_config_file)
        with pytest.raises(TicketError, match="does not fail right now"):
            writer.request_ticket(TICKET_TARGET_ID)

    def test_an_unscored_target_refuses_and_says_why(
        self,
        records: MemoryRecordStore,
        no_config_file: Path,
    ) -> None:
        """A target with no verdict counts as passing, and that reading needs stating."""
        writer = self.ticket_writer(records, no_config_file)
        with pytest.raises(TicketError, match="counts as passing until a cycle scores it"):
            writer.request_ticket(TICKET_TARGET_ID)

    def test_an_open_issue_refuses(
        self,
        records: MemoryRecordStore,
        no_config_file: Path,
    ) -> None:
        """A second issue for one target is a duplicate rather than a decision."""
        seed_failing(records, make_ticket_verdict(level=2))
        writer = self.ticket_writer(records, no_config_file)
        assert writer.groom is not None
        writer.groom.save(
            FrameworkTicket(
                project_id=PROJECT_ID,
                target_id=TICKET_TARGET_ID,
                state=TicketState.FILED,
                issue_key="ABC-401",
            )
        )
        with pytest.raises(TicketError, match="ABC-401 is already open"):
            writer.request_ticket(TICKET_TARGET_ID)

    def test_a_closed_issue_still_records(
        self,
        records: MemoryRecordStore,
        no_config_file: Path,
    ) -> None:
        """A person is informed of the refile window and never blocked by it."""
        seed_failing(records, make_ticket_verdict(level=2))
        writer = self.ticket_writer(records, no_config_file)
        assert writer.groom is not None
        writer.groom.save(
            FrameworkTicket(
                project_id=PROJECT_ID,
                target_id=TICKET_TARGET_ID,
                state=TicketState.CLOSED,
                issue_key="ABC-401",
                closed_at=SEEDED_NOW,
            )
        )
        assert writer.request_ticket(TICKET_TARGET_ID).state is TicketState.REQUESTED

    def test_a_failed_create_can_be_asked_again(
        self,
        records: MemoryRecordStore,
        no_config_file: Path,
    ) -> None:
        """A person who fixed the board needs the button back, and the old body has to go."""
        seed_failing(records, make_ticket_verdict(level=2))
        writer = self.ticket_writer(records, no_config_file)
        assert writer.groom is not None
        writer.groom.save(
            FrameworkTicket(
                project_id=PROJECT_ID,
                target_id=TICKET_TARGET_ID,
                state=TicketState.FAILED,
                error="the project refused the issue type",
            )
        )
        ticket = writer.request_ticket(TICKET_TARGET_ID)
        assert ticket.state is TicketState.REQUESTED
        assert ticket.error == ""


class TestRequestScore:
    """Cover the ask. :mod:`tests.test_loop_scoring_requests` covers the queue itself."""

    def test_a_target_records_an_ask(self, writer: StoreWriter) -> None:
        """This is the whole route from the button to the worker."""
        ask = writer.request_score(TICKET_TARGET_ID, by="a person")
        assert ask.target_id == TICKET_TARGET_ID
        assert ask.asked_by == "a person"
        assert ask.is_waiting()

    def test_no_target_asks_for_every_one(self, writer: StoreWriter) -> None:
        """The list page has one button for the sweep. The route passes no target for it."""
        assert writer.request_score().target_id == EVERY_TARGET

    def test_the_ask_reaches_the_store(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        """The worker reads the record, so an unwritten ask scores nothing."""
        writer.request_score(TICKET_TARGET_ID)
        assert records.get(*score_request_key(PROJECT_ID, TICKET_TARGET_ID)) is not None

    def test_the_ask_reaches_the_worker_queue(self, writer: StoreWriter) -> None:
        """The record has to carry the index status, or the worker never finds it."""
        writer.request_score(TICKET_TARGET_ID)
        assert [one.target_id for one in writer.scores.waiting()] == [TICKET_TARGET_ID]

    def test_the_ask_runs_no_council(self, writer: StoreWriter) -> None:
        """A web request answers in milliseconds, and a council runs for minutes."""
        writer.request_score(TICKET_TARGET_ID)
        assert writer.request_score(TICKET_TARGET_ID).scored == 0

    def test_a_repeat_ask_is_safe(self, writer: StoreWriter) -> None:
        """Two councils on one unchanged tree would bill twice and answer once."""
        writer.request_score(TICKET_TARGET_ID)
        writer.request_score(TICKET_TARGET_ID)
        assert len(writer.scores.pending()) == 1

    def test_the_ask_carries_the_project(self, writer: StoreWriter) -> None:
        assert writer.request_score(TICKET_TARGET_ID).project_id == PROJECT_ID

    def test_no_channel_still_asks(self, writer: StoreWriter) -> None:
        """A score reaches no Jira board, so it needs no groom channel to be asked for."""
        assert writer.groom is None
        assert writer.request_score(TICKET_TARGET_ID).is_waiting()

    def test_an_unknown_target_refuses(
        self,
        records: MemoryRecordStore,
        no_config_file: Path,
    ) -> None:
        """An id nobody loaded names no policy, so a council would have nothing to read."""
        channel = GroomChannel.from_settings(
            make_settings(no_config_file),
            records=records,
            targets=TargetRegistry([make_ticket_target()]),
        )
        writer = StoreWriter(records=records, project_id=PROJECT_ID, groom=channel)
        with pytest.raises(ScoreError, match="no target 'nope' is loaded"):
            writer.request_score("nope")

    def test_a_loaded_target_is_accepted(
        self,
        records: MemoryRecordStore,
        no_config_file: Path,
    ) -> None:
        """A passing target still scores. A person asks to find out, not to confirm."""
        channel = GroomChannel.from_settings(
            make_settings(no_config_file),
            records=records,
            targets=TargetRegistry([make_ticket_target()]),
        )
        writer = StoreWriter(records=records, project_id=PROJECT_ID, groom=channel)
        assert writer.request_score(TICKET_TARGET_ID).is_waiting()


class TestSetMaturity:
    """Cover the one write that changes what every later cycle does."""

    def test_the_level_lands_on_the_project(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        seed_state(records, make_state(maturity=2))
        writer.set_maturity(5)
        assert read_state(records).maturity == 5

    def test_the_new_state_comes_back(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        seed_state(records, make_state(maturity=2))
        assert writer.set_maturity(5).maturity == 5

    def test_an_absent_project_record_is_created(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        """A person may set the goal before the first cycle has ever run."""
        assert records.get(*project_key(PROJECT_ID)) is None
        writer.set_maturity(3)
        assert read_state(records).maturity == 3

    def test_the_record_carries_the_level_as_its_index_status(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        """The dashboard reads the project by maturity, so a stale status hides it."""
        seed_state(records, make_state(maturity=2))
        writer.set_maturity(5)
        found = records.get(*project_key(PROJECT_ID))
        assert found is not None
        assert found.status == "5"

    def test_the_open_proposal_survives(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        """The promotion rule still owns the proposal. A goal change is not a decision on it."""
        seed_state(records, make_state(maturity=2))
        writer.set_maturity(5)
        state = read_state(records)
        assert state.proposal is not None
        assert state.proposal.move is MaturityMove.PROMOTE

    def test_the_streaks_survive(self, writer: StoreWriter, records: MemoryRecordStore) -> None:
        """The streaks carry the hysteresis across cycles, so a goal change must not clear them."""
        seed_state(records, make_state(maturity=2))
        writer.set_maturity(5)
        assert read_state(records).passing_streak == 2

    def test_the_lowest_level_is_accepted(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        seed_state(records, make_state(maturity=5))
        assert writer.set_maturity(MIN_MATURITY).maturity == MIN_MATURITY

    def test_the_highest_level_is_accepted(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        seed_state(records, make_state(maturity=5))
        assert writer.set_maturity(MAX_MATURITY).maturity == MAX_MATURITY

    def test_a_level_below_the_range_refuses(self, writer: StoreWriter) -> None:
        """The select cannot send this. An API caller is not a select."""
        with pytest.raises(MaturityError, match="maturity must be 1 to 10"):
            writer.set_maturity(MIN_MATURITY - 1)

    def test_a_level_above_the_range_refuses(self, writer: StoreWriter) -> None:
        with pytest.raises(MaturityError, match="maturity must be 1 to 10"):
            writer.set_maturity(MAX_MATURITY + 1)

    def test_a_refused_level_writes_nothing(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        """A validation error must not leave the project half moved."""
        seed_state(records, make_state(maturity=2))
        with pytest.raises(MaturityError):
            writer.set_maturity(99)
        assert read_state(records).maturity == 2

    def test_a_lost_race_refuses(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A cycle finishing in the same moment carries streaks this write would drop."""
        seed_state(records, make_state(maturity=2))
        monkeypatch.setattr(records, "put_if_unchanged", lambda *_args: False)
        with pytest.raises(MaturityError, match="another writer"):
            writer.set_maturity(5)

    def test_a_lost_race_leaves_the_level_alone(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The conditional write is the whole point, so the stored state has to survive it."""
        seed_state(records, make_state(maturity=2))
        monkeypatch.setattr(records, "put_if_unchanged", lambda *_args: False)
        with pytest.raises(MaturityError):
            writer.set_maturity(5)
        assert read_state(records).maturity == 2

    def test_the_same_level_still_writes(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        """A person confirming the current goal gets a flash, not a silent nothing."""
        seed_state(records, make_state(maturity=2))
        assert writer.set_maturity(2).maturity == 2


class TestPauseQueue:
    """The switch a person presses to hold every new pickup.

    The write carries the same weight as :class:`TestSetMaturity`. It is a read-modify-write
    over a record the loop also owns, so the streaks and any open proposal have to survive
    it, and a lost race has to refuse rather than overwrite.
    """

    def test_the_pause_lands_on_the_project(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        seed_state(records, make_state())
        writer.pause_queue(True)
        assert read_state(records).queue_paused is True

    def test_the_resume_lands_on_the_project(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        seed_state(records, make_state(paused=True))
        writer.pause_queue(False)
        assert read_state(records).queue_paused is False

    def test_the_new_state_comes_back(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        seed_state(records, make_state())
        assert writer.pause_queue(True).queue_paused is True

    def test_an_absent_project_record_is_created(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        """A person may hold the queue before the first cycle has ever run."""
        assert records.get(*project_key(PROJECT_ID)) is None
        writer.pause_queue(True)
        assert read_state(records).queue_paused is True

    def test_the_maturity_survives(self, writer: StoreWriter, records: MemoryRecordStore) -> None:
        """A pause is not a decision about which targets are active."""
        seed_state(records, make_state(maturity=4))
        writer.pause_queue(True)
        assert read_state(records).maturity == 4

    def test_the_open_proposal_survives(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        """The promotion rule still owns the proposal. A pause is not a decision on it."""
        seed_state(records, make_state())
        writer.pause_queue(True)
        state = read_state(records)
        assert state.proposal is not None
        assert state.proposal.move is MaturityMove.PROMOTE

    def test_the_streaks_survive(self, writer: StoreWriter, records: MemoryRecordStore) -> None:
        """The streaks carry the hysteresis across cycles, so a pause must not clear them."""
        seed_state(records, make_state())
        writer.pause_queue(True)
        assert read_state(records).passing_streak == 2

    def test_the_writer_is_recorded(self, writer: StoreWriter, records: MemoryRecordStore) -> None:
        """The page names who holds the queue, so the name has to reach the record."""
        seed_state(records, make_state())
        writer.pause_queue(True, by="chris")
        assert read_state(records).paused_by == "chris"

    def test_the_time_is_recorded(self, writer: StoreWriter, records: MemoryRecordStore) -> None:
        seed_state(records, make_state())
        writer.pause_queue(True)
        assert read_state(records).paused_at is not None

    def test_a_resume_still_records_who_lifted_it(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        """A resume is as much a decision as a pause, so it leaves the same trace."""
        seed_state(records, make_state(paused=True))
        writer.pause_queue(False, by="chris")
        state = read_state(records)
        assert (state.queue_paused, state.paused_by) == (False, "chris")

    def test_the_same_state_still_writes(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        """Two people pressing pause leaves the second name rather than the first."""
        seed_state(records, make_state(paused=True))
        writer.pause_queue(True, by="second")
        assert read_state(records).paused_by == "second"

    def test_the_decision_reaches_the_log(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A queue that stopped working needs an account of who stopped it."""
        seed_state(records, make_state())
        with caplog.at_level("INFO"):
            writer.pause_queue(True, by="chris")
        assert "the queue switch" in caplog.text

    def test_a_lost_race_refuses(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A cycle finishing in the same moment carries streaks this write would drop."""
        seed_state(records, make_state())
        monkeypatch.setattr(records, "put_if_unchanged", lambda *_args: False)
        with pytest.raises(PauseError, match="another writer"):
            writer.pause_queue(True)

    def test_a_lost_race_leaves_the_switch_alone(
        self,
        writer: StoreWriter,
        records: MemoryRecordStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A half applied pause would be the worst outcome, because nobody could tell."""
        seed_state(records, make_state())
        monkeypatch.setattr(records, "put_if_unchanged", lambda *_args: False)
        with pytest.raises(PauseError):
            writer.pause_queue(True)
        assert read_state(records).queue_paused is False


class TestRejectCycle:
    """A person sends a delivered cycle back, and the next cycle reads why."""

    @staticmethod
    def deliver(records: MemoryRecordStore) -> None:
        """Seed a done item whose latest cycle is done.

        :param records: The record store.
        """
        put_work(records, make_work_item(status=WorkItemStatus.DONE, leased=False))
        put_cycle(records, make_cycle())

    def test_a_rejection_returns_the_item_to_the_queue_with_the_branch_discarded(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        self.deliver(records)
        rejection = writer.reject(ISSUE_KEY, CYCLE_ID, "the parser rewrite was not asked for")
        assert rejection.cycle_id == CYCLE_ID
        item = WorkItem.model_validate(read_work(records).data)
        assert item.status is WorkItemStatus.QUEUED
        assert item.lease is None
        assert item.discard_commits is True
        assert item.refresh_from_origin is False
        assert read_work(records).status == WorkItemStatus.QUEUED.value

    def test_the_cycle_is_marked_and_the_note_is_stored(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        from sodbreak.loop.rejections import rejections_for
        from sodbreak.storage.keys import cycle_key

        self.deliver(records)
        writer.reject(ISSUE_KEY, CYCLE_ID, "  wrong file  ", by="you@example.com")
        held = records.get(*cycle_key(CYCLE_ID))
        assert held is not None
        assert held.data["rejected_by"] == "you@example.com"
        assert held.data["rejected_at"] is not None
        notes = rejections_for(records, ISSUE_KEY)
        assert [one.note for one in notes] == ["wrong file"]
        assert notes[0].by == "you@example.com"

    def test_the_actor_lands_on_the_item(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        self.deliver(records)
        writer.reject(ISSUE_KEY, CYCLE_ID, "no", by="you@example.com")
        assert WorkItem.model_validate(read_work(records).data).requeued_by == "you@example.com"

    def test_an_item_that_is_not_done_is_refused(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        put_work(records, make_work_item(status=WorkItemStatus.RUNNING))
        put_cycle(records, make_cycle())
        with pytest.raises(RejectError, match="needs done"):
            writer.reject(ISSUE_KEY, CYCLE_ID, "no")

    def test_an_older_cycle_is_refused(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        """A rejection of an older cycle would describe a branch that no longer exists."""
        from test_web_reader import OLD_CYCLE_ID

        self.deliver(records)
        with pytest.raises(RejectError, match="not the latest cycle"):
            writer.reject(ISSUE_KEY, OLD_CYCLE_ID, "no")

    def test_a_cycle_that_is_not_done_is_refused(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        put_work(records, make_work_item(status=WorkItemStatus.DONE, leased=False))
        put_cycle(records, make_cycle(status=CycleStatus.FAILED))
        with pytest.raises(RejectError, match=r"cycle .* needs done"):
            writer.reject(ISSUE_KEY, CYCLE_ID, "no")

    def test_a_second_rejection_is_refused(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        self.deliver(records)
        writer.reject(ISSUE_KEY, CYCLE_ID, "no")
        put_work(records, make_work_item(status=WorkItemStatus.DONE, leased=False))
        with pytest.raises(RejectError, match="already rejected"):
            writer.reject(ISSUE_KEY, CYCLE_ID, "again")

    def test_an_unknown_item_and_an_unknown_cycle_are_refused(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        with pytest.raises(RejectError, match="no work item"):
            writer.reject(ISSUE_KEY, CYCLE_ID, "no")
        put_work(records, make_work_item(status=WorkItemStatus.DONE, leased=False))
        with pytest.raises(RejectError, match="no cycle"):
            writer.reject(ISSUE_KEY, CYCLE_ID, "no")

    def test_a_long_note_is_refused(self, writer: StoreWriter, records: MemoryRecordStore) -> None:
        from sodbreak.loop.continuations import MAX_MESSAGE

        self.deliver(records)
        with pytest.raises(RejectError, match="refused"):
            writer.reject(ISSUE_KEY, CYCLE_ID, "x" * (MAX_MESSAGE + 1))

    def test_the_rejected_item_can_be_claimed_again(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        self.deliver(records)
        writer.reject(ISSUE_KEY, CYCLE_ID, "no")
        item = WorkItem.model_validate(read_work(records).data)
        assert item.is_claimable(SEEDED_NOW)


class TestTheActorStamps:
    """Every actor shaped write records who pressed it."""

    def test_a_requeue_names_the_person(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        assert writer.requeue(ISSUE_KEY, by="you@example.com").requeued_by == "you@example.com"

    def test_a_start_names_the_person(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        put_work(records, make_work_item(status=WorkItemStatus.QUEUED, leased=False))
        assert writer.start_now(ISSUE_KEY, by="you@example.com").started_by == "you@example.com"

    def test_a_release_names_the_person(
        self, writer: StoreWriter, records: MemoryRecordStore
    ) -> None:
        item = make_work_item(status=WorkItemStatus.QUEUED, leased=False)
        put_work(records, item.model_copy(update={"labels": [*item.labels, WAIT_LABEL]}))
        released = writer.release_wait(ISSUE_KEY, by="you@example.com")
        assert released.released_by == "you@example.com"

    def test_an_ask_carries_its_kind(self, writer: StoreWriter, records: MemoryRecordStore) -> None:
        from sodbreak.models.cycle import AskKind

        put_cycle(records, make_cycle())
        asked = writer.say(CYCLE_ID, "write it up", kind=AskKind.REPORT, by="you@example.com")
        assert asked.kind is AskKind.REPORT
        assert asked.asked_by == "you@example.com"
