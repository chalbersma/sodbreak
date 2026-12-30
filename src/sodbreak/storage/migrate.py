"""Stamp the project onto records an older build wrote without one.

The work, question, continuation, and council records carry no project in their keys. The
multi-project build added a ``project_id`` field to each one, and every writer fills it. A
record from before that has an empty field, and the project-bound reader hides it, because a
record that names no project could belong to any.

``sodbreak storage migrate`` runs this once per store. The store protocol has no scan, on
purpose, so the walk goes through the status index and through the cycle partitions. Work
items and questions carry a status, so the index returns every one. A waiting turn carries a
status too. A finished turn does not, and it reaches here through its cycle, as a council
run does through the cycle's verdicts.

The walk is safe to repeat. A record that already names a project is left alone, and a
record that names another project is left alone too.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sodbreak.logging import get_logger
from sodbreak.models.cycle import CycleStatus
from sodbreak.models.work import QuestionStatus, WorkItemStatus
from sodbreak.storage.base import RecordKind
from sodbreak.storage.keys import (
    continuation_prefix,
    council_key,
    cycle_key,
    verdict_prefix,
)

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.storage.base import Record, RecordStore

__all__ = ["MigrationReport", "stamp_project"]

LOGGER = get_logger(__name__)

#: The status value a waiting turn carries. It is spelled here rather than imported, because
#: :mod:`sodbreak.loop.continuations` imports the model stack and this module must not.
_WAITING_TURN = "continuation"


@dataclass(slots=True)
class MigrationReport:
    """What one run stamped.

    :ivar stamped: How many records gained a project, by record kind.
    :ivar skipped: How many records already named one, by record kind.
    """

    stamped: dict[str, int] = field(default_factory=dict)
    skipped: dict[str, int] = field(default_factory=dict)

    def count(self, kind: RecordKind, *, stamped: bool) -> None:
        """Add one record to the tally.

        :param kind: The record kind.
        :param stamped: Whether the record gained a project.
        """
        table = self.stamped if stamped else self.skipped
        table[kind.value] = table.get(kind.value, 0) + 1

    def as_dict(self) -> dict[str, Any]:
        """Render the report for ``sodbreak storage migrate`` to print.

        :returns: The two tallies.
        """
        return {
            "stamped": dict(sorted(self.stamped.items())),
            "skipped": dict(sorted(self.skipped.items())),
        }


def stamp_project(records: RecordStore, project_id: str) -> MigrationReport:
    """Stamp one project onto every record that names none.

    :param records: The record store.
    :param project_id: The project every unstamped record belongs to. A store from before
        the multi-project build held one project, so this is that project.
    :returns: What the run stamped.
    """
    report = MigrationReport()
    seen: set[tuple[str, str]] = set()

    def visit(record: Record) -> None:
        if (record.pk, record.sk) in seen:
            return
        seen.add((record.pk, record.sk))
        held = record.data.get("project_id")
        if held:
            report.count(record.kind, stamped=False)
            return
        stamped = record.bumped(data={**record.data, "project_id": project_id})
        records.put(stamped)
        report.count(record.kind, stamped=True)

    for status in WorkItemStatus:
        for record in records.query_status(status.value):
            if record.kind is RecordKind.WORK:
                visit(record)
    for status in QuestionStatus:
        for record in records.query_status(status.value):
            if record.kind is RecordKind.QUESTION:
                visit(record)
    for record in records.query_status(_WAITING_TURN):
        if record.kind is RecordKind.CONTINUATION:
            visit(record)
    for status in CycleStatus:
        for cycle in records.query_status(status.value):
            if cycle.kind is not RecordKind.CYCLE:
                continue
            if cycle.data.get("project_id") not in (None, "", project_id):
                continue
            pk, _ = cycle_key(str(cycle.data.get("id", "")))
            for turn in records.query(pk, sk_prefix=continuation_prefix()):
                if turn.kind is RecordKind.CONTINUATION:
                    visit(turn)
            for verdict in records.query(pk, sk_prefix=verdict_prefix()):
                council_id = verdict.data.get("council_id")
                if not council_id:
                    continue
                run_pk, run_sk = council_key(str(council_id))
                run = records.get(run_pk, run_sk)
                if run is not None and run.kind is RecordKind.COUNCIL:
                    visit(run)
    LOGGER.info(
        "stamped the project onto older records",
        extra={"project": project_id, **report.as_dict()},
    )
    return report
