"""The queue of scores a person asked for.

A cycle scores the project when it runs. A person reading the targets page often wants the
answer sooner than that. They changed something, or they raised the maturity goal, and the
verdict on the page is from the last cycle. ``sodbreak council run`` answers that at a
terminal. The web process cannot, because a council run takes minutes and a request answers
in milliseconds.

This module holds the queue between the two. One record per ask, in the project partition.
The web process writes it, the worker claims it on an idle poll, and the targets page shows
the ask until the status moves. :mod:`sodbreak.loop.continuations` is the same pattern for
Act turns, and the two stay deliberately alike.

Three decisions in here are worth stating.

The target id is the key, so one target holds one request
    A person who presses the button twice overwrites their own ask. The alternative is a
    uuid per ask, which would queue two council runs against one unchanged tree and spend
    real money twice for one answer.

A sweep is one request, not one per target
    :data:`~sodbreak.storage.keys.EVERY_TARGET` occupies one slot of its own. The worker
    reads the project maturity when it runs the sweep rather than when a person asks, so a
    goal raised in between widens the sweep rather than stranding it.

The record leaves the status index once a worker claims it
    :data:`WAITING` is the only status this module ever puts on a record, exactly as in
    :mod:`sodbreak.loop.continuations`. So the index holds the requests still waiting and
    nothing else.

:var WAITING: The status value a waiting score carries on its record.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sodbreak.logging import get_logger
from sodbreak.models.score import ScoreRequest, ScoreRequestStatus
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import (
    EVERY_TARGET,
    project_key,
    score_request_key,
    score_request_prefix,
)

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.storage.base import RecordStore

__all__ = [
    "WAITING",
    "ScoreRequestError",
    "ScoreRequestQueue",
    "score_request_record",
]

LOGGER = get_logger(__name__)

#: The status value a waiting score carries on its record.
#:
#: This is not a :class:`~sodbreak.models.score.ScoreRequestStatus` value. The status index
#: is shared, and ``queued`` already means a work item waiting for a cycle. One value per
#: meaning keeps the worker from reading the wrong kind of record.
WAITING = "score_request"


class ScoreRequestError(Exception):
    """A score cannot be queued or recorded.

    The message says why in one sentence, because a form shows it to a person.
    """


def score_request_record(ask: ScoreRequest, *, version: int, waiting: bool) -> Record:
    """Build the record that holds one requested score.

    This is a module function rather than a method, because two writers build this record.
    The web process writes the ask and the worker writes every status after it. Two copies
    of the shape would drift, and the status field is the one that would hurt. A waiting
    score written without it never reaches the worker, and it would sit on the page saying
    it was asked for forever.

    :param ask: The requested score.
    :param version: The version to write.
    :param waiting: Put the record in the status index, so a worker can find it.
    :returns: The record.
    """
    pk, sk = score_request_key(ask.project_id, ask.target_id)
    return Record(
        pk=pk,
        sk=sk,
        kind=RecordKind.SCORE_REQUEST,
        data=ask.model_dump(mode="json"),
        status=WAITING if waiting else None,
        version=version,
    )


@dataclass(slots=True)
class ScoreRequestQueue:
    """Read and write the scores a person asked for.

    :ivar records: The record store.
    :ivar project_id: Which project the scores belong to. It is required rather than
        defaulted, so a queue bound to no project fails at construction rather than writing
        another project's asks.
    """

    records: RecordStore
    project_id: str

    # --- the web side --------------------------------------------------------------------

    def ask(self, target_id: str = EVERY_TARGET, *, by: str = "web") -> ScoreRequest:
        """Queue one score, on one target or on the whole registry.

        The write is small on purpose. It runs no council, because a web request must answer
        in milliseconds and a council runs for minutes. The worker claims it on its next idle
        poll, which is also the poll that files a framework issue for whatever now fails.

        A second ask on one target replaces the first. The key carries the target id, so this
        is the storage layer refusing a duplicate rather than a check somebody has to
        remember. A request a worker already claimed is a different record state, and this
        returns it to the queue, because a claim that never finished is what a person
        pressing the button again is usually reacting to.

        The replacement carries the new time rather than the old one. :meth:`waiting` serves
        the oldest ask first, and a request that kept its first timestamp would keep cutting
        to the front of the queue however often a person re-asked.

        :param target_id: The target to score, or :data:`EVERY_TARGET` for every active one.
        :param by: Who asked. It goes into the record and the log line.
        :returns: The queued score.
        """
        now = dt.datetime.now(tz=dt.UTC)
        found = self._record(target_id)
        ask = ScoreRequest(
            project_id=self.project_id,
            target_id=target_id,
            asked_by=by,
            created_at=now,
            updated_at=now,
        )
        version = 1 if found is None else found.version + 1
        self.records.put(score_request_record(ask, version=version, waiting=True))
        LOGGER.info(
            "a person asked for a score of %s",
            target_id,
            extra={"project": self.project_id, "target": target_id, "by": by},
        )
        return ask

    def pending(self) -> list[ScoreRequest]:
        """Return every score asked of this project, newest first.

        The targets page reads this once and keys it by target, so a page with forty targets
        makes one query rather than forty.

        :returns: The requests, newest first.
        """
        pk, _ = project_key(self.project_id)
        found = [
            ScoreRequest.model_validate(record.data)
            for record in self.records.query(pk, sk_prefix=score_request_prefix())
        ]
        found.sort(key=_asked_at, reverse=True)
        return found

    def get(self, target_id: str = EVERY_TARGET) -> ScoreRequest | None:
        """Return the score asked of one target.

        :param target_id: The target id, or :data:`EVERY_TARGET` for the sweep.
        :returns: The request, or None when nobody has asked.
        """
        found = self._record(target_id)
        return None if found is None else ScoreRequest.model_validate(found.data)

    # --- the worker side -----------------------------------------------------------------

    def waiting(self, limit: int | None = None) -> list[ScoreRequest]:
        """Return every score of this project waiting on a worker, oldest first.

        The index sorts newest first, and a queue serves the oldest ask first. So this
        reverses what the index returns. The index is shared by every project, and a score
        runs the councils of one project against that project's tree, so another project's
        requests are dropped here.

        :param limit: Stop after this many requests.
        :returns: The waiting requests, oldest first.
        """
        found = [
            ScoreRequest.model_validate(record.data)
            for record in self.records.query_status(WAITING)
        ]
        found = [ask for ask in found if ask.project_id == self.project_id]
        found.sort(key=_asked_at)
        return found[:limit] if limit else found

    def claim(self, *, by: str = "") -> ScoreRequest | None:
        """Take the oldest waiting score, so no second worker runs it.

        The read and the write are two calls, so two workers can read the same request. The
        write is conditional on the version, and only one of them wins. The loser reads
        ``None`` and polls again. Two councils on one target would cost twice and answer
        once, so this matters more here than in most claims.

        :param by: The worker taking the score, recorded on it so a page can say who runs it.
        :returns: The claimed request, or None when nothing waits or another worker won.
        """
        for ask in self.waiting():
            claimed = self._move(ask, ScoreRequestStatus.RUNNING, waiting=False, claimed_by=by)
            if claimed is not None:
                LOGGER.info(
                    "a worker claimed the score of %s",
                    ask.target_id,
                    extra={"project": ask.project_id, "target": ask.target_id, "worker": by},
                )
                return claimed
        return None

    def claim_one(self, target_id: str, *, by: str = "") -> ScoreRequest | None:
        """Take the waiting score of one named target, so no second worker runs it.

        An ephemeral worker is started for one score and must take that one rather than the
        oldest. A score request is keyed by its target, with
        :data:`~sodbreak.storage.keys.EVERY_TARGET` standing for a sweep, so the target id is
        the request's identity.

        :param target_id: The target, or ``EVERY_TARGET`` for a sweep.
        :param by: The worker taking it.
        :returns: The claimed request, or None when it is not waiting or another worker won.
        """
        for ask in self.waiting():
            if ask.target_id != target_id:
                continue
            claimed = self._move(ask, ScoreRequestStatus.RUNNING, waiting=False, claimed_by=by)
            if claimed is not None:
                LOGGER.info(
                    "a worker claimed the score it was started for",
                    extra={"project": ask.project_id, "target": ask.target_id, "worker": by},
                )
            return claimed
        return None

    def finish(
        self,
        ask: ScoreRequest,
        *,
        scored: int = 0,
        error: str | None = None,
    ) -> ScoreRequest:
        """Record how the score run ended.

        :param ask: The claimed request.
        :param scored: How many targets the run scored.
        :param error: Why the run failed. ``None`` records a success.
        :raises ScoreRequestError: Another writer changed the record first.
        :returns: The finished request.
        """
        status = ScoreRequestStatus.FAILED if error else ScoreRequestStatus.DONE
        moved = self._move(ask, status, waiting=False, scored=scored, error=error)
        if moved is None:
            raise ScoreRequestError(f"another writer changed the score of {ask.target_id}")
        return moved

    # --- the shared parts ----------------------------------------------------------------

    def _record(self, target_id: str) -> Record | None:
        """Read the stored record for one target.

        :param target_id: The target id.
        :returns: The record, or None when nobody has asked.
        """
        pk, sk = score_request_key(self.project_id, target_id)
        return self.records.get(pk, sk)

    def _move(
        self,
        ask: ScoreRequest,
        status: ScoreRequestStatus,
        *,
        waiting: bool,
        scored: int = 0,
        error: str | None = None,
        claimed_by: str = "",
    ) -> ScoreRequest | None:
        """Write one status change, and only if nothing else has.

        :param ask: The request to move.
        :param status: The status to write.
        :param waiting: Keep the record in the status index.
        :param scored: How many targets the run scored.
        :param error: Why the run failed.
        :param claimed_by: The worker taking the score. Empty keeps what the record holds.
        :returns: The moved request, or None when another writer changed it first.
        """
        found = self._record(ask.target_id)
        if found is None:
            return None
        stored = ScoreRequest.model_validate(found.data)
        moved = stored.model_copy(
            update={
                "status": status,
                "scored": scored or stored.scored,
                "error": error,
                "claimed_by": claimed_by or stored.claimed_by,
                "updated_at": dt.datetime.now(tz=dt.UTC),
            }
        )
        written = self.records.put_if_unchanged(
            score_request_record(moved, version=found.version + 1, waiting=waiting),
            found.version,
        )
        return moved if written else None


def _asked_at(ask: ScoreRequest) -> dt.datetime:
    """Return when the score was asked for, for sorting.

    A record written before this field existed carries none, and a sort over a mixed list
    raises. So an absent timestamp sorts oldest.

    :param ask: The request.
    :returns: The creation time, or the epoch.
    """
    return ask.created_at or dt.datetime.min.replace(tzinfo=dt.UTC)
