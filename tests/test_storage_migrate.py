"""Tests for :mod:`sodbreak.storage.migrate` and ``sodbreak storage migrate``.

A store from before the multi-project build holds work, question, turn, and council records
with no project. The migration stamps the configured project onto each one and leaves a
record that already names a project alone.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
from typing import Any

import pytest

from sodbreak.cli import storage_cmd
from sodbreak.cli.common import EXIT_OK
from sodbreak.models.council import CouncilRun
from sodbreak.models.cycle import Continuation, Cycle, CycleStatus
from sodbreak.models.work import Question, WorkItem, WorkItemStatus
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import (
    continuation_key,
    council_key,
    cycle_key,
    question_key,
    verdict_key,
    work_key,
)
from sodbreak.storage.memory import MemoryRecordStore
from sodbreak.storage.migrate import stamp_project

NOW = dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.UTC)


def put(
    records: MemoryRecordStore,
    pk: str,
    sk: str,
    kind: RecordKind,
    data: dict[str, Any],
    status: str | None = None,
) -> None:
    records.put(Record(pk=pk, sk=sk, kind=kind, data=data, status=status))


@pytest.fixture
def legacy() -> MemoryRecordStore:
    """Build a store the single-project build wrote, where no record names a project."""
    records = MemoryRecordStore()
    item = WorkItem(key="SOD-1", status=WorkItemStatus.QUEUED).model_dump(mode="json")
    item.pop("project_id")
    put(records, *work_key("SOD-1"), RecordKind.WORK, item, status="queued")
    question = Question(id="q-1", issue_key="SOD-1", text="why?").model_dump(mode="json")
    question.pop("project_id")
    put(records, *question_key("SOD-1", "q-1"), RecordKind.QUESTION, question, status="open")
    cycle = Cycle(id="cy-1", project_id="sodbreak", maturity=1, status=CycleStatus.DONE)
    put(records, *cycle_key("cy-1"), RecordKind.CYCLE, cycle.model_dump(mode="json"), status="done")
    turn = Continuation(id="t-1", cycle_id="cy-1", message="go").model_dump(mode="json")
    turn.pop("project_id")
    put(
        records,
        *continuation_key("cy-1", "t-1"),
        RecordKind.CONTINUATION,
        turn,
        status="continuation",
    )
    finished = Continuation(id="t-2", cycle_id="cy-1", message="went", status="done").model_dump(
        mode="json"
    )
    finished.pop("project_id")
    put(records, *continuation_key("cy-1", "t-2"), RecordKind.CONTINUATION, finished)
    put(
        records,
        *verdict_key("cy-1", "zen-a"),
        RecordKind.VERDICT,
        {"council_id": "c-1", "target_id": "zen-a"},
    )
    run = CouncilRun(
        council_id="c-1", target_id="zen-a", cycle_id="cy-1", members=3, rounds=2
    ).model_dump(mode="json")
    run.pop("project_id")
    put(records, *council_key("c-1"), RecordKind.COUNCIL, run)
    return records


class TestStampProject:
    def test_every_legacy_record_gains_the_project(self, legacy: MemoryRecordStore) -> None:
        report = stamp_project(legacy, "sodbreak")
        assert report.stamped == {
            "continuation": 2,
            "council": 1,
            "question": 1,
            "work": 1,
        }
        for pk, sk in (
            work_key("SOD-1"),
            question_key("SOD-1", "q-1"),
            continuation_key("cy-1", "t-1"),
            continuation_key("cy-1", "t-2"),
            council_key("c-1"),
        ):
            found = legacy.get(pk, sk)
            assert found is not None
            assert found.data["project_id"] == "sodbreak"

    def test_a_second_run_stamps_nothing(self, legacy: MemoryRecordStore) -> None:
        stamp_project(legacy, "sodbreak")
        again = stamp_project(legacy, "sodbreak")
        assert again.stamped == {}
        assert sum(again.skipped.values()) == 5

    def test_a_record_naming_another_project_is_left_alone(self, legacy: MemoryRecordStore) -> None:
        pk, sk = work_key("SOD-2")
        other = WorkItem(key="SOD-2", project_id="beta", status=WorkItemStatus.QUEUED)
        put(legacy, pk, sk, RecordKind.WORK, other.model_dump(mode="json"), status="queued")
        stamp_project(legacy, "sodbreak")
        found = legacy.get(pk, sk)
        assert found is not None
        assert found.data["project_id"] == "beta"

    def test_the_version_moves_so_a_writer_sees_the_change(self, legacy: MemoryRecordStore) -> None:
        pk, sk = work_key("SOD-1")
        before = legacy.get(pk, sk)
        stamp_project(legacy, "sodbreak")
        after = legacy.get(pk, sk)
        assert before is not None and after is not None
        assert after.version == before.version + 1

    def test_the_reader_then_shows_the_records(self, legacy: MemoryRecordStore) -> None:
        from sodbreak.storage.memory import MemoryBlobStore
        from sodbreak.web.reader import StoreReader

        reader = StoreReader(records=legacy, blobs=MemoryBlobStore(), project_id="sodbreak")
        assert reader.work_item("SOD-1") is None
        stamp_project(legacy, "sodbreak")
        assert reader.work_item("SOD-1") is not None
        assert reader.question("SOD-1", "q-1") is not None
        assert reader.council("c-1") is not None


class TestTheCommand:
    def test_migrate_prints_a_report(
        self, capsys: pytest.CaptureFixture[str], no_config_file: Any
    ) -> None:
        parser = argparse.ArgumentParser()
        storage_cmd.add_arguments(parser)
        args = parser.parse_args(["migrate", "--backend", "memory"])
        assert storage_cmd.run(args) == EXIT_OK
        report = json.loads(capsys.readouterr().out)
        assert report["action"] == "migrate"
        assert report["project"] == "sodbreak"
        assert report["stamped"] == {}
        assert report["skipped"] == {}
