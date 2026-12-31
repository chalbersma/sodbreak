"""What one worker process reports about itself.

The web process and the worker share nothing but the two stores. The web process cannot see
a container, a process, or a port. So a page can say whether a worker runs only when the
worker writes that down, and :class:`WorkerHeartbeat` is what it writes.

The record is a liveness signal rather than a health check. It proves that a worker wrote
recently. It does not prove that the worker reaches Jira, or that a cycle makes progress.
:attr:`WorkerHeartbeat.note` carries the last refusal for that reason.

A dead worker writes nothing, so absence and a crash look the same from the store. The
reader never reports a worker as stopped on its own. It reports the age, and
:meth:`WorkerHeartbeat.is_stale` turns that age into one word.

:class:`WorkerFleet` reduces every heartbeat to the one word a page header has room for.
The reduction lives here rather than in a template, so a test can state what each word
means.

:var STALE_INTERVALS: How many missed writes make a heartbeat stale.
"""

from __future__ import annotations

import enum
from datetime import datetime

from pydantic import BaseModel, Field

__all__ = [
    "DISPATCHER_WORKER_ID",
    "STALE_INTERVALS",
    "WorkerFleet",
    "WorkerHeartbeat",
    "WorkerState",
]

#: How many missed writes make a heartbeat stale. One missed write may be a slow store, so
#: the test allows two and refuses the third.
STALE_INTERVALS = 3

#: The worker id the dispatcher writes its heartbeat under. In cronjob mode the ephemeral
#: workers come and go, and this record is the one that says whether the fleet is alive.
DISPATCHER_WORKER_ID = "dispatcher"


class WorkerState(enum.StrEnum):
    """What one worker was doing when it last wrote.

    ``STOPPED`` is the only state a worker writes on purpose as it leaves. A worker that
    dies without writing leaves its last state behind, so a reader has to test the age
    rather than trust the word.

    ``PAUSED`` is a live worker that is holding. It reads as its own word rather than as
    ``IDLE``, because an empty queue and a held queue need different answers from a person.

    ``WAITING`` is a live worker that cannot reach Jira. It reads as its own word for the
    same reason ``PAUSED`` does. An ``IDLE`` badge beside a Jira that answers nothing is the
    wrong answer, and the backoff can run for minutes. The note on the heartbeat carries
    which try it is on and what Jira said. See
    :data:`~sodbreak.config.WorkerSettings.jira_backoff_seconds`.
    """

    IDLE = "idle"
    RUNNING = "running"
    PAUSED = "paused"
    WAITING = "waiting"
    STOPPED = "stopped"


class WorkerHeartbeat(BaseModel):
    """One worker's own account of itself.

    :ivar worker_id: The worker's id, which is the same value a lease carries in its
        ``owner`` field. So a reader can match a held issue to the worker holding it.
    :ivar state: What the worker was doing when it wrote.
    :ivar interval_seconds: How often this worker promises to write. The reader needs no
        configuration of its own, because the promise travels with the record.
    :ivar polls: How many times this worker has asked the queue for work.
    :ivar cycles: How many cycles this worker has run.
    :ivar cycle_id: The cycle running now, when one runs.
    :ivar issue_key: The Jira issue that cycle works on, when one runs.
    :ivar project_id: The project that issue belongs to, when one runs. One worker serves
        every enabled project, so the issue key alone no longer says whose work it is.
    :ivar projects: The projects this worker polls. A platform page reads it to say which
        projects have a worker at all, and an empty list means the fleet found none to serve.
    :ivar note: Why the worker stopped, or what the last poll refused. ``None`` means
        nothing went wrong.
    :ivar updated_at: When the worker wrote this record.
    """

    worker_id: str = Field(description="The worker id, which matches a lease owner.")
    state: WorkerState = Field(default=WorkerState.IDLE)
    interval_seconds: float = Field(
        default=30.0,
        gt=0.0,
        description="How often this worker promises to write.",
    )
    polls: int = Field(default=0, ge=0)
    cycles: int = Field(default=0, ge=0)
    cycle_id: str | None = Field(default=None)
    issue_key: str | None = Field(default=None)
    project_id: str | None = Field(
        default=None, description="The project of the issue running now, when one runs."
    )
    projects: list[str] = Field(default_factory=list, description="The projects this worker polls.")
    note: str | None = Field(default=None, description="Why it stopped, or what it refused.")
    updated_at: datetime = Field(description="When the worker wrote this record.")

    def age_seconds(self, now: datetime) -> float:
        """Return how long ago this worker wrote.

        :param now: The current time.
        :returns: The age in seconds. A clock skew can make this negative, and the caller
            reads that as fresh rather than as an error.
        """
        return (now - self.updated_at).total_seconds()

    def is_stale(self, now: datetime) -> bool:
        """Report whether this worker has missed too many writes.

        A stopped worker is stale at once, whatever its age reads. It told the store it was
        leaving, so there is nothing to wait for.

        :param now: The current time.
        :returns: True when nothing should trust this record as live.
        """
        if self.state is WorkerState.STOPPED:
            return True
        return self.age_seconds(now) > self.interval_seconds * STALE_INTERVALS


class WorkerFleet(BaseModel):
    """What every worker together says, as one page header can show it.

    The header has room for one word. So this reduces a list of heartbeats to that word,
    and it keeps the longest lived detail beside it for the tooltip.

    :ivar beats: Every heartbeat the store holds, the freshest first.
    :ivar label: The one word the badge shows.
    :ivar tone: How bad the label is. ``ok``, ``warn``, or ``bad``, which match the CSS
        class names the badge already uses.
    :ivar detail: A longer sentence for the tooltip.
    """

    beats: list[WorkerHeartbeat] = Field(default_factory=list)
    label: str = Field(default="none")
    tone: str = Field(default="warn")
    detail: str = Field(default="No worker has ever written a heartbeat.")

    @property
    def live(self) -> list[WorkerHeartbeat]:
        """Return the workers this fleet counts as alive.

        :returns: The live heartbeats, the freshest first.
        """
        return [beat for beat in self.beats if beat.state is not WorkerState.STOPPED]

    @classmethod
    def of(cls, beats: list[WorkerHeartbeat], now: datetime) -> WorkerFleet:
        """Reduce every heartbeat to one word.

        Six outcomes. No record at all means nobody has ever run, which reads differently
        from a worker that ran and died. A fresh record that names an issue reads
        ``running``. Every fresh record holding reads ``paused``. Any fresh record that
        cannot reach Jira reads ``waiting``. A fresh record that names none reads ``idle``.
        Every record stale reads ``down``, and the detail then carries the age and the last
        refusal, because that is what an operator needs to act.

        ``running`` wins over ``paused``, and that order is the honest one. A pause stops
        the next pickup and never stops the cycle already running, so a worker finishing
        its last issue is working rather than holding.

        ``paused`` wins over ``waiting``, because a person held the queue and that one fact
        explains everything else the page shows. ``waiting`` then wins over ``idle``, and it
        needs only one worker rather than all of them. A worker that cannot reach Jira is
        the thing worth saying, and a fleet where one worker reads ``idle`` beside it is
        reporting an empty queue it could not actually read.

        :param beats: Every heartbeat the store holds, in any order.
        :param now: The current time.
        :returns: The fleet.
        """
        ordered = sorted(beats, key=lambda beat: beat.updated_at, reverse=True)
        if not ordered:
            return cls()
        fresh = [beat for beat in ordered if not beat.is_stale(now)]
        if not fresh:
            # An ephemeral worker that died leaves a stopped record, and a finished one
            # leaves none. So when nothing is fresh, the dispatcher's own record is the one
            # that says whether the fleet is dead, and it is named first when it exists.
            dispatcher = [beat for beat in ordered if beat.worker_id == DISPATCHER_WORKER_ID]
            newest = dispatcher[0] if dispatcher else ordered[0]
            age = _plain_age(newest.age_seconds(now))
            said = f" It said {newest.note!r}." if newest.note else ""
            who = "the dispatcher" if dispatcher else newest.worker_id
            return cls(
                beats=ordered,
                label="down",
                tone="bad",
                detail=f"{who} last wrote {age} ago.{said}",
            )
        busy = [beat for beat in fresh if beat.state is WorkerState.RUNNING]
        if busy:
            on = busy[0].issue_key or busy[0].cycle_id or "something"
            return cls(
                beats=ordered,
                label="running",
                tone="ok",
                detail=f"{busy[0].worker_id} is working on {on}.",
            )
        if all(beat.state is WorkerState.PAUSED for beat in fresh):
            return cls(
                beats=ordered,
                label="paused",
                tone="warn",
                detail=f"{fresh[0].worker_id} is holding. The queue is paused.",
            )
        stalled = [beat for beat in fresh if beat.state is WorkerState.WAITING]
        if stalled:
            said = f" It said {stalled[0].note!r}." if stalled[0].note else ""
            return cls(
                beats=ordered,
                label="waiting",
                tone="warn",
                detail=f"{stalled[0].worker_id} cannot reach Jira.{said}",
            )
        if fresh[0].worker_id == DISPATCHER_WORKER_ID:
            said = f" {fresh[0].note}." if fresh[0].note else ""
            return cls(
                beats=ordered,
                label="idle",
                tone="ok",
                detail=f"The dispatcher ran {_plain_age(fresh[0].age_seconds(now))} ago.{said}",
            )
        return cls(
            beats=ordered,
            label="idle",
            tone="ok",
            detail=f"{fresh[0].worker_id} is waiting for work.",
        )


def _plain_age(seconds: float) -> str:
    """Render an age in the largest unit that keeps it readable.

    :param seconds: The age in seconds.
    :returns: A phrase such as ``4 minutes``.
    """
    if seconds < 90.0:
        return f"{seconds:.0f} seconds"
    minutes = seconds / 60.0
    if minutes < 90.0:
        return f"{minutes:.0f} minutes"
    return f"{minutes / 60.0:.1f} hours"
