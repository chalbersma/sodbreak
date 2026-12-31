"""Tests for the ``sodbreak work`` command.

``start`` is the action that earns its place, so it gets the most tests. A new issue waits
``jira.start_delay_seconds`` after Jira created it, because a person often keeps editing an
issue after writing it. ``start`` says the writing is finished.

``list`` and ``show`` print the wait. That is what makes the override findable. A person who
cannot see why the queue is quiet reaches for the worker logs instead.

Every test here runs through :func:`sodbreak.cli.main.main`, so the dispatcher wiring gets
checked with the command. A command that works alone and never reaches the dispatcher is a
command nobody can run.

The create times come from the real clock rather than from ``SEEDED_NOW``. The command reads
:func:`datetime.datetime.now`, so an item seeded in the past is never held.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import TYPE_CHECKING, Any

import pytest

from sodbreak.cli import main, work_cmd
from sodbreak.cli.common import EXIT_OK, EXIT_USAGE
from sodbreak.models.council import ComplianceStatus, Verdict
from sodbreak.models.work import WorkItemStatus
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import target_state_key
from sodbreak.storage.memory import MemoryBlobStore, MemoryRecordStore
from test_targets_loader import write_target
from test_web_reader import ISSUE_KEY, make_work_item, put_work

if TYPE_CHECKING:
    from pathlib import Path

#: The configured wait, which is the pydantic default because no test writes a config file.
DELAY = 21600


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    """Run the work command and return what it printed.

    :param capsys: The pytest output capture.
    :param argv: The arguments after ``work``.
    :returns: The exit code, the standard output text, and the standard error text.
    """
    code = main.main(["work", *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def run_json(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, Any]:
    """Run the work command in JSON mode and parse what it printed.

    :param capsys: The pytest output capture.
    :param argv: The arguments after ``work``.
    :returns: The exit code and the parsed document.
    """
    code, out, _ = run(capsys, *argv, "--format", "json")
    return code, json.loads(out)


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch, no_config_file: Path) -> MemoryRecordStore:
    """Replace the store factories with two memory stores.

    The command imports both factories inside :func:`sodbreak.cli.work_cmd.run`, so the
    patch names the module they come from rather than the command module.

    :param monkeypatch: The pytest patcher.
    :param no_config_file: Keeps a developer's own config file out of the test.
    :returns: The record store the command will read.
    """
    store = MemoryRecordStore()
    blobs = MemoryBlobStore()
    monkeypatch.setattr("sodbreak.storage.record_store", lambda _: store)
    monkeypatch.setattr("sodbreak.storage.blob_store", lambda _: blobs)
    return store


def hold(records: MemoryRecordStore, **update: Any) -> None:
    """Write one queued issue that Jira created a moment ago.

    :param records: The record store.
    :param update: Fields that replace the held defaults.
    """
    values: dict[str, Any] = {"jira_created_at": dt.datetime.now(tz=dt.UTC)}
    values.update(update)
    item = make_work_item(status=WorkItemStatus.QUEUED, leased=False).model_copy(update=values)
    put_work(records, item)


@pytest.fixture
def library(tmp_path: Path) -> Path:
    """Write a one target library the groom can read.

    :param tmp_path: The temporary directory.
    :returns: The library directory.
    """
    directory = tmp_path / "targets"
    directory.mkdir()
    write_target(directory, "demo-logging")
    return directory


def seed_verdict(records: MemoryRecordStore, target_id: str, *, level: int = 2) -> None:
    """Write one verdict into the target state record the groom reads.

    :param records: The record store.
    :param target_id: The target the verdict covers.
    :param level: The rubric level the council landed on.
    """
    verdict = Verdict(
        target_id=target_id,
        council_id="council-1",
        cycle_id="cycle-1",
        level=level,
        status=ComplianceStatus.FAIL if level < 4 else ComplianceStatus.PASS,
        reason="Two modules print rather than logging.",
    )
    pk, sk = target_state_key("sodbreak", target_id)
    records.put(
        Record(pk=pk, sk=sk, kind=RecordKind.TARGET_STATE, data=verdict.model_dump(mode="json"))
    )


class TestTheArgparseContract:
    """The contract `sphinx-argparse` relies on. See ``tests/test_cli.py`` for the rest."""

    def test_the_action_defaults_to_list(self) -> None:
        """A bare ``sodbreak work`` must print the queue rather than change it."""
        assert work_cmd.get_argparse().parse_args([]).action == "list"

    def test_the_issue_key_defaults_to_none(self) -> None:
        """``list`` takes no key, so the argument has to stay optional for every action."""
        assert work_cmd.get_argparse().parse_args([]).issue_key is None

    def test_the_program_name_is_configurable(self) -> None:
        assert work_cmd.get_argparse(prog="other").prog == "other"

    def test_an_unknown_action_is_refused(self) -> None:
        with pytest.raises(SystemExit):
            work_cmd.get_argparse().parse_args(["cancel"])

    def test_an_unknown_format_is_refused(self) -> None:
        with pytest.raises(SystemExit):
            work_cmd.get_argparse().parse_args(["--format", "yaml"])

    def test_an_unknown_status_is_refused(self) -> None:
        with pytest.raises(SystemExit):
            work_cmd.get_argparse().parse_args(["--status", "paused"])

    def test_the_epilog_names_the_setting_that_turns_the_wait_off(self) -> None:
        """An operator who wants no wait at all should not have to read the source."""
        assert "jira.start_delay_seconds" in (work_cmd.get_argparse().epilog or "")

    def test_the_description_says_an_edit_does_not_extend_the_wait(self) -> None:
        """The create time starts the clock, and that is the surprising half."""
        assert "an edit does not extend" in (work_cmd.get_argparse().description or "")

    def test_the_command_reaches_the_dispatcher(self) -> None:
        parsed = main.get_argparse().parse_args(["work"])
        assert parsed.handler is work_cmd.run


class TestList:
    """``list`` prints one row per issue, and one column answers the delay."""

    def test_a_held_issue_reads_yes(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
    ) -> None:
        """This is why the column exists. A queued issue is not always a waiting worker."""
        hold(records)
        code, out, _ = run(capsys, "list", "--status", "queued")
        assert code == EXIT_OK
        assert "HELD" in out
        assert f"{ISSUE_KEY}" in out
        assert "1 items. 1 wait on the start delay." in out

    def test_an_old_issue_reads_no(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
    ) -> None:
        """The wait ends, and the row has to stop saying otherwise."""
        hold(records, jira_created_at=dt.datetime.now(tz=dt.UTC) - dt.timedelta(seconds=DELAY + 60))
        code, out, _ = run(capsys, "list", "--status", "queued")
        assert code == EXIT_OK
        assert "0 wait on the start delay." in out

    def test_a_waived_issue_reads_no(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
    ) -> None:
        """A person already started this one, so the queue must not still call it held."""
        hold(records, skip_start_delay=True)
        code, out, _ = run(capsys, "list", "--status", "queued")
        assert code == EXIT_OK
        assert "0 wait on the start delay." in out

    def test_an_empty_queue_is_not_an_error(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
    ) -> None:
        """Nothing to do is the normal state of a healthy board."""
        code, out, _ = run(capsys, "list", "--status", "queued")
        assert code == EXIT_OK
        assert "holds no item" in out

    def test_the_json_form_carries_both_new_fields(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
    ) -> None:
        """Another tool reads the fields rather than the HELD column."""
        hold(records)
        code, document = run_json(capsys, "list", "--status", "queued")
        assert code == EXIT_OK
        assert document[0]["skip_start_delay"] is False
        assert document[0]["jira_created_at"] is not None

    def test_the_status_filter_can_hide_everything(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
    ) -> None:
        """A held issue reads queued, so a filter on another status must not return it."""
        hold(records)
        code, document = run_json(capsys, "list", "--status", "done")
        assert code == EXIT_OK
        assert document == []


class TestShow:
    """``show`` prints one issue, including the time the wait ends."""

    def test_a_held_issue_says_when_the_wait_ends(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
    ) -> None:
        """Nothing visible happens for six hours, so the command has to say why."""
        hold(records)
        code, out, _ = run(capsys, "show", ISSUE_KEY)
        assert code == EXIT_OK
        assert "held until" in out
        assert "hours remain" in out

    def test_a_held_issue_still_reads_claimable(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
    ) -> None:
        """``is_claimable`` answers the lease and the status. The delay is a second line."""
        hold(records)
        _, out, _ = run(capsys, "show", ISSUE_KEY)
        assert "claimable     yes" in out

    def test_an_elapsed_wait_prints_the_time_it_ended(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
    ) -> None:
        """A reader asking why a cycle ran needs the moment the issue became eligible."""
        hold(records, jira_created_at=dt.datetime.now(tz=dt.UTC) - dt.timedelta(seconds=DELAY + 60))
        _, out, _ = run(capsys, "show", ISSUE_KEY)
        assert "elapsed at" in out

    def test_a_waived_wait_says_a_person_started_it(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
    ) -> None:
        """The override is a stored decision, so the page records who it came from."""
        hold(records, skip_start_delay=True)
        _, out, _ = run(capsys, "show", ISSUE_KEY)
        assert "a person already started this issue" in out

    def test_an_absent_create_time_says_jira_recorded_none(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
    ) -> None:
        """The fail open rule is invisible otherwise, and it decides the claim."""
        hold(records, jira_created_at=None)
        _, out, _ = run(capsys, "show", ISSUE_KEY)
        assert "Jira recorded no create time" in out

    def test_an_unknown_issue_is_a_usage_error(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
    ) -> None:
        """A typed key is the usual cause, and a zero exit would hide it from a script."""
        code, _, err = run(capsys, "show", "SOD-999")
        assert code == EXIT_USAGE
        assert "no work item exists for SOD-999" in err

    def test_a_missing_key_is_refused_before_any_store_call(
        self,
        capsys: pytest.CaptureFixture[str],
        no_config_file: Path,
    ) -> None:
        """No store is patched here, so a reached factory would raise rather than refuse."""
        code, _, err = run(capsys, "show")
        assert code == EXIT_USAGE
        assert "needs an issue key" in err

    def test_the_json_form_is_one_object(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
    ) -> None:
        """``list`` prints an array. One issue is not a one item array."""
        hold(records)
        code, document = run_json(capsys, "show", ISSUE_KEY)
        assert code == EXIT_OK
        assert document["key"] == ISSUE_KEY


class TestStart:
    """``start`` drops the wait on one issue. It runs nothing."""

    def test_a_held_issue_stops_waiting(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
    ) -> None:
        """This is the whole action. Everything else is a refusal."""
        hold(records)
        code, out, _ = run(capsys, "start", ISSUE_KEY)
        assert code == EXIT_OK
        assert "no longer waits" in out

    def test_show_then_agrees(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
    ) -> None:
        """A write the next read cannot see is a write that reached no store."""
        hold(records)
        run(capsys, "start", ISSUE_KEY)
        _, document = run_json(capsys, "show", ISSUE_KEY)
        assert document["skip_start_delay"] is True

    def test_the_status_does_not_move(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
    ) -> None:
        """The action waives a wait. It claims nothing and it runs nothing."""
        hold(records)
        run(capsys, "start", ISSUE_KEY)
        _, document = run_json(capsys, "show", ISSUE_KEY)
        assert document["status"] == "queued"
        assert document["lease"] is None

    def test_a_second_call_is_safe(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
    ) -> None:
        """The flag never clears, so a repeated call must report success rather than fail."""
        hold(records)
        run(capsys, "start", ISSUE_KEY)
        code, out, _ = run(capsys, "start", ISSUE_KEY)
        assert code == EXIT_OK
        assert "no longer waits" in out

    def test_an_unknown_issue_is_a_usage_error(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
    ) -> None:
        """The command names an item that does not exist, so nothing can act on it."""
        code, _, err = run(capsys, "start", "SOD-999")
        assert code == EXIT_USAGE
        assert "no work item exists for SOD-999" in err

    def test_a_running_issue_is_refused(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
    ) -> None:
        """A running issue already passed the gate. Waiving its wait would mean nothing."""
        put_work(records, make_work_item(status=WorkItemStatus.RUNNING, leased=True))
        code, _, err = run(capsys, "start", ISSUE_KEY)
        assert code == EXIT_USAGE
        assert "A start needs queued" in err

    def test_a_missing_key_is_refused_before_any_store_call(
        self,
        capsys: pytest.CaptureFixture[str],
        no_config_file: Path,
    ) -> None:
        """No store is patched here, so a reached factory would raise rather than refuse."""
        code, _, err = run(capsys, "start")
        assert code == EXIT_USAGE
        assert "needs an issue key" in err


class TestGroom:
    """``groom`` runs the pass the worker runs on an idle poll."""

    def test_a_dry_run_reaches_no_jira(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
        library: Path,
    ) -> None:
        """A dry run builds no client at all, so no credential is needed to read the pass."""
        seed_verdict(records, "demo-logging")
        code, out, _ = run(capsys, "groom", "--dry-run", "--library", str(library))
        assert code == EXIT_OK
        assert "1 failing" in out
        assert "No issue was filed" in out

    def test_a_drafted_target_names_the_page(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
        library: Path,
    ) -> None:
        """A draft waits on a person, so the output has to say where that person goes."""
        seed_verdict(records, "demo-logging")
        code, out, _ = run(capsys, "groom", "--library", str(library))
        assert code == EXIT_OK
        assert "drafted     demo-logging" in out
        assert "/targets/<id>" in out

    def test_a_passing_scorecard_files_nothing(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
        library: Path,
    ) -> None:
        seed_verdict(records, "demo-logging", level=5)
        code, out, _ = run(capsys, "groom", "--dry-run", "--library", str(library))
        assert code == EXIT_OK
        assert "0 failing" in out

    def test_the_json_form_holds_the_report(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
        library: Path,
    ) -> None:
        seed_verdict(records, "demo-logging")
        code, document = run_json(capsys, "groom", "--dry-run", "--library", str(library))
        assert code == EXIT_OK
        assert document["failing"] == 1
        assert document["drafted"] == ["demo-logging"]
        assert document["filed"] == []

    def test_an_unreadable_library_is_a_usage_error(
        self,
        capsys: pytest.CaptureFixture[str],
        records: MemoryRecordStore,
        tmp_path: Path,
    ) -> None:
        code, _, err = run(capsys, "groom", "--library", str(tmp_path / "absent"))
        assert code == EXIT_USAGE
        assert "target library error" in err


class TestReject:
    """``reject`` sends a delivered issue back with a note the next cycle reads."""

    @staticmethod
    def deliver(records: MemoryRecordStore) -> None:
        from test_web_reader import make_cycle, put_cycle

        put_work(records, make_work_item(status=WorkItemStatus.DONE, leased=False))
        put_cycle(records, make_cycle())

    def test_a_delivered_issue_returns_to_the_queue(
        self, capsys: pytest.CaptureFixture[str], records: MemoryRecordStore
    ) -> None:
        from test_web_reader import CYCLE_ID

        self.deliver(records)
        code, out, _ = run(capsys, "reject", ISSUE_KEY, "--cycle", CYCLE_ID, "--note", "wrong")
        assert code == EXIT_OK
        assert "back in the queue" in out
        _, document = run_json(capsys, "show", ISSUE_KEY)
        assert document["status"] == "queued"
        assert document["discard_commits"] is True
        assert document["requeued_by"].startswith("cli:")

    def test_the_writer_refusal_is_one_line(
        self, capsys: pytest.CaptureFixture[str], records: MemoryRecordStore
    ) -> None:
        from test_web_reader import CYCLE_ID

        put_work(records, make_work_item(status=WorkItemStatus.RUNNING))
        code, _, err = run(capsys, "reject", ISSUE_KEY, "--cycle", CYCLE_ID, "--note", "no")
        assert code == EXIT_USAGE
        assert "cannot reject" in err
        assert "needs done" in err

    def test_reject_needs_a_cycle_and_a_note(
        self, capsys: pytest.CaptureFixture[str], records: MemoryRecordStore
    ) -> None:
        code, _, err = run(capsys, "reject", ISSUE_KEY, "--note", "no")
        assert code == EXIT_USAGE
        assert "needs --cycle" in err
        code, _, err = run(capsys, "reject", ISSUE_KEY, "--cycle", "cy-1")
        assert code == EXIT_USAGE
        assert "--note" in err

    def test_reject_needs_an_issue_key(
        self, capsys: pytest.CaptureFixture[str], records: MemoryRecordStore
    ) -> None:
        code, _, err = run(capsys, "reject", "--cycle", "cy-1", "--note", "no")
        assert code == EXIT_USAGE
        assert "needs an issue key" in err
