"""The queue of Act turns a person asked for.

A person converses with a run by telling it what to do next. ``sodbreak cycle say`` runs
that turn in process, which suits an operator at a terminal. The web process cannot. A turn
runs an agent for minutes and a request answers in milliseconds, so the web process writes
the ask and a worker runs it.

This module holds the queue between the two. One record per ask, in the cycle partition.
The web process writes it, the worker claims it, and the cycle page polls until the status
moves.

Three decisions in here are worth stating.

The record leaves the status index once a worker claims it
    :data:`WAITING` is the only status this module ever puts on a record. A claimed turn
    carries none, so the index holds exactly the turns still waiting. The worker then reads
    one small list rather than filtering every queued work item out of a large one.

One cycle holds one waiting turn
    :meth:`ContinuationQueue.ask` refuses a second ask while one waits. A person who
    presses the button twice would otherwise queue two turns on one conversation, and the
    second one would run against a history the first one changed.

The claim is a conditional write
    Two workers poll the same index. :meth:`ContinuationQueue.claim` writes with
    ``put_if_unchanged``, so the loser reads ``None`` and polls again rather than running
    the same turn twice.

:var WAITING: The status value a waiting turn carries on its record.
:var MAX_MESSAGE: How long an instruction may be.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sodbreak.logging import get_logger
from sodbreak.models.cycle import AskKind, Continuation, ContinuationStatus
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import continuation_key, continuation_prefix, cycle_key

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Callable

    from sodbreak.storage.base import RecordStore

__all__ = [
    "MAX_MESSAGE",
    "WAITING",
    "ContinuationError",
    "ContinuationQueue",
    "continuation_record",
]

LOGGER = get_logger(__name__)

#: The status value a waiting turn carries on its record.
#:
#: This is not a :class:`~sodbreak.models.cycle.ContinuationStatus` value. The status index
#: is shared, and ``queued`` already means a work item waiting for a cycle. One value per
#: meaning keeps the worker from reading the wrong kind of record.
WAITING = "continuation"

#: How long an instruction may be.
#:
#: The instruction replaces the built Act prompt, so a long one costs tokens on every
#: request of the turn. This bound is generous for a sentence and refuses a pasted log.
MAX_MESSAGE = 4000


class ContinuationError(Exception):
    """A turn cannot be queued or claimed.

    The message says why in one sentence, because a form shows it to a person.
    """


def continuation_record(ask: Continuation, *, version: int, waiting: bool) -> Record:
    """Build the record that holds one requested turn.

    This is a module function rather than a method, because two writers build this record.
    The web process writes the ask and the worker writes every status after it. Two copies
    of the shape would drift, and the status field is the one that would hurt. A waiting
    turn written without it never reaches the worker, and it would sit in the table looking
    queued forever.

    :param ask: The requested turn.
    :param version: The version to write.
    :param waiting: Put the record in the status index, so a worker can find it.
    :returns: The record.
    """
    pk, sk = continuation_key(ask.cycle_id, ask.id)
    return Record(
        pk=pk,
        sk=sk,
        kind=RecordKind.CONTINUATION,
        data=ask.model_dump(mode="json"),
        status=WAITING if waiting else None,
        version=version,
    )


@dataclass(slots=True)
class ContinuationQueue:
    """Read and write the turns a person asked for.

    :ivar records: The record store.
    :ivar project_id: The project whose turns the worker side reads. ``None`` reads every
        project, which the platform queue page wants. A worker names its project, because the
        status index is shared and a turn on another project's cycle would be run against the
        wrong worktree, model table, and credentials.
    """

    records: RecordStore
    project_id: str | None = None

    # --- the web side --------------------------------------------------------------------

    def ask(
        self,
        cycle_id: str,
        message: str,
        *,
        by: str = "web",
        kind: AskKind = AskKind.TURN,
    ) -> Continuation:
        """Queue one ask on one cycle.

        The write is small on purpose. It starts no cycle, because a web request must
        answer in milliseconds and a turn runs for minutes. The worker claims it on its
        next poll.

        :param cycle_id: The cycle to continue.
        :param message: What to tell the run.
        :param by: Who asked. It goes into the record and the log line.
        :param kind: What the person asked for. See :class:`~sodbreak.models.cycle.AskKind`.
        :raises ContinuationError: The message is blank or too long, the store holds no
            such cycle, or an ask already waits on it.
        :returns: The queued ask.
        """
        text = message.strip()
        if not text:
            raise ContinuationError("an ask needs a message saying what to do")
        if len(text) > MAX_MESSAGE:
            raise ContinuationError(f"a message over {MAX_MESSAGE} characters is refused")
        pk, sk = cycle_key(cycle_id)
        cycle = self.records.get(pk, sk)
        if cycle is None:
            raise ContinuationError(f"no cycle exists for {cycle_id}")
        if self.waiting_for(cycle_id) is not None:
            raise ContinuationError(f"an ask already waits on {cycle_id}. Wait for it to run")
        now = dt.datetime.now(tz=dt.UTC)
        ask = Continuation(
            id=uuid.uuid4().hex[:12],
            cycle_id=cycle_id,
            project_id=str(cycle.data.get("project_id") or ""),
            kind=kind,
            message=text,
            asked_by=by,
            created_at=now,
            updated_at=now,
        )
        self.records.put(continuation_record(ask, version=1, waiting=True))
        LOGGER.info(
            "a person asked cycle %s for a %s",
            cycle_id,
            kind,
            extra={"cycle": cycle_id, "continuation": ask.id, "by": by, "kind": str(kind)},
        )
        return ask

    def for_cycle(self, cycle_id: str, *, limit: int | None = None) -> list[Continuation]:
        """Return every turn asked of one cycle, newest first.

        The cycle page lists these beside the stages, so a person reads what they asked for
        and what came of it.

        :param cycle_id: The cycle id.
        :param limit: Stop after this many turns.
        :returns: The turns, newest first.
        """
        pk, _ = cycle_key(cycle_id)
        found = [
            Continuation.model_validate(record.data)
            for record in self.records.query(pk, sk_prefix=continuation_prefix())
        ]
        found.sort(key=_asked_at, reverse=True)
        return found[:limit] if limit else found

    def waiting_for(self, cycle_id: str) -> Continuation | None:
        """Return the turn one cycle still waits on.

        :param cycle_id: The cycle id.
        :returns: The waiting turn, or None when none waits.
        """
        return next((one for one in self.for_cycle(cycle_id) if one.is_waiting()), None)

    # --- the worker side -----------------------------------------------------------------

    def waiting(self, limit: int | None = None) -> list[Continuation]:
        """Return every turn waiting on a worker, oldest first.

        The index sorts newest first, and a queue serves the oldest ask first. So this
        reverses what the index returns. A queue bound to a project keeps that project's
        turns alone. A turn an older build wrote without a project is kept too, because the
        alternative strands it in the index forever.

        :param limit: Stop after this many turns, after the project filter applies.
        :returns: The waiting turns, oldest first.
        """
        found = [
            Continuation.model_validate(record.data)
            for record in self.records.query_status(WAITING)
        ]
        if self.project_id is not None:
            found = [ask for ask in found if ask.project_id in ("", self.project_id)]
        found.sort(key=_asked_at)
        return found[:limit] if limit else found

    def claim(
        self,
        accept: Callable[[Continuation], bool] | None = None,
        *,
        by: str = "",
    ) -> Continuation | None:
        """Take the oldest waiting turn, so no second worker runs it.

        The read and the write are two calls, so two workers can read the same turn. The
        write is conditional on the version, and only one of them wins. The loser reads
        ``None`` and polls again.

        ``accept`` exists for the worktree. A turn and a cycle work in one worktree, so a
        worker must not start a turn on a cycle another worker still runs. A refused turn
        stays queued and reaches the next poll, which is why the check happens here rather
        than after the claim.

        :param accept: Return False to leave one turn queued and read the next.
        :param by: The worker taking the turn, recorded on it so a page can say who runs it.
        :returns: The claimed turn, or None when nothing waits, every waiting turn is
            refused, or another worker won.
        """
        for ask in self.waiting():
            if accept is not None and not accept(ask):
                continue
            claimed = self._move(ask, ContinuationStatus.RUNNING, waiting=False, claimed_by=by)
            if claimed is not None:
                LOGGER.info(
                    "a worker claimed a turn on cycle %s",
                    ask.cycle_id,
                    extra={"cycle": ask.cycle_id, "continuation": ask.id, "worker": by},
                )
                return claimed
        return None

    def claim_one(
        self,
        ask_id: str,
        *,
        by: str = "",
        accept: Callable[[Continuation], bool] | None = None,
    ) -> Continuation | None:
        """Take one named waiting ask, so no second worker runs it.

        An ephemeral worker is started for one ask and must take that one rather than the
        oldest. The write is the same conditional move :meth:`claim` makes, so two Jobs
        started for one ask leave one of them with ``None``.

        :param ask_id: The ask to take.
        :param by: The worker taking it.
        :param accept: Return False to leave it queued, for the worktree rule.
        :returns: The claimed ask, or None when it is not waiting, is refused, or another
            worker won.
        """
        for ask in self.waiting():
            if ask.id != ask_id:
                continue
            if accept is not None and not accept(ask):
                return None
            claimed = self._move(ask, ContinuationStatus.RUNNING, waiting=False, claimed_by=by)
            if claimed is not None:
                LOGGER.info(
                    "a worker claimed the ask it was started for",
                    extra={"cycle": ask.cycle_id, "continuation": ask.id, "worker": by},
                )
            return claimed
        return None

    def finish(
        self,
        ask: Continuation,
        *,
        turn: int = 0,
        error: str | None = None,
        result_key: str = "",
        filed: list[str] | None = None,
        result_text: str = "",
    ) -> Continuation:
        """Record how the ask ended.

        :param ask: The claimed ask.
        :param turn: Which turn number the Act stage ran. An errand ask ran none.
        :param error: Why the run failed. ``None`` records a success.
        :param result_key: The blob key of the report a report ask wrote.
        :param filed: The Jira issues a tickets ask filed.
        :param result_text: What an errand ask concluded.
        :raises ContinuationError: Another writer changed the record first.
        :returns: The finished ask.
        """
        status = ContinuationStatus.FAILED if error else ContinuationStatus.DONE
        moved = self._move(
            ask,
            status,
            waiting=False,
            turn=turn,
            error=error,
            result_key=result_key,
            filed=filed,
            result_text=result_text,
        )
        if moved is None:
            raise ContinuationError(f"another writer changed the ask on {ask.cycle_id}")
        return moved

    def _move(
        self,
        ask: Continuation,
        status: ContinuationStatus,
        *,
        waiting: bool,
        turn: int = 0,
        error: str | None = None,
        claimed_by: str = "",
        result_key: str = "",
        filed: list[str] | None = None,
        result_text: str = "",
    ) -> Continuation | None:
        """Write one status change, and only if nothing else has.

        :param ask: The ask to move.
        :param status: The status to write.
        :param waiting: Keep the record in the status index.
        :param turn: Which turn number the Act stage ran.
        :param error: Why the run failed.
        :param claimed_by: The worker taking the ask. Empty keeps what the record holds.
        :param result_key: The blob key of the report a report ask wrote. Empty keeps what
            the record holds.
        :param filed: The Jira issues a tickets ask filed. ``None`` keeps what the record
            holds.
        :param result_text: What an errand ask concluded. Empty keeps what the record holds.
        :returns: The moved ask, or None when another writer changed it first.
        """
        pk, sk = continuation_key(ask.cycle_id, ask.id)
        found = self.records.get(pk, sk)
        if found is None:
            return None
        stored = Continuation.model_validate(found.data)
        moved = stored.model_copy(
            update={
                "status": status,
                "turn": turn or stored.turn,
                "error": error,
                "claimed_by": claimed_by or stored.claimed_by,
                "result_key": result_key or stored.result_key,
                "filed_issue_keys": list(filed) if filed is not None else stored.filed_issue_keys,
                "result_text": result_text or stored.result_text,
                "updated_at": dt.datetime.now(tz=dt.UTC),
            }
        )
        written = self.records.put_if_unchanged(
            continuation_record(moved, version=found.version + 1, waiting=waiting),
            found.version,
        )
        return moved if written else None


def _asked_at(ask: Continuation) -> dt.datetime:
    """Return when the turn was asked for, for sorting.

    A record written before this field existed carries none, and a sort over a mixed list
    raises. So an absent timestamp sorts oldest.

    :param ask: The turn.
    :returns: The creation time, or the epoch.
    """
    return ask.created_at or dt.datetime.min.replace(tzinfo=dt.UTC)
