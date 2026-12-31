"""The rejections a person wrote on one issue, as the loop reads them.

A person rejects what a successful cycle delivered on the work page or the cycle page. The
web writer records a :class:`~sodbreak.models.project.Rejection` in the work partition,
resets the branch, and returns the item to the queue. The next cycle on the issue reads
every rejection in two places. The Plan stage renders them into the planning prompt, so
the council plans around what went wrong, and the Act stage renders them into the Act
prompt, so the agent reads the same words. This module is the read side both stages share,
and the record builder the writer uses, so the shape lives once.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sodbreak.models.project import Rejection, rejection_lines
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import rejection_key, rejection_prefix, work_key

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.storage.base import RecordStore

__all__ = ["rejection_history", "rejection_record", "rejections_for"]


def rejection_record(rejection: Rejection) -> Record:
    """Build the record one rejection travels in.

    It sits in the work partition under ``REJECTION#<cycle_id>``, so one query returns an
    issue and every rejection written on it. It carries no status, because nothing polls
    for a rejection. The next cycle reads them when it starts.

    :param rejection: The rejection.
    :returns: The record.
    """
    pk, sk = rejection_key(rejection.issue_key, rejection.cycle_id)
    return Record(
        pk=pk,
        sk=sk,
        kind=RecordKind.REJECTION,
        data=rejection.model_dump(mode="json"),
    )


def rejections_for(records: RecordStore, issue_key: str) -> list[Rejection]:
    """Read every rejection a person wrote on one issue, oldest first.

    :param records: The record store.
    :param issue_key: The Jira issue key.
    :returns: The rejections. Empty when nobody rejected anything.
    """
    pk, _ = work_key(issue_key)
    found = [
        Rejection.model_validate(record.data)
        for record in records.query(pk, sk_prefix=rejection_prefix())
        if record.kind is RecordKind.REJECTION
    ]
    found.sort(key=lambda rejection: rejection.at)
    return found


def rejection_history(records: RecordStore | None, issue_key: str | None) -> str:
    """Render the rejection history one prompt carries.

    :param records: The record store, or ``None`` for a run with no store.
    :param issue_key: The Jira issue key, or ``None`` for a cycle with no issue.
    :returns: The history text, or an empty string when there is nothing to tell.
    """
    if records is None or not issue_key:
        return ""
    return rejection_lines(rejections_for(records, issue_key))
