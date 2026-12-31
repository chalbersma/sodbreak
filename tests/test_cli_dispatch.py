"""The ``sodbreak dispatch`` command."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from sodbreak.cli import dispatch_cmd, main
from sodbreak.cli.common import EXIT_OK, EXIT_USAGE
from sodbreak.storage.memory import MemoryRecordStore

if TYPE_CHECKING:
    from pathlib import Path


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    """Run the dispatch command and return what it printed.

    :param capsys: The pytest output capture.
    :param argv: The arguments after ``dispatch``.
    :returns: The exit code, the standard output text, and the standard error text.
    """
    code = main.main(["dispatch", *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch, no_config_file: Path) -> MemoryRecordStore:
    store = MemoryRecordStore()
    monkeypatch.setattr("sodbreak.storage.record_store", lambda _: store)
    monkeypatch.setenv("SODBREAK_STORAGE_BACKEND", "memory")
    return store


class TestTheArgparseContract:
    def test_the_flags_parse(self) -> None:
        args = dispatch_cmd.get_argparse().parse_args(
            ["--dry-run", "--max-jobs", "2", "--namespace", "x"]
        )
        assert args.dry_run is True
        assert args.max_jobs == 2
        assert args.namespace == "x"

    def test_it_is_registered(self) -> None:
        assert any(sub.name == "dispatch" for sub in main.SUBCOMMANDS)


class TestARun:
    def test_a_dry_run_with_no_project_reaches_nothing_and_says_so(
        self, records: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(capsys, "--dry-run")
        assert code == EXIT_OK
        assert "launched 0" in out

    def test_a_real_run_needs_the_job_template(
        self, records: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys)
        assert code == EXIT_USAGE
        assert "job_template" in err

    def test_the_flags_override_the_settings(
        self, records: MemoryRecordStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: dict[str, object] = {}

        def fake_dispatcher(**kwargs: object) -> object:
            seen.update(kwargs)

            class Done:
                launched: tuple[object, ...] = ()

                def summary(self) -> str:
                    return "launched 0, 0 in flight"

            class Runner:
                def run_once(self) -> Done:
                    return Done()

            return Runner()

        monkeypatch.setattr(dispatch_cmd, "Dispatcher", fake_dispatcher)
        code = main.main(["dispatch", "--dry-run", "--max-jobs", "9", "--namespace", "jobs"])
        assert code == EXIT_OK
        settings = seen["settings"]
        assert settings.dispatch.max_jobs == 9  # type: ignore[attr-defined]
        assert settings.dispatch.namespace == "jobs"  # type: ignore[attr-defined]
