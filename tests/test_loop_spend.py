"""The ledger of what one project spent, one record per UTC day."""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest

from sodbreak.loop.spend import ATTEMPTS, SpendLedger
from sodbreak.models.spend import SPEND_KINDS, DailySpend, day_of
from sodbreak.models.usage import Usage
from sodbreak.storage.base import Record, RecordKind, StorageError
from sodbreak.storage.keys import spend_key
from sodbreak.storage.memory import MemoryRecordStore

NOON = dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.UTC)


def usage(usd: float = 0.5, tokens: int = 1000) -> Usage:
    return Usage(
        requests=2,
        input_tokens=tokens,
        output_tokens=tokens // 10,
        cached_tokens=100,
        usd=usd,
        seconds=30.0,
    )


@pytest.fixture
def records() -> MemoryRecordStore:
    return MemoryRecordStore()


@pytest.fixture
def ledger(records: MemoryRecordStore) -> SpendLedger:
    return SpendLedger(records, "alpha")


class TestTheDay:
    def test_the_day_is_the_utc_date(self) -> None:
        late = dt.datetime(2026, 12, 30, 23, 30, tzinfo=dt.timezone(dt.timedelta(hours=-8)))
        assert day_of(late) == "2026-12-31"
        assert day_of(dt.datetime(2026, 12, 30, 1, 0)) == "2026-12-30"

    def test_plus_adds_every_counter_and_counts_the_kind(self) -> None:
        day = DailySpend(project_id="alpha", day="2026-12-30")
        after = day.plus(usage(0.5, 1000), kind="cycle", at=NOON).plus(
            usage(0.25, 500), kind="cycle", at=NOON
        )
        assert after.usd == pytest.approx(0.75)
        assert after.input_tokens == 1500
        assert after.output_tokens == 150
        assert after.cached_tokens == 200
        assert after.requests == 4
        assert after.seconds == pytest.approx(60.0)
        assert after.runs == {"cycle": 2}
        assert after.total_tokens() == 1650
        assert after.total_runs() == 2
        assert after.updated_at == NOON
        assert day.usd == 0.0

    def test_every_kind_the_worker_reports_is_known(self) -> None:
        assert set(SPEND_KINDS) == {"cycle", "turn", "errand", "score", "rebase"}


class TestAdding:
    def test_the_first_run_creates_the_day(
        self, ledger: SpendLedger, records: MemoryRecordStore
    ) -> None:
        day = ledger.add(usage(), kind="cycle", at=NOON)
        assert day is not None
        assert day.day == "2026-12-30"
        assert day.runs == {"cycle": 1}
        pk, sk = spend_key("alpha", "2026-12-30")
        held = records.get(pk, sk)
        assert held is not None
        assert held.kind is RecordKind.SPEND
        assert held.version == 0

    def test_a_second_run_sums_into_the_same_day(
        self, ledger: SpendLedger, records: MemoryRecordStore
    ) -> None:
        ledger.add(usage(0.5), kind="cycle", at=NOON)
        day = ledger.add(usage(0.25), kind="turn", at=NOON + dt.timedelta(hours=2))
        assert day is not None
        assert day.usd == pytest.approx(0.75)
        assert day.runs == {"cycle": 1, "turn": 1}
        pk, sk = spend_key("alpha", "2026-12-30")
        assert records.get(pk, sk).version == 1  # type: ignore[union-attr]

    def test_a_run_on_another_day_is_another_record(self, ledger: SpendLedger) -> None:
        ledger.add(usage(), kind="cycle", at=NOON)
        ledger.add(usage(), kind="cycle", at=NOON + dt.timedelta(days=1))
        assert [day.day for day in ledger.days()] == ["2026-12-30", "2026-12-31"]

    def test_something_that_is_not_a_usage_is_ignored(self, ledger: SpendLedger) -> None:
        assert ledger.add("nonsense", kind="cycle", at=NOON) is None
        assert ledger.days() == []

    def test_a_lost_write_is_retried(self, records: MemoryRecordStore) -> None:
        """Another worker lands a run between the read and the write, and nothing is lost."""

        class Racing(MemoryRecordStore):
            def __init__(self) -> None:
                super().__init__()
                self.raced = False

            def put_if_unchanged(self, record: Record, expected: int | None) -> bool:
                if not self.raced:
                    self.raced = True
                    other = SpendLedger(MemoryRecordStore(), "alpha")
                    sneaked = other.add(usage(1.0), kind="errand", at=NOON)
                    assert sneaked is not None
                    super().put(
                        Record(
                            pk=record.pk,
                            sk=record.sk,
                            kind=RecordKind.SPEND,
                            data=sneaked.model_dump(mode="json"),
                            version=0,
                        )
                    )
                    return False
                return super().put_if_unchanged(record, expected)

        store = Racing()
        day = SpendLedger(store, "alpha").add(usage(0.5), kind="cycle", at=NOON)
        assert day is not None
        assert day.runs == {"errand": 1, "cycle": 1}
        assert day.usd == pytest.approx(1.5)

    def test_a_write_lost_every_time_is_dropped(self, records: MemoryRecordStore) -> None:
        class Losing(MemoryRecordStore):
            def __init__(self) -> None:
                super().__init__()
                self.calls = 0

            def put_if_unchanged(self, record: Record, expected: int | None) -> bool:
                self.calls += 1
                return False

        store = Losing()
        assert SpendLedger(store, "alpha").add(usage(), kind="cycle", at=NOON) is None
        assert store.calls == ATTEMPTS

    def test_a_store_that_does_not_answer_is_tolerated(self) -> None:
        class Down(MemoryRecordStore):
            def get(self, pk: str, sk: str) -> Any:
                raise StorageError("down")

        assert SpendLedger(Down(), "alpha").add(usage(), kind="cycle", at=NOON) is None


class TestReading:
    def test_days_come_back_oldest_first_within_the_range(self, ledger: SpendLedger) -> None:
        for offset in (3, 1, 2, 0):
            ledger.add(usage(), kind="cycle", at=NOON + dt.timedelta(days=offset))
        assert [day.day for day in ledger.days()] == [
            "2026-12-30",
            "2026-12-31",
            "2027-01-01",
            "2027-01-02",
        ]
        assert [day.day for day in ledger.days(since="2026-12-31", until="2027-01-01")] == [
            "2026-12-31",
            "2027-01-01",
        ]

    def test_recent_counts_today_as_day_one(self, ledger: SpendLedger) -> None:
        ledger.add(usage(), kind="cycle", at=NOON - dt.timedelta(days=30))
        ledger.add(usage(), kind="cycle", at=NOON - dt.timedelta(days=29))
        ledger.add(usage(), kind="cycle", at=NOON)
        assert [day.day for day in ledger.recent(30, now=NOON)] == ["2026-12-01", "2026-12-30"]

    def test_a_broken_record_is_skipped(
        self, ledger: SpendLedger, records: MemoryRecordStore
    ) -> None:
        pk, sk = spend_key("alpha", "2026-12-29")
        records.put(Record(pk=pk, sk=sk, kind=RecordKind.SPEND, data={"nonsense": True}))
        ledger.add(usage(), kind="cycle", at=NOON)
        assert [day.day for day in ledger.days()] == ["2026-12-30"]

    def test_another_projects_days_are_not_read(self, records: MemoryRecordStore) -> None:
        SpendLedger(records, "beta").add(usage(), kind="cycle", at=NOON)
        assert SpendLedger(records, "alpha").days() == []
