"""Tests for what one worker reports about itself.

The web process shares nothing with the worker but the two stores. So the page header rests
entirely on this model. Two properties carry the weight. A worker that died without writing
must read as dead rather than as whatever it last said. And a worker that is merely slow
must not read as dead on one missed write.
"""

from __future__ import annotations

import datetime as dt

import pytest

from sodbreak.models.worker import (
    STALE_INTERVALS,
    WorkerFleet,
    WorkerHeartbeat,
    WorkerState,
)

NOW = dt.datetime(2026, 12, 27, 12, 0, tzinfo=dt.UTC)


def make_beat(
    *,
    worker_id: str = "box-123",
    state: WorkerState = WorkerState.IDLE,
    age: float = 0.0,
    interval: float = 30.0,
    **extra: object,
) -> WorkerHeartbeat:
    """Build one heartbeat written a given number of seconds ago.

    :param worker_id: The worker id.
    :param state: What the worker said it was doing.
    :param age: How long before :data:`NOW` the worker wrote.
    :param interval: How often the worker promised to write.
    :param extra: Anything else a test sets, such as ``issue_key`` or ``note``.
    :returns: The heartbeat.
    """
    return WorkerHeartbeat(
        worker_id=worker_id,
        state=state,
        interval_seconds=interval,
        updated_at=NOW - dt.timedelta(seconds=age),
        **extra,  # type: ignore[arg-type]
    )


class TestTheAge:
    """The age is the only honest signal, because a dead worker writes nothing."""

    def test_a_fresh_record_reads_as_no_age(self) -> None:
        assert make_beat().age_seconds(NOW) == pytest.approx(0.0)

    def test_the_age_counts_from_the_write(self) -> None:
        assert make_beat(age=90.0).age_seconds(NOW) == pytest.approx(90.0)

    def test_a_record_from_the_future_reads_as_fresh_rather_than_as_an_error(self) -> None:
        """A clock skew between two hosts must not report a healthy worker as dead."""
        beat = make_beat(age=-60.0)
        assert beat.age_seconds(NOW) < 0.0
        assert not beat.is_stale(NOW)


class TestStaleness:
    """One missed write may be a slow store. Three is a death."""

    def test_a_record_inside_one_interval_is_live(self) -> None:
        assert not make_beat(age=20.0, interval=30.0).is_stale(NOW)

    def test_two_missed_writes_are_still_live(self) -> None:
        """A store that answers slowly must not take the worker off the page."""
        assert not make_beat(age=70.0, interval=30.0).is_stale(NOW)

    def test_the_third_missed_write_is_stale(self) -> None:
        assert make_beat(age=31.0 * STALE_INTERVALS, interval=30.0).is_stale(NOW)

    def test_a_stopped_worker_is_stale_whatever_its_age(self) -> None:
        """It said it was leaving, so there is nothing to wait for."""
        assert make_beat(state=WorkerState.STOPPED, age=0.0).is_stale(NOW)

    def test_the_interval_travels_with_the_record(self) -> None:
        """A reader needs no configuration, and two workers may promise two rates."""
        slow = make_beat(age=120.0, interval=600.0)
        quick = make_beat(age=120.0, interval=10.0)
        assert not slow.is_stale(NOW)
        assert quick.is_stale(NOW)


class TestTheFleet:
    """Six words, and each one means something different to an operator."""

    def test_no_record_at_all_reads_as_none(self) -> None:
        """Nothing has ever run against this store, which is not the same as a death."""
        fleet = WorkerFleet.of([], NOW)
        assert (fleet.label, fleet.tone) == ("none", "warn")
        assert fleet.beats == []

    def test_a_fresh_worker_holding_an_issue_reads_as_running(self) -> None:
        fleet = WorkerFleet.of(
            [make_beat(state=WorkerState.RUNNING, issue_key="SOD-1")],
            NOW,
        )
        assert (fleet.label, fleet.tone) == ("running", "ok")
        assert "SOD-1" in fleet.detail

    def test_a_running_worker_with_no_issue_still_names_its_cycle(self) -> None:
        """A requested turn names a cycle and holds no issue of its own."""
        fleet = WorkerFleet.of(
            [make_beat(state=WorkerState.RUNNING, cycle_id="cy-1")],
            NOW,
        )
        assert fleet.label == "running"
        assert "cy-1" in fleet.detail

    def test_a_fresh_worker_holding_nothing_reads_as_idle(self) -> None:
        fleet = WorkerFleet.of([make_beat()], NOW)
        assert (fleet.label, fleet.tone) == ("idle", "ok")
        assert "box-123" in fleet.detail

    def test_a_worker_that_stopped_writing_reads_as_down(self) -> None:
        fleet = WorkerFleet.of([make_beat(age=50_000.0)], NOW)
        assert (fleet.label, fleet.tone) == ("down", "bad")

    def test_the_down_detail_carries_the_age_and_the_reason(self) -> None:
        """This is the whole point. An operator needs to know what killed it."""
        fleet = WorkerFleet.of(
            [make_beat(age=50_000.0, note="JiraError: the name does not resolve")],
            NOW,
        )
        assert "13.9 hours" in fleet.detail
        assert "the name does not resolve" in fleet.detail

    def test_a_worker_that_left_cleanly_still_reads_as_down(self) -> None:
        """A stopped worker runs nothing, however recently it said so."""
        fleet = WorkerFleet.of([make_beat(state=WorkerState.STOPPED, note="idle")], NOW)
        assert fleet.label == "down"

    def test_one_live_worker_outvotes_a_dead_one(self) -> None:
        """A host that died weeks ago must not hide the host working right now."""
        fleet = WorkerFleet.of(
            [make_beat(worker_id="box-old", age=50_000.0), make_beat(worker_id="box-new")],
            NOW,
        )
        assert fleet.label == "idle"
        assert "box-new" in fleet.detail

    def test_one_running_worker_outvotes_an_idle_one(self) -> None:
        fleet = WorkerFleet.of(
            [
                make_beat(worker_id="box-a"),
                make_beat(worker_id="box-b", state=WorkerState.RUNNING, issue_key="SOD-9"),
            ],
            NOW,
        )
        assert fleet.label == "running"
        assert "box-b" in fleet.detail

    def test_a_fresh_worker_holding_reads_as_paused(self) -> None:
        """An empty queue and a held queue need different answers from a person."""
        fleet = WorkerFleet.of([make_beat(state=WorkerState.PAUSED)], NOW)
        assert (fleet.label, fleet.tone) == ("paused", "warn")
        assert "box-123" in fleet.detail

    def test_the_paused_detail_says_the_queue_is_paused(self) -> None:
        """The badge reads one word, so the sentence beside it has to say why."""
        fleet = WorkerFleet.of([make_beat(state=WorkerState.PAUSED)], NOW)
        assert "The queue is paused." in fleet.detail

    def test_one_running_worker_outvotes_a_paused_one(self) -> None:
        """A pause never stops the cycle already running, so that worker is working."""
        fleet = WorkerFleet.of(
            [
                make_beat(worker_id="box-a", state=WorkerState.PAUSED),
                make_beat(worker_id="box-b", state=WorkerState.RUNNING, issue_key="SOD-9"),
            ],
            NOW,
        )
        assert fleet.label == "running"
        assert "box-b" in fleet.detail

    def test_one_idle_worker_outvotes_a_paused_one(self) -> None:
        """One worker that has not reached its next poll must not read as a held queue."""
        fleet = WorkerFleet.of(
            [
                make_beat(worker_id="box-a", state=WorkerState.PAUSED),
                make_beat(worker_id="box-b"),
            ],
            NOW,
        )
        assert fleet.label == "idle"

    def test_a_dead_worker_does_not_hide_a_paused_one(self) -> None:
        """Staleness is settled before the pause is, so the old host counts for nothing."""
        fleet = WorkerFleet.of(
            [
                make_beat(worker_id="box-old", age=50_000.0),
                make_beat(worker_id="box-new", state=WorkerState.PAUSED),
            ],
            NOW,
        )
        assert fleet.label == "paused"

    def test_a_paused_worker_that_stopped_writing_reads_as_down(self) -> None:
        """A held queue is still a death when nothing writes, because nothing will resume."""
        fleet = WorkerFleet.of([make_beat(state=WorkerState.PAUSED, age=50_000.0)], NOW)
        assert fleet.label == "down"

    def test_a_fresh_worker_that_cannot_reach_jira_reads_as_waiting(self) -> None:
        """An `idle` badge beside a Jira that answers nothing is the wrong answer."""
        fleet = WorkerFleet.of([make_beat(state=WorkerState.WAITING)], NOW)
        assert (fleet.label, fleet.tone) == ("waiting", "warn")
        assert "cannot reach Jira" in fleet.detail

    def test_the_waiting_detail_carries_what_jira_said(self) -> None:
        """The note names the try and the failure, which is what an operator acts on."""
        beat = make_beat(state=WorkerState.WAITING, note="Read timed out. (read timeout=75)")
        fleet = WorkerFleet.of([beat], NOW)
        assert "Read timed out" in fleet.detail

    def test_a_waiting_worker_with_no_note_still_reads_as_waiting(self) -> None:
        fleet = WorkerFleet.of([make_beat(state=WorkerState.WAITING)], NOW)
        assert fleet.label == "waiting"
        assert fleet.detail.endswith("cannot reach Jira.")

    def test_one_running_worker_outvotes_a_waiting_one(self) -> None:
        """Work is happening, which is the more useful thing for a page to say."""
        fleet = WorkerFleet.of(
            [
                make_beat(worker_id="box-a", state=WorkerState.WAITING),
                make_beat(worker_id="box-b", state=WorkerState.RUNNING, issue_key="SOD-1"),
            ],
            NOW,
        )
        assert fleet.label == "running"

    def test_a_paused_queue_outvotes_a_waiting_worker(self) -> None:
        """A person held the queue, and that one fact explains everything else on the page."""
        fleet = WorkerFleet.of(
            [
                make_beat(worker_id="box-a", state=WorkerState.PAUSED),
                make_beat(worker_id="box-b", state=WorkerState.PAUSED),
            ],
            NOW,
        )
        assert fleet.label == "paused"

    def test_one_waiting_worker_outvotes_an_idle_one(self) -> None:
        """An idle worker beside a dead Jira is reporting a queue it could not read."""
        fleet = WorkerFleet.of(
            [
                make_beat(worker_id="box-a", state=WorkerState.IDLE),
                make_beat(worker_id="box-b", state=WorkerState.WAITING),
            ],
            NOW,
        )
        assert fleet.label == "waiting"
        assert "box-b" in fleet.detail

    def test_a_waiting_worker_that_stopped_writing_reads_as_down(self) -> None:
        """A backoff that outlived the process is a death, whatever the last word was."""
        fleet = WorkerFleet.of([make_beat(state=WorkerState.WAITING, age=50_000.0)], NOW)
        assert fleet.label == "down"

    def test_the_beats_come_back_freshest_first(self) -> None:
        fleet = WorkerFleet.of(
            [make_beat(worker_id="box-old", age=600.0), make_beat(worker_id="box-new")],
            NOW,
        )
        assert [beat.worker_id for beat in fleet.beats] == ["box-new", "box-old"]

    def test_the_live_list_leaves_out_a_stopped_worker(self) -> None:
        fleet = WorkerFleet.of(
            [make_beat(worker_id="box-a"), make_beat(worker_id="box-b", state=WorkerState.STOPPED)],
            NOW,
        )
        assert [beat.worker_id for beat in fleet.live] == ["box-a"]


class TestTheAgePhrase:
    """The tooltip reads to a person, so the unit changes with the size."""

    @pytest.mark.parametrize(
        ("age", "phrase"),
        [
            (5.0, "5 seconds"),
            (89.0, "89 seconds"),
            (120.0, "2 minutes"),
            (5340.0, "89 minutes"),
            (7200.0, "2.0 hours"),
        ],
    )
    def test_the_phrase_picks_a_readable_unit(self, age: float, phrase: str) -> None:
        fleet = WorkerFleet.of([make_beat(age=age, interval=1.0)], NOW)
        assert phrase in fleet.detail


class TestTheProjectOnTheHeartbeat:
    """One worker serves every project, so the record says whose work runs."""

    def test_the_project_fields_default_to_nothing(self) -> None:
        beat = make_beat()
        assert beat.project_id is None
        assert beat.projects == []

    def test_a_running_worker_names_the_project_and_the_fleet(self) -> None:
        beat = make_beat(
            state=WorkerState.RUNNING,
            issue_key="PAY-1",
            project_id="payments",
            projects=["billing", "payments"],
        )
        assert beat.project_id == "payments"
        assert beat.projects == ["billing", "payments"]

    def test_an_older_record_without_the_fields_still_reads(self) -> None:
        data = make_beat().model_dump(mode="json")
        del data["project_id"]
        del data["projects"]
        assert WorkerHeartbeat.model_validate(data).projects == []


class TestTheDispatcherHeartbeat:
    """In cronjob mode the dispatcher's record is the one that says whether the fleet lives."""

    def test_a_fresh_dispatcher_alone_reads_as_idle_and_says_so(self) -> None:
        from sodbreak.models.worker import DISPATCHER_WORKER_ID

        fleet = WorkerFleet.of(
            [
                make_beat(
                    worker_id=DISPATCHER_WORKER_ID,
                    interval=300.0,
                    age=120.0,
                    note="launched 2, 1 in flight",
                )
            ],
            NOW,
        )
        assert (fleet.label, fleet.tone) == ("idle", "ok")
        assert "dispatcher ran 2 minutes ago" in fleet.detail
        assert "launched 2" in fleet.detail

    def test_a_finished_job_that_stopped_does_not_hide_the_dispatcher(self) -> None:
        """An ephemeral worker that died leaves a stopped record. The fleet is not down."""
        from sodbreak.models.worker import DISPATCHER_WORKER_ID

        fleet = WorkerFleet.of(
            [
                make_beat(worker_id="sodbreak-alpha-issue-x", state=WorkerState.STOPPED, age=600.0),
                make_beat(worker_id=DISPATCHER_WORKER_ID, interval=300.0, age=60.0),
            ],
            NOW,
        )
        assert fleet.label == "idle"

    def test_a_running_job_outvotes_the_dispatcher(self) -> None:
        from sodbreak.models.worker import DISPATCHER_WORKER_ID

        fleet = WorkerFleet.of(
            [
                make_beat(worker_id=DISPATCHER_WORKER_ID, interval=300.0, age=60.0),
                make_beat(
                    worker_id="sodbreak-alpha-issue-x", state=WorkerState.RUNNING, issue_key="ALP-1"
                ),
            ],
            NOW,
        )
        assert fleet.label == "running"
        assert "ALP-1" in fleet.detail

    def test_a_stale_dispatcher_reads_as_down_and_is_named(self) -> None:
        from sodbreak.models.worker import DISPATCHER_WORKER_ID

        fleet = WorkerFleet.of(
            [
                make_beat(worker_id="sodbreak-alpha-issue-x", state=WorkerState.STOPPED, age=100.0),
                make_beat(worker_id=DISPATCHER_WORKER_ID, interval=300.0, age=5000.0),
            ],
            NOW,
        )
        assert (fleet.label, fleet.tone) == ("down", "bad")
        assert fleet.detail.startswith("the dispatcher last wrote")
