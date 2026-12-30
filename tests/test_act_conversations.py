"""Cover the Act conversation store.

Three properties carry more weight than the rest, and each one has a test that fails loudly
if the behavior moves.

1. **A history round trips.** A re-opened Act run reads what the last run wrote. A history
   that does not come back whole is the same as no conversation at all.
2. **A stale write loses.** ``expected_revision`` maps onto ``put_if_unchanged``, so two
   writers cannot both win. The loser raises ``ConversationConflict``.
3. **One cycle cannot read another one.** One store covers one cycle, because the contract
   passes no cycle id. A leak across cycles would feed one run another run's history.

Every test runs against the memory stores, so nothing reaches DynamoDB or S3.
"""

from __future__ import annotations

import datetime as dt

import pytest
from pydantic_ai.conversation_store import (
    ConversationConflict,
    ConversationEntry,
    ConversationRecord,
)
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

from sodbreak.act.conversations import BlobConversationStore, ConversationStores
from sodbreak.storage.keys import conversation_blob_key, conversation_key
from sodbreak.storage.memory import MemoryBlobStore, MemoryRecordStore

CYCLE = "cy-1"
CONVERSATION = "conv-1"


def make_ask(entry_id: str, parent_id: str | None, text: str) -> ConversationEntry:
    """Build one entry holding what a person asked.

    :param entry_id: The entry id.
    :param parent_id: The entry before it, or None for the first one.
    :param text: What the person said.
    :returns: The entry.
    """
    return ConversationEntry(
        id=entry_id,
        parent_id=parent_id,
        message=ModelRequest(parts=[UserPromptPart(content=text)]),
    )


def make_answer(entry_id: str, parent_id: str, text: str) -> ConversationEntry:
    """Build one entry holding what the model said.

    :param entry_id: The entry id.
    :param parent_id: The entry before it.
    :param text: What the model said.
    :returns: The entry.
    """
    return ConversationEntry(
        id=entry_id,
        parent_id=parent_id,
        message=ModelResponse(parts=[TextPart(content=text)]),
    )


def make_record(
    *,
    conversation_id: str = CONVERSATION,
    head_id: str | None = None,
    scope: str | None = None,
    updated_at: dt.datetime | None = None,
) -> ConversationRecord:
    """Build one conversation record.

    :param conversation_id: The conversation it covers.
    :param head_id: The newest entry, or None for an empty history.
    :param scope: What the run saved it under.
    :param updated_at: When it was written.
    :returns: The record.
    """
    options = {} if updated_at is None else {"updated_at": updated_at}
    return ConversationRecord(
        conversation_id=conversation_id,
        head_id=head_id,
        scope=scope,
        **options,
    )


@pytest.fixture
def records() -> MemoryRecordStore:
    """Build an empty record store.

    :returns: The store.
    """
    return MemoryRecordStore()


@pytest.fixture
def blobs() -> MemoryBlobStore:
    """Build an empty blob store.

    :returns: The store.
    """
    return MemoryBlobStore()


@pytest.fixture
def store(records: MemoryRecordStore, blobs: MemoryBlobStore) -> BlobConversationStore:
    """Build the store that covers one cycle.

    :param records: Where the records go.
    :param blobs: Where the entries go.
    :returns: The store.
    """
    return BlobConversationStore(records, blobs, CYCLE)


class TestTheStoreKeys:
    """The store says where it writes, so a reader can find the log."""

    def test_the_store_names_its_cycle(self, store: BlobConversationStore) -> None:
        assert store.cycle_id == CYCLE

    def test_the_entries_key_covers_the_whole_cycle(self, store: BlobConversationStore) -> None:
        """One file holds every conversation, because an entry is read by id alone."""
        assert store.entries_key == conversation_blob_key(CYCLE)

    def test_the_factory_builds_one_store_per_cycle(
        self, records: MemoryRecordStore, blobs: MemoryBlobStore
    ) -> None:
        """One executor serves many cycles, so it asks for the store it needs per run."""
        stores = ConversationStores(records, blobs)
        assert stores.for_cycle("cy-7").cycle_id == "cy-7"
        assert stores.for_cycle("cy-7").entries_key == conversation_blob_key("cy-7")


class TestAnAbsentConversation:
    """A first Act run reads nothing, and that is not an error."""

    async def test_no_record_comes_back(self, store: BlobConversationStore) -> None:
        assert await store.read_record(CONVERSATION) is None

    async def test_no_records_come_back(self, store: BlobConversationStore) -> None:
        assert await store.read_records() == []

    async def test_an_empty_history_reads_as_empty(self, store: BlobConversationStore) -> None:
        assert await store.read_history(None) == []

    async def test_an_unknown_entry_raises(self, store: BlobConversationStore) -> None:
        with pytest.raises(LookupError, match="holds no entry"):
            await store.read_entry("e-1")


class TestOneWrite:
    """A run saves a record and the entries its history added."""

    async def test_the_record_comes_back(self, store: BlobConversationStore) -> None:
        record = make_record(head_id="e-1")
        await store.write_record(
            record,
            new_entries=[make_ask("e-1", None, "fix the lint error")],
            expected_revision=None,
        )
        held = await store.read_record(CONVERSATION)
        assert held is not None
        assert held.head_id == "e-1"
        assert held.revision == record.revision

    async def test_the_record_lands_in_the_record_store(
        self, store: BlobConversationStore, records: MemoryRecordStore
    ) -> None:
        """The web reader queries the cycle partition, so the key has to be the keyed one."""
        await store.write_record(
            make_record(head_id="e-1"),
            new_entries=[make_ask("e-1", None, "go")],
            expected_revision=None,
        )
        pk, sk = conversation_key(CYCLE, CONVERSATION)
        held = records.get(pk, sk)
        assert held is not None
        assert held.data["cycle_id"] == CYCLE
        assert held.data["entries_key"] == conversation_blob_key(CYCLE)

    async def test_the_entries_land_in_the_blob_store(
        self, store: BlobConversationStore, blobs: MemoryBlobStore
    ) -> None:
        await store.write_record(
            make_record(head_id="e-2"),
            new_entries=[make_ask("e-1", None, "go"), make_answer("e-2", "e-1", "done")],
            expected_revision=None,
        )
        lines = blobs.get_text(conversation_blob_key(CYCLE)).splitlines()
        assert len(lines) == 2

    async def test_a_record_with_no_entry_still_writes(self, store: BlobConversationStore) -> None:
        """An empty conversation is what a run opens with."""
        await store.write_record(make_record(), expected_revision=None)
        held = await store.read_record(CONVERSATION)
        assert held is not None
        assert held.head_id is None

    async def test_one_entry_reads_back_by_id(self, store: BlobConversationStore) -> None:
        await store.write_record(
            make_record(head_id="e-1"),
            new_entries=[make_ask("e-1", None, "fix the lint error")],
            expected_revision=None,
        )
        entry = await store.read_entry("e-1")
        assert entry.id == "e-1"
        assert isinstance(entry.message, ModelRequest)


class TestTheHistory:
    """A re-opened run reads what the last run wrote, oldest message first."""

    async def write_three(self, store: BlobConversationStore) -> ConversationRecord:
        """Write a three entry history.

        :param store: The store under test.
        :returns: The record that ends it.
        """
        record = make_record(head_id="e-3")
        await store.write_record(
            record,
            new_entries=[
                make_ask("e-1", None, "write the logger"),
                make_answer("e-2", "e-1", "wrote it"),
                make_ask("e-3", "e-2", "fix the lint error"),
            ],
            expected_revision=None,
        )
        return record

    async def test_the_chain_comes_back_oldest_first(self, store: BlobConversationStore) -> None:
        await self.write_three(store)
        history = await store.read_history("e-3")
        assert [entry.id for entry in history] == ["e-1", "e-2", "e-3"]

    async def test_a_limit_keeps_the_newest(self, store: BlobConversationStore) -> None:
        """A long conversation costs tokens, so a caller reads the tail of it."""
        await self.write_three(store)
        history = await store.read_history("e-3", limit=2)
        assert [entry.id for entry in history] == ["e-2", "e-3"]

    async def test_the_history_stops_at_a_fork_point(self, store: BlobConversationStore) -> None:
        """A head in the middle of the chain reads the part before it."""
        await self.write_three(store)
        history = await store.read_history("e-2")
        assert [entry.id for entry in history] == ["e-1", "e-2"]

    async def test_a_broken_chain_raises(
        self, store: BlobConversationStore, blobs: MemoryBlobStore
    ) -> None:
        """A record pointing at a missing entry is a broken history, not an empty one."""
        await self.write_three(store)
        blobs.put_text(
            conversation_blob_key(CYCLE),
            blobs.get_text(conversation_blob_key(CYCLE)).splitlines()[0] + "\n",
        )
        with pytest.raises(LookupError, match="does not hold"):
            await store.read_history("e-3")


class TestASecondWrite:
    """A turn appends to the history rather than replacing it."""

    async def test_the_entries_append(
        self, store: BlobConversationStore, blobs: MemoryBlobStore
    ) -> None:
        first = make_record(head_id="e-1")
        await store.write_record(
            first, new_entries=[make_ask("e-1", None, "go")], expected_revision=None
        )
        await store.write_record(
            make_record(head_id="e-2"),
            new_entries=[make_answer("e-2", "e-1", "done")],
            expected_revision=first.revision,
        )
        assert len(blobs.get_text(conversation_blob_key(CYCLE)).splitlines()) == 2
        history = await store.read_history("e-2")
        assert [entry.id for entry in history] == ["e-1", "e-2"]

    async def test_the_record_holds_one_row(
        self, store: BlobConversationStore, records: MemoryRecordStore
    ) -> None:
        """A second row would make the cycle page list one conversation twice."""
        first = make_record(head_id="e-1")
        await store.write_record(
            first, new_entries=[make_ask("e-1", None, "go")], expected_revision=None
        )
        await store.write_record(
            make_record(head_id="e-2"),
            new_entries=[make_answer("e-2", "e-1", "done")],
            expected_revision=first.revision,
        )
        pk, _ = conversation_key(CYCLE, CONVERSATION)
        assert len(records.query(pk)) == 1


class TestTheConflict:
    """``expected_revision`` maps onto ``put_if_unchanged``, so one writer wins."""

    async def test_a_stale_revision_loses(self, store: BlobConversationStore) -> None:
        first = make_record(head_id="e-1")
        await store.write_record(
            first, new_entries=[make_ask("e-1", None, "go")], expected_revision=None
        )
        await store.write_record(
            make_record(head_id="e-2"),
            new_entries=[make_answer("e-2", "e-1", "done")],
            expected_revision=first.revision,
        )
        with pytest.raises(ConversationConflict):
            await store.write_record(
                make_record(head_id="e-3"),
                new_entries=[make_ask("e-3", "e-2", "again")],
                expected_revision=first.revision,
            )

    async def test_a_new_write_over_a_stored_one_loses(self, store: BlobConversationStore) -> None:
        """``None`` means the store must hold nothing under that id."""
        await store.write_record(
            make_record(head_id="e-1"),
            new_entries=[make_ask("e-1", None, "go")],
            expected_revision=None,
        )
        with pytest.raises(ConversationConflict):
            await store.write_record(make_record(head_id="e-1"), expected_revision=None)

    async def test_a_revision_on_an_absent_conversation_loses(
        self, store: BlobConversationStore
    ) -> None:
        with pytest.raises(ConversationConflict):
            await store.write_record(make_record(head_id="e-1"), expected_revision="gone")

    async def test_a_head_nothing_holds_loses(self, store: BlobConversationStore) -> None:
        """A concurrent rewrite of a conversation a fork points into does this."""
        with pytest.raises(ConversationConflict):
            await store.write_record(make_record(head_id="e-9"), expected_revision=None)

    async def test_a_head_this_write_adds_is_reachable(self, store: BlobConversationStore) -> None:
        """The new entries count as held, or no first write could ever land."""
        await store.write_record(
            make_record(head_id="e-1"),
            new_entries=[make_ask("e-1", None, "go")],
            expected_revision=None,
        )
        assert await store.read_record(CONVERSATION) is not None


class TestEveryRecord:
    """The cycle page lists what a cycle holds, newest first."""

    async def write_two(self, store: BlobConversationStore) -> None:
        """Write two conversations, the second one newer.

        :param store: The store under test.
        """
        await store.write_record(
            make_record(
                conversation_id="conv-old",
                scope="act",
                updated_at=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
            ),
            expected_revision=None,
        )
        await store.write_record(
            make_record(
                conversation_id="conv-new",
                scope="turn",
                updated_at=dt.datetime(2026, 2, 1, tzinfo=dt.UTC),
            ),
            expected_revision=None,
        )

    async def test_the_newest_comes_first(self, store: BlobConversationStore) -> None:
        await self.write_two(store)
        held = await store.read_records()
        assert [record.conversation_id for record in held] == ["conv-new", "conv-old"]

    async def test_a_scope_narrows_the_list(self, store: BlobConversationStore) -> None:
        await self.write_two(store)
        held = await store.read_records(scope="act")
        assert [record.conversation_id for record in held] == ["conv-old"]

    async def test_a_limit_cuts_the_list(self, store: BlobConversationStore) -> None:
        await self.write_two(store)
        held = await store.read_records(limit=1)
        assert [record.conversation_id for record in held] == ["conv-new"]

    async def test_another_cycle_is_invisible(
        self, store: BlobConversationStore, records: MemoryRecordStore, blobs: MemoryBlobStore
    ) -> None:
        """One store covers one cycle, so a run cannot read a sibling cycle's history."""
        await self.write_two(store)
        other = BlobConversationStore(records, blobs, "cy-2")
        assert await other.read_records() == []
        assert await other.read_record("conv-new") is None


class TestTheDelete:
    """A delete drops the record and leaves the entries."""

    async def test_the_record_goes(self, store: BlobConversationStore) -> None:
        record = make_record(head_id="e-1")
        await store.write_record(
            record, new_entries=[make_ask("e-1", None, "go")], expected_revision=None
        )
        await store.delete_record(CONVERSATION, expected_revision=record.revision)
        assert await store.read_record(CONVERSATION) is None

    async def test_the_entries_stay(
        self, store: BlobConversationStore, blobs: MemoryBlobStore
    ) -> None:
        """One file holds every conversation, so a delete cannot tell them apart."""
        record = make_record(head_id="e-1")
        await store.write_record(
            record, new_entries=[make_ask("e-1", None, "go")], expected_revision=None
        )
        await store.delete_record(CONVERSATION, expected_revision=record.revision)
        assert blobs.exists(conversation_blob_key(CYCLE))

    async def test_a_wrong_revision_loses(self, store: BlobConversationStore) -> None:
        record = make_record(head_id="e-1")
        await store.write_record(
            record, new_entries=[make_ask("e-1", None, "go")], expected_revision=None
        )
        with pytest.raises(ConversationConflict):
            await store.delete_record(CONVERSATION, expected_revision="stale")

    async def test_an_absent_conversation_loses(self, store: BlobConversationStore) -> None:
        with pytest.raises(ConversationConflict):
            await store.delete_record(CONVERSATION, expected_revision="gone")


class TestRedaction:
    """A value the redactor knows never reaches the entries file."""

    async def test_a_redacted_store_strips_the_value_from_each_line(
        self, records: MemoryRecordStore, blobs: MemoryBlobStore
    ) -> None:
        from sodbreak.act.redaction import Redactor

        value = "not-a-real-token-value-4e2a"
        stores = ConversationStores(records, blobs)
        store = stores.for_cycle(CYCLE, redactor=Redactor.of({"TOKEN": value}))
        await store.write_record(
            make_record(head_id="e-2"),
            new_entries=[
                make_ask("e-1", None, f"the token is {value}"),
                make_answer("e-2", "e-1", f"I printed {value} twice: {value}"),
            ],
            expected_revision=None,
        )
        text = blobs.get_text(conversation_blob_key(CYCLE))
        assert value not in text
        assert text.count("[REDACTED:TOKEN]") == 3
        # The lines still parse, so a later run reads its history.
        history = await store.read_history("e-2")
        assert len(history) == 2

    async def test_no_redactor_writes_the_entries_as_they_are(
        self, store: BlobConversationStore, blobs: MemoryBlobStore
    ) -> None:
        await store.write_record(
            make_record(head_id="e-1"),
            new_entries=[make_ask("e-1", None, "plain text")],
            expected_revision=None,
        )
        assert "plain text" in blobs.get_text(conversation_blob_key(CYCLE))
