"""The ledger of what one project spent, one record per UTC day.

The worker adds every finished run here: a cycle, a requested turn, an errand, a requested
score, a rebase. Each add is a read, a sum, and a conditional write, retried a few times,
because two workers can finish a run for one project in the same second and the second
write must not lose the first. A write that still loses after the retries is logged and
dropped, because a bill that is a few cents short is a smaller fault than a cycle that fails
after it delivered.

The platform admin reads the days on the project's spend page and through the API, and a
billing job reads them as CSV. See :class:`~sodbreak.models.spend.DailySpend`.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass

from pydantic import ValidationError

from sodbreak.models.spend import DailySpend, day_of
from sodbreak.storage.base import Record, RecordKind, RecordStore, StorageError
from sodbreak.storage.keys import spend_key, spend_prefix

__all__ = ["ATTEMPTS", "SpendLedger", "spend_record"]

LOGGER = logging.getLogger(__name__)

#: How many times one add retries a lost conditional write before it gives up.
ATTEMPTS = 4


def spend_record(spend: DailySpend, *, version: int) -> Record:
    """Build the record one day travels in.

    :param spend: The day.
    :param version: The record version, for the conditional write.
    :returns: The record.
    """
    pk, sk = spend_key(spend.project_id, spend.day)
    return Record(
        pk=pk, sk=sk, kind=RecordKind.SPEND, data=spend.model_dump(mode="json"), version=version
    )


@dataclass(slots=True)
class SpendLedger:
    """Add runs to a project's days, and read them back.

    :ivar records: The record store.
    :ivar project_id: The project every add lands under.
    """

    records: RecordStore
    project_id: str

    def add(self, usage: object, *, kind: str, at: dt.datetime | None = None) -> DailySpend | None:
        """Add one finished run to the day it finished on.

        :param usage: What the run spent, a :class:`~sodbreak.models.usage.Usage`.
        :param kind: The run kind, one of :data:`~sodbreak.models.spend.SPEND_KINDS`.
        :param at: When it finished. ``None`` reads the clock.
        :returns: The day after the add, or ``None`` when the write was lost every time or
            the store did not answer.
        """
        from sodbreak.models.usage import Usage

        if not isinstance(usage, Usage):
            return None
        moment = at or dt.datetime.now(tz=dt.UTC)
        day = day_of(moment)
        pk, sk = spend_key(self.project_id, day)
        for _attempt in range(ATTEMPTS):
            try:
                found = self.records.get(pk, sk)
                held = (
                    DailySpend.model_validate(found.data)
                    if found is not None
                    else DailySpend(project_id=self.project_id, day=day)
                )
                updated = held.plus(usage, kind=kind, at=moment)
                version = 0 if found is None else found.version + 1
                expected = None if found is None else found.version
                if self.records.put_if_unchanged(spend_record(updated, version=version), expected):
                    return updated
            except (StorageError, ValidationError) as exc:
                LOGGER.warning(
                    "the spend ledger could not record a %s run for %s: %s",
                    kind,
                    self.project_id,
                    exc,
                )
                return None
        LOGGER.warning(
            "the spend ledger lost the write for %s on %s %d times, so the day is short one %s run",
            self.project_id,
            day,
            ATTEMPTS,
            kind,
        )
        return None

    def days(self, *, since: str | None = None, until: str | None = None) -> list[DailySpend]:
        """Read the days, oldest first.

        :param since: The first day to include, as ``YYYY-MM-DD``. ``None`` starts at the
            first record.
        :param until: The last day to include. ``None`` ends at the last record.
        :returns: The days in the range that hold a record.
        """
        pk, _ = spend_key(self.project_id, "0000-00-00")
        found: list[DailySpend] = []
        for record in self.records.query(pk, sk_prefix=spend_prefix()):
            if record.kind is not RecordKind.SPEND:
                continue
            try:
                day = DailySpend.model_validate(record.data)
            except ValidationError:
                continue
            if since is not None and day.day < since:
                continue
            if until is not None and day.day > until:
                continue
            found.append(day)
        found.sort(key=lambda day: day.day)
        return found

    def recent(self, days: int, *, now: dt.datetime | None = None) -> list[DailySpend]:
        """Read the last so many days, oldest first.

        :param days: How many calendar days back from today, today included.
        :param now: The current time. ``None`` reads the clock.
        :returns: The days in that window that hold a record.
        """
        moment = now or dt.datetime.now(tz=dt.UTC)
        first = day_of(moment - dt.timedelta(days=max(days, 1) - 1))
        return self.days(since=first, until=day_of(moment))
