"""Keep an Act conversation, so a person can re-open a run and tell it what to fix.

An Act run used to be a dead end. :class:`~sodbreak.act.protocol.ActRequest` carried no
message history and no conversation id, so a resumed cycle ran Act from zero. The agent then
repeated its own work and asked the same approval again.

:class:`BlobConversationStore` closes that. It implements
:class:`pydantic_ai.conversation_store.ConversationStore` over the two stores sodbreak
already runs, so `agent.run(conversation=...)` loads a history and `store.save(result)`
appends the messages the run added.

The split follows the rule the whole project follows. The record store holds small items,
and the blob store holds the log.

=========================== ======================================================
Piece                       Where it goes
=========================== ======================================================
One ``ConversationRecord``  ``CYCLE#<cycle_id>`` / ``CONVERSATION#<conversation_id>``
Every ``ConversationEntry`` ``conversations/<cycle_id>/entries.jsonl``
=========================== ======================================================

One entries file holds every conversation in one cycle. That is not the per conversation
file an earlier draft proposed, and the reason is in the contract.
:meth:`~pydantic_ai.conversation_store.ConversationStore.read_entry` and
:meth:`~pydantic_ai.conversation_store.ConversationStore.read_history` take an entry id and
no conversation id. A per conversation file would force a scan of every file in the cycle to
find one entry. A per cycle file costs one read instead, and a cycle holds few
conversations.

The file is machine readable rather than human readable, and the manual run writes its own
``ActEvent`` transcript beside the Act transcript. So nothing is lost by keying the entries
per cycle.

Four behaviors need stating, because the contract asks a backend to document them.

A write appends the entries first, then the record
    An orphan entry is harmless. The next save overwrites nothing and no reader reaches it.
    A record pointing at a missing entry is a broken history, which
    :meth:`~pydantic_ai.conversation_store.ConversationStore.read_history` reports as a
    ``LookupError``.

``expected_revision`` maps onto ``put_if_unchanged``
    :meth:`~sodbreak.storage.base.RecordStore.put_if_unchanged` is the compare-and-set the
    lease claim already uses. The stored ``revision`` is checked first, and the record
    ``version`` guards the write itself, so two writers cannot both win.

A delete leaves the entries
    One file holds every conversation in a cycle, so a delete cannot tell this
    conversation's entries from a sibling's. ``MongoConversationStore`` documents the same
    behavior for the same reason.

``update`` is not supported
    :meth:`~pydantic_ai.conversation_store.ConversationStore.write_details` is optional, and
    this store does not implement it. sodbreak never titles a conversation, and a stored
    title would be one more thing a save has to preserve.

The store methods are async and both sodbreak stores are sync. The sync call runs directly
inside the async method rather than in a thread. The worker and the web process both already
block on IO, and a thread per read would buy nothing.

:var ENTRY_ADAPTER: Serializes one :class:`~pydantic_ai.conversation_store.ConversationEntry`.
:var RECORD_ADAPTER: Serializes one :class:`~pydantic_ai.conversation_store.ConversationRecord`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import TypeAdapter
from pydantic_ai.conversation_store import (
    ConversationConflict,
    ConversationEntry,
    ConversationRecord,
    ConversationStore,
)

from sodbreak.logging import get_logger
from sodbreak.storage.base import BlobNotFoundError, Record, RecordKind
from sodbreak.storage.keys import conversation_blob_key, conversation_key, conversation_prefix

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Sequence

    from sodbreak.act.redaction import Redactor
    from sodbreak.storage.base import BlobStore, RecordStore

__all__ = [
    "ENTRY_ADAPTER",
    "RECORD_ADAPTER",
    "BlobConversationStore",
    "ConversationStores",
]

LOGGER = get_logger(__name__)

#: Serializes one entry. A dataclass holding a ``ModelMessage`` union round trips through a
#: plain adapter, so no hand written codec is needed.
ENTRY_ADAPTER: TypeAdapter[ConversationEntry] = TypeAdapter(ConversationEntry)

#: Serializes one record. The ``title`` and ``metadata`` fields go in with the rest, because
#: this store does not implement ``write_details`` and so never has to preserve them.
RECORD_ADAPTER: TypeAdapter[ConversationRecord] = TypeAdapter(ConversationRecord)


class ConversationStores:
    """Build one store per cycle, from the two stores a process already holds.

    :class:`BlobConversationStore` covers one cycle, because the contract passes no cycle
    id. One executor serves many cycles. So the executor takes this factory rather than a
    store, and it asks for the store it needs at the start of each run.

    :param records: Where the records go.
    :param blobs: Where the entries go.
    """

    def __init__(self, records: RecordStore, blobs: BlobStore) -> None:
        """Hold the two stores.

        :param records: Where the records go.
        :param blobs: Where the entries go.
        """
        self._records = records
        self._blobs = blobs

    def for_cycle(
        self, cycle_id: str, *, redactor: Redactor | None = None
    ) -> BlobConversationStore:
        """Return the store that covers one cycle.

        :param cycle_id: The cycle.
        :param redactor: What to strip from every entry before it is written. The executor
            passes the one it built from the project's sandbox secrets. ``None`` writes the
            entries as they are.
        :returns: The store.
        """
        return BlobConversationStore(self._records, self._blobs, cycle_id, redactor=redactor)


class BlobConversationStore(ConversationStore):
    """An Act conversation, kept in the record store and the blob store.

    One instance covers one cycle. The contract passes a conversation id and an entry id but
    never a cycle id, so the cycle has to come from the store rather than from the call.

    :param records: Where the records go.
    :param blobs: Where the entries go.
    :param cycle_id: The cycle every conversation in this store belongs to.
    :param redactor: What to strip from every entry before it is written. See
        :mod:`sodbreak.act.redaction`.
    """

    def __init__(
        self,
        records: RecordStore,
        blobs: BlobStore,
        cycle_id: str,
        *,
        redactor: Redactor | None = None,
    ) -> None:
        """Hold the two stores and the cycle.

        :param records: Where the records go.
        :param blobs: Where the entries go.
        :param cycle_id: The cycle every conversation in this store belongs to.
        :param redactor: What to strip from every entry before it is written.
        """
        self._records = records
        self._blobs = blobs
        self._cycle_id = cycle_id
        self._redactor = redactor

    @property
    def cycle_id(self) -> str:
        """Return the cycle this store covers.

        :returns: The cycle id.
        """
        return self._cycle_id

    @property
    def entries_key(self) -> str:
        """Return the blob key of the entries file.

        :returns: The object key.
        """
        return conversation_blob_key(self._cycle_id)

    def _stored(self, conversation_id: str) -> tuple[Record, ConversationRecord] | None:
        """Read one stored record, both halves of it.

        The sodbreak record carries the ``version`` a compare-and-set needs. The pydantic-ai
        record carries the ``revision`` the contract checks. A caller that writes needs both.

        :param conversation_id: The conversation to read.
        :returns: The sodbreak record and the decoded conversation record, or ``None`` when
            the store holds neither.
        """
        pk, sk = conversation_key(self._cycle_id, conversation_id)
        held = self._records.get(pk, sk)
        if held is None:
            return None
        return held, RECORD_ADAPTER.validate_python(held.data["record"])

    def _entries(self) -> dict[str, ConversationEntry]:
        """Read every entry this cycle holds, keyed by id.

        One read covers the whole file. A later line wins over an earlier one with the same
        id, which cannot happen through :meth:`write_record` and costs nothing to allow.

        :returns: The entries. Empty when nothing has been written yet.
        """
        try:
            text = self._blobs.get_text(self.entries_key)
        except BlobNotFoundError:
            return {}
        entries: dict[str, ConversationEntry] = {}
        for line in text.splitlines():
            if not line.strip():
                continue
            entry = ENTRY_ADAPTER.validate_json(line)
            entries[entry.id] = entry
        return entries

    def _head_exists(self, head_id: str | None, new_entries: Sequence[ConversationEntry]) -> bool:
        """Report whether a record's head entry is reachable.

        A head that nothing holds is a broken history, which the contract asks a backend to
        refuse. A concurrent delete or rewrite of a conversation a fork points into does
        this.

        :param head_id: The record's head entry, or ``None`` for an empty history.
        :param new_entries: The entries this write adds, which count as held.
        :returns: True when the head is reachable or absent.
        """
        if head_id is None or any(entry.id == head_id for entry in new_entries):
            return True
        return head_id in self._entries()

    async def read_record(self, conversation_id: str) -> ConversationRecord | None:
        """Read one conversation record.

        :param conversation_id: The conversation to read.
        :returns: The record, or ``None`` when this cycle holds no such conversation.
        """
        stored = self._stored(conversation_id)
        return None if stored is None else stored[1]

    async def read_records(
        self, *, scope: str | None = None, limit: int | None = None
    ) -> Sequence[ConversationRecord]:
        """Read every conversation record in this cycle, newest first.

        :param scope: Return only the records saved with this scope. ``None`` returns every
            record.
        :param limit: Return at most this many.
        :returns: The records, newest ``updated_at`` first.
        """
        pk, _ = conversation_key(self._cycle_id, "")
        held = self._records.query(pk, sk_prefix=conversation_prefix())
        records = [RECORD_ADAPTER.validate_python(item.data["record"]) for item in held]
        if scope is not None:
            records = [record for record in records if record.scope == scope]
        records.sort(key=lambda record: record.updated_at, reverse=True)
        return records if limit is None else records[:limit]

    async def write_record(
        self,
        record: ConversationRecord,
        *,
        new_entries: Sequence[ConversationEntry] = (),
        expected_revision: str | None,
    ) -> None:
        """Store one record and the entries its history adds.

        :param record: The record to store.
        :param new_entries: The new entries, in order, each after the one it points at.
        :param expected_revision: The revision the stored record must carry, or ``None`` to
            require that this cycle holds no such conversation.
        :raises ConversationConflict: Another writer saved or deleted the conversation since
            it was read, or ``record.head_id`` names an entry nothing holds.
        """
        stored = self._stored(record.conversation_id)
        held_revision = None if stored is None else stored[1].revision
        if held_revision != expected_revision:
            raise ConversationConflict(record.conversation_id)
        if not self._head_exists(record.head_id, new_entries):
            raise ConversationConflict(record.conversation_id)
        if new_entries:
            # The redaction runs on the serialized line rather than on the entry, because a
            # message carries its text in several part types and one string replace covers
            # them all. A redacted line still parses, because a secret value never spans a
            # JSON delimiter.
            lines = [ENTRY_ADAPTER.dump_json(entry).decode() for entry in new_entries]
            if self._redactor is not None:
                lines = [self._redactor.text(line) for line in lines]
            self._blobs.append_lines(self.entries_key, lines)
        pk, sk = conversation_key(self._cycle_id, record.conversation_id)
        payload: dict[str, Any] = {
            "cycle_id": self._cycle_id,
            "conversation_id": record.conversation_id,
            "entries_key": self.entries_key,
            "record": RECORD_ADAPTER.dump_python(record, mode="json"),
        }
        if stored is None:
            item = Record(pk=pk, sk=sk, kind=RecordKind.CONVERSATION, data=payload)
            expected_version: int | None = None
        else:
            item = stored[0].bumped(data=payload)
            expected_version = stored[0].version
        if not self._records.put_if_unchanged(item, expected_version):
            raise ConversationConflict(record.conversation_id)

    async def delete_record(self, conversation_id: str, *, expected_revision: str) -> None:
        """Delete one conversation record, leaving its entries.

        One entries file holds every conversation in the cycle, so a delete cannot tell this
        conversation's entries from a sibling's. The entries stay.

        :param conversation_id: The conversation to delete.
        :param expected_revision: The revision the stored record must carry.
        :raises ConversationConflict: Nothing is stored under that revision.
        """
        stored = self._stored(conversation_id)
        if stored is None or stored[1].revision != expected_revision:
            raise ConversationConflict(conversation_id)
        pk, sk = conversation_key(self._cycle_id, conversation_id)
        self._records.delete(pk, sk)

    async def read_entry(self, entry_id: str) -> ConversationEntry:
        """Read one entry.

        :meth:`read_history` is the path a run takes, and it reads the file once. This
        method exists because the contract asks for it, and it reads the same file.

        :param entry_id: The entry to read.
        :raises LookupError: This cycle holds no entry under that id.
        :returns: The entry.
        """
        entries = self._entries()
        if entry_id not in entries:
            raise LookupError(
                f"the entries file for cycle {self._cycle_id!r} holds no entry {entry_id!r}"
            )
        return entries[entry_id]

    async def read_history(
        self, head_id: str | None, *, limit: int | None = None
    ) -> list[ConversationEntry]:
        """Read the history that ends at one entry.

        The base class walks the chain with one :meth:`read_entry` call per entry. This
        override reads the file once and walks the chain in memory, so a long conversation
        costs one read rather than one read per message.

        :param head_id: The newest entry, or ``None`` for an empty history.
        :param limit: Read only the last this many entries.
        :raises LookupError: The chain reaches an entry nothing holds.
        :returns: The entries, oldest first.
        """
        if head_id is None:
            return []
        entries = self._entries()
        history: list[ConversationEntry] = []
        entry_id: str | None = head_id
        while entry_id is not None and (limit is None or len(history) < limit):
            entry = entries.get(entry_id)
            if entry is None:
                raise LookupError(
                    f"the history ending in entry {head_id!r} reaches entry {entry_id!r}, "
                    f"which the entries file for cycle {self._cycle_id!r} does not hold"
                )
            history.append(entry)
            entry_id = entry.parent_id
        history.reverse()
        return history
