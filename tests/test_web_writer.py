"""Cover the maturity decision.

The web process reads almost everything and writes two things. The answer path belongs to
:class:`~sodbreak.jira.feedback.FeedbackChannel`, so this module covers the other one.

Each refusal gets its own test, because each one shows a person a different sentence and a
form has nowhere else to say why.
"""

from __future__ import annotations

import pytest

from sodbreak.loop.engine import project_record
from sodbreak.models.score import MaturityMove, ProjectState
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import project_key
from sodbreak.storage.memory import MemoryRecordStore
from sodbreak.web.writer import REJECTED, ProposalError, StoreWriter
from test_web_reader import PROJECT_ID, make_state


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
    def test_the_project_id_defaults(self, records: MemoryRecordStore) -> None:
        """One default keeps a scratch run from needing configuration."""
        assert StoreWriter(records=records).project_id == "sodbreak"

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
