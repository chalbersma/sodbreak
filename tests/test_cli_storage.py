"""Tests for the ``sodbreak storage`` command.

The Helm chart runs ``sodbreak storage init`` as a hook Job on every upgrade, so two
properties carry real weight. The command must repeat safely, and it must report what it
found in machine readable form. A hook that failed on the second install would break every
upgrade rather than the first one.

Every test here runs through :func:`sodbreak.cli.main.main`, so the dispatcher wiring gets
checked with the command. A command that works alone and never reaches the dispatcher is a
command nobody can run.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from sodbreak.cli import main, storage_cmd
from sodbreak.cli.common import EXIT_OK, EXIT_USAGE

TABLE = "sodbreak"
BUCKET = "sodbreak-artifacts"


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict[str, Any], str]:
    """Run the storage command and parse what it printed.

    :param capsys: The pytest output capture.
    :param argv: The arguments after ``storage``.
    :returns: The exit code, the parsed JSON report, and the standard error text. The report
        is an empty mapping when the command printed nothing on standard output.
    """
    code = main.main(["storage", *argv])
    captured = capsys.readouterr()
    report = json.loads(captured.out) if captured.out.strip() else {}
    return code, report, captured.err


@pytest.fixture
def clean_cwd(no_config_file: Path) -> Path:
    """Run from a directory holding no configuration file.

    The command resolves its settings through :func:`sodbreak.config.load_settings`, which
    searches relative paths. So the repository's own ``config/sodbreak.toml`` would
    otherwise decide the table name.

    :param no_config_file: The temporary working directory.
    :returns: That same directory.
    """
    return no_config_file


class TestTheArgparseContract:
    """The contract `sphinx-argparse` relies on. See ``tests/test_cli.py`` for the rest."""

    def test_the_action_defaults_to_describe(self) -> None:
        """A bare ``sodbreak storage`` must report rather than create."""
        parsed = storage_cmd.get_argparse().parse_args([])
        assert parsed.action == "describe"

    def test_an_unknown_action_is_refused(self) -> None:
        with pytest.raises(SystemExit):
            storage_cmd.get_argparse().parse_args(["drop"])

    def test_an_unknown_backend_is_refused(self) -> None:
        with pytest.raises(SystemExit):
            storage_cmd.get_argparse().parse_args(["--backend", "postgres"])

    def test_the_parser_carries_an_epilog(self) -> None:
        """The epilog names the two endpoint variables, which is the local stack recipe."""
        assert "AWS_ENDPOINT_URL_DYNAMODB" in (storage_cmd.get_argparse().epilog or "")

    def test_the_command_reaches_the_dispatcher(self) -> None:
        parsed = main.get_argparse().parse_args(["storage"])
        assert parsed.handler is storage_cmd.run


class TestTheMemoryBackend:
    """The memory backend proves the command runs with no AWS at all."""

    def test_describe_reports_both_stores(
        self, clean_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, report, _ = run(capsys, "describe", "--backend", "memory")
        assert code == EXIT_OK
        assert report["records"]["backend"] == "memory"
        assert report["blobs"]["backend"] == "memory"

    def test_the_report_names_the_action_and_the_backend(
        self, clean_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, report, _ = run(capsys, "describe", "--backend", "memory")
        assert report["action"] == "describe"
        assert report["backend"] == "memory"

    def test_init_creates_nothing_in_memory(
        self, clean_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, report, _ = run(capsys, "init", "--backend", "memory")
        assert code == EXIT_OK
        assert report["records_created"] is False
        assert report["blobs_created"] is False

    def test_the_report_is_valid_json(
        self, clean_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A hook Job reads this output, so it must parse without a wrapper."""
        _, report, _ = run(capsys, "describe", "--backend", "memory")
        assert isinstance(report, dict)

    def test_the_report_keys_are_sorted(
        self, clean_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Sorted keys keep a logged report diffable between runs."""
        _, report, _ = run(capsys, "describe", "--backend", "memory")
        assert list(report) == sorted(report)

    def test_records_only_skips_the_blob_store(
        self, clean_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, report, _ = run(capsys, "describe", "--backend", "memory", "--records-only")
        assert "records" in report
        assert "blobs" not in report

    def test_blobs_only_skips_the_record_store(
        self, clean_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, report, _ = run(capsys, "describe", "--backend", "memory", "--blobs-only")
        assert "blobs" in report
        assert "records" not in report

    def test_records_only_narrows_an_init_too(
        self, clean_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, report, _ = run(capsys, "init", "--backend", "memory", "--records-only")
        assert "records_created" in report
        assert "blobs_created" not in report

    def test_blobs_only_narrows_an_init_too(
        self, clean_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, report, _ = run(capsys, "init", "--backend", "memory", "--blobs-only")
        assert "blobs_created" in report
        assert "records_created" not in report


class TestTheConflictingFlags:
    """Two flags that each narrow the work cannot both apply."""

    def test_both_narrowing_flags_report_a_usage_error(
        self, clean_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, _ = run(capsys, "describe", "--records-only", "--blobs-only")
        assert code == EXIT_USAGE

    def test_the_message_says_what_to_do(
        self, clean_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, _, error = run(capsys, "describe", "--records-only", "--blobs-only")
        assert "exclude each other" in error

    def test_the_conflict_reaches_no_store(
        self, clean_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The check runs before the settings load, so a bad backend never gets built."""
        _, report, _ = run(capsys, "init", "--records-only", "--blobs-only")
        assert report == {}


class TestAgainstMockedAws:
    """The path the Helm hook Job runs, with `moto` standing in for AWS."""

    def test_init_creates_both_stores(
        self, mocked_aws: None, clean_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, report, _ = run(capsys, "init")
        assert code == EXIT_OK
        assert report["records_created"] is True
        assert report["blobs_created"] is True

    def test_a_second_init_creates_nothing(
        self, mocked_aws: None, clean_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The chart runs the hook on every upgrade, so this is the case that matters."""
        run(capsys, "init")
        code, report, _ = run(capsys, "init")
        assert code == EXIT_OK
        assert report["records_created"] is False
        assert report["blobs_created"] is False

    def test_describe_follows_an_init(
        self, mocked_aws: None, clean_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        run(capsys, "init")
        code, report, _ = run(capsys, "describe")
        assert code == EXIT_OK
        assert report["records"]["table"] == TABLE
        assert report["blobs"]["bucket"] == BUCKET

    def test_describe_names_the_status_index(
        self, mocked_aws: None, clean_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        run(capsys, "init")
        _, report, _ = run(capsys, "describe")
        assert report["records"]["indexes"] == ["gsi_status"]

    def test_describe_before_an_init_reports_a_usage_error(
        self, mocked_aws: None, clean_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, _ = run(capsys, "describe")
        assert code == EXIT_USAGE

    def test_the_missing_store_message_says_to_run_init(
        self, mocked_aws: None, clean_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, _, error = run(capsys, "describe")
        assert "storage error:" in error
        assert "Run sodbreak storage init" in error

    def test_a_failed_describe_prints_no_report(
        self, mocked_aws: None, clean_cwd: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A half built report would read as success to a script checking the output."""
        _, report, _ = run(capsys, "describe")
        assert report == {}
