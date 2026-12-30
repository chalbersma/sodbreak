"""Tests for :mod:`sodbreak.loop.rejections`.

The record shape is shared by the writer and the two stages that read it, so the tests pin
the key, the kind, the order, and the one line a prompt carries.
"""

from __future__ import annotations

import datetime as dt

from sodbreak.loop.rejections import rejection_history, rejection_record, rejections_for
from sodbreak.models.project import Rejection, rejection_lines
from sodbreak.storage.base import RecordKind
from sodbreak.storage.keys import rejection_key, work_key
from sodbreak.storage.memory import MemoryRecordStore

NOW = dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.UTC)


def rejection(cycle_id: str = "cy-1", *, note: str = "wrong file", minutes: int = 0) -> Rejection:
    return Rejection(
        issue_key="SOD-412",
        cycle_id=cycle_id,
        note=note,
        by="you@example.com",
        at=NOW + dt.timedelta(minutes=minutes),
    )


class TestTheRecord:
    def test_it_sits_in_the_work_partition(self) -> None:
        record = rejection_record(rejection())
        pk, sk = rejection_key("SOD-412", "cy-1")
        assert (record.pk, record.sk) == (pk, sk)
        assert record.pk == work_key("SOD-412")[0]
        assert record.kind is RecordKind.REJECTION
        assert record.status is None

    def test_the_payload_round_trips(self) -> None:
        record = rejection_record(rejection(note="  keep the parser  "))
        assert Rejection.model_validate(record.data) == rejection(note="  keep the parser  ")


class TestReading:
    def test_an_issue_with_none_reads_empty(self) -> None:
        assert rejections_for(MemoryRecordStore(), "SOD-412") == []

    def test_they_come_back_oldest_first(self) -> None:
        records = MemoryRecordStore()
        records.put(rejection_record(rejection("cy-2", minutes=10)))
        records.put(rejection_record(rejection("cy-1", minutes=0)))
        assert [one.cycle_id for one in rejections_for(records, "SOD-412")] == ["cy-1", "cy-2"]

    def test_another_issue_stays_out(self) -> None:
        records = MemoryRecordStore()
        records.put(rejection_record(rejection()))
        assert rejections_for(records, "SOD-999") == []


class TestTheHistoryText:
    def test_a_line_names_the_day_the_person_the_cycle_and_the_note(self) -> None:
        line = rejection(note="the parser was rewritten for nothing").line()
        assert line == (
            "- 2026-12-30 by you@example.com, cycle cy-1: the parser was rewritten for nothing"
        )

    def test_an_empty_note_says_so(self) -> None:
        assert rejection(note="   ").line().endswith("(no note was written)")

    def test_the_lines_join_in_order(self) -> None:
        text = rejection_lines([rejection("cy-1"), rejection("cy-2", note="again")])
        assert text.splitlines()[0].endswith("wrong file")
        assert text.splitlines()[1].endswith("again")

    def test_the_history_is_empty_without_a_store_or_an_issue(self) -> None:
        records = MemoryRecordStore()
        records.put(rejection_record(rejection()))
        assert rejection_history(None, "SOD-412") == ""
        assert rejection_history(records, None) == ""
        assert "wrong file" in rejection_history(records, "SOD-412")
