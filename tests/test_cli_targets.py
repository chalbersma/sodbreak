"""Tests for the ``sodbreak targets`` command.

``validate`` is the action that earns its place, so it gets the most tests. It runs in CI
and fails the build, which turns the target library into a checked artifact rather than a
folder of prose. Two properties matter. It must report every bad file in one run, and it
must exit non zero when it finds one.

Every test here runs through :func:`sodbreak.cli.main.main`, so the dispatcher wiring gets
checked with the command. A command that works alone and never reaches the dispatcher is a
command nobody can run.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from sodbreak.cli import main, targets_cmd
from sodbreak.cli.common import EXIT_OK, EXIT_USAGE
from test_targets_loader import write_target


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    """Run the targets command and return what it printed.

    :param capsys: The pytest output capture.
    :param argv: The arguments after ``targets``.
    :returns: The exit code, the standard output text, and the standard error text.
    """
    code = main.main(["targets", *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def run_json(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, Any]:
    """Run the targets command in JSON mode and parse what it printed.

    :param capsys: The pytest output capture.
    :param argv: The arguments after ``targets``.
    :returns: The exit code and the parsed document.
    """
    code, out, _ = run(capsys, *argv, "--format", "json")
    return code, json.loads(out)


@pytest.fixture
def library(tmp_path: Path) -> Path:
    """Write a small library holding one target per status.

    :param tmp_path: A per test temporary directory.
    :returns: The directory holding the files.
    """
    root = tmp_path / "library"
    root.mkdir()
    write_target(root, "alpha-one", maturity=1, tags="[style, quality]")
    write_target(root, "beta-two", maturity=4, tags="[security]")
    write_target(root, "gamma-three", maturity=2, status="Retired", tags="[security]")
    return root


class TestTheArgparseContract:
    """The contract `sphinx-argparse` relies on. See ``tests/test_cli.py`` for the rest."""

    def test_the_action_defaults_to_list(self) -> None:
        """A bare ``sodbreak targets`` must print the library rather than fail."""
        assert targets_cmd.get_argparse().parse_args([]).action == "list"

    def test_an_unknown_action_is_refused(self) -> None:
        with pytest.raises(SystemExit):
            targets_cmd.get_argparse().parse_args(["delete"])

    def test_an_unknown_format_is_refused(self) -> None:
        with pytest.raises(SystemExit):
            targets_cmd.get_argparse().parse_args(["--format", "yaml"])

    def test_an_unknown_status_is_refused(self) -> None:
        with pytest.raises(SystemExit):
            targets_cmd.get_argparse().parse_args(["--status", "Archived"])

    def test_the_epilog_tells_the_reader_to_run_validate_in_ci(self) -> None:
        assert "Run validate in CI" in (targets_cmd.get_argparse().epilog or "")

    def test_the_command_reaches_the_dispatcher(self) -> None:
        parsed = main.get_argparse().parse_args(["targets"])
        assert parsed.handler is targets_cmd.run


class TestListTheLibrary:
    """``list`` prints one row per target, with the filters composed as an intersection."""

    def test_the_default_action_lists_the_shipped_library(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(capsys)
        assert code == EXIT_OK
        assert "owasp-a05-injection" in out
        assert "TARGET" in out
        assert "targets." in out

    def test_a_library_flag_reads_another_directory(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        code, out, _ = run(capsys, "list", "--library", str(library))
        assert code == EXIT_OK
        assert "alpha-one" in out
        assert "owasp-a05-injection" not in out
        assert "3 of 3 targets." in out

    def test_the_maturity_filter_keeps_the_active_targets(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        code, out, _ = run(capsys, "list", "--library", str(library), "--maturity", "1")
        assert code == EXIT_OK
        assert "alpha-one" in out
        assert "beta-two" not in out
        assert "1 of 3 targets." in out

    def test_the_maturity_filter_drops_a_retired_target(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        """A retired target never runs, whatever the maturity."""
        code, out, _ = run(capsys, "list", "--library", str(library), "--maturity", "10")
        assert code == EXIT_OK
        assert "gamma-three" not in out

    def test_the_status_filter_finds_a_retired_target(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        code, out, _ = run(capsys, "list", "--library", str(library), "--status", "Retired")
        assert code == EXIT_OK
        assert "gamma-three" in out
        assert "1 of 3 targets." in out

    def test_the_tag_filter_matches_any_one_tag(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        code, out, _ = run(
            capsys, "list", "--library", str(library), "--tag", "style", "--tag", "security"
        )
        assert code == EXIT_OK
        assert "2 of 3 targets." not in out
        assert "3 of 3 targets." in out

    def test_the_tag_filter_composes_with_the_maturity_filter(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        """The filters intersect with each other, and the tag filter unions internally."""
        code, out, _ = run(
            capsys, "list", "--library", str(library), "--tag", "security", "--maturity", "4"
        )
        assert code == EXIT_OK
        assert "beta-two" in out
        assert "1 of 3 targets." in out

    def test_a_filter_that_matches_nothing_is_not_an_error(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        code, out, _ = run(capsys, "list", "--library", str(library), "--tag", "absent")
        assert code == EXIT_OK
        assert "No target matched. The library holds 3." in out

    def test_the_active_flag_reads_the_configured_maturity(
        self, capsys: pytest.CaptureFixture[str], library: Path, config_file: Path
    ) -> None:
        """``--active`` is the set the next Improve stage scores."""
        code, out, _ = run(
            capsys, "list", "--library", str(library), "--active", "--config", str(config_file)
        )
        assert code == EXIT_OK
        assert "alpha-one" in out
        assert "beta-two" in out
        assert "2 of 3 targets." in out

    def test_json_mode_prints_the_loaded_models(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        code, document = run_json(capsys, "list", "--library", str(library))
        assert code == EXIT_OK
        assert [entry["id"] for entry in document] == ["alpha-one", "beta-two", "gamma-three"]
        assert document[0]["rubric"]["1"] == "Nothing at all."

    def test_json_mode_renders_the_source_path_as_text(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        """A path does not serialize, and a council may read this output."""
        _, document = run_json(capsys, "list", "--library", str(library))
        assert document[0]["source_path"].endswith("alpha-one.md")


class TestShowOneTarget:
    """``show`` prints one target in full, because a council reads all of it."""

    def test_it_prints_the_rubric_and_the_body(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        code, out, _ = run(capsys, "show", "alpha-one", "--library", str(library))
        assert code == EXIT_OK
        assert "Rubric" in out
        assert "Enforced, and a test proves it." in out
        assert "The body a council reads." in out

    def test_it_prints_the_evidence_declaration(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        code, out, _ = run(capsys, "show", "alpha-one", "--library", str(library))
        assert code == EXIT_OK
        assert "globs" in out
        assert "src/**/*.py" in out

    def test_it_says_so_when_no_evidence_is_declared(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        path = library / "alpha-one.md"
        text = path.read_text(encoding="utf-8")
        text = text.replace('  globs: ["src/**/*.py"]', "  globs: []")
        text = text.replace('  greps: ["logger."]', "  greps: []")
        path.write_text(text, encoding="utf-8")
        code, out, _ = run(capsys, "show", "alpha-one", "--library", str(library))
        assert code == EXIT_OK
        assert "(none declared" in out

    def test_it_prints_the_edition_of_an_external_standard(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(capsys, "show", "owasp-a05-injection")
        assert code == EXIT_OK
        assert "edition    2025" in out
        assert "top10.owasp.org" in out

    def test_json_mode_prints_one_model(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        code, document = run_json(capsys, "show", "beta-two", "--library", str(library))
        assert code == EXIT_OK
        assert document["id"] == "beta-two"
        assert document["maturity"] == 4

    def test_show_with_no_id_reports_usage(self, capsys: pytest.CaptureFixture[str]) -> None:
        code, _, err = run(capsys, "show")
        assert code == EXIT_USAGE
        assert "show needs a target id" in err

    def test_an_unknown_id_reports_usage_and_suggests(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "show", "owasp-a99-nonsense")
        assert code == EXIT_USAGE
        assert "unknown target" in err
        assert "Near matches" in err

    def test_a_target_with_no_tag_prints_none(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        write_target(library, "delta-four", tags="[]")
        code, out, _ = run(capsys, "show", "delta-four", "--library", str(library))
        assert code == EXIT_OK
        assert "tags       (none)" in out

    def test_a_bare_target_prints_no_empty_section(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        """The shipped library carries both. A library a project writes may not."""
        path = library / "alpha-one.md"
        text = path.read_text(encoding="utf-8")
        text = text.replace(
            "references:\n  - https://example.invalid/standard\n", "references: []\n"
        )
        text = text.split("## Intent")[0]
        path.write_text(text, encoding="utf-8")
        code, out, _ = run(capsys, "show", "alpha-one", "--library", str(library))
        assert code == EXIT_OK
        assert "References" not in out
        assert "## Intent" not in out
        assert "Rubric" in out


class TestRefuseContradictoryFlags:
    """Two flags that mean the same thing differently have to fail before any load."""

    def test_maturity_and_active_exclude_each_other(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "list", "--maturity", "3", "--active")
        assert code == EXIT_USAGE
        assert "exclude each other" in err


class TestValidateTheLibrary:
    """The action that runs in CI. It reports every problem and exits non zero on one."""

    def test_the_shipped_library_validates(self, capsys: pytest.CaptureFixture[str]) -> None:
        """The headline check. A typo in a rubric would fail the build here."""
        code, out, _ = run(capsys, "validate")
        assert code == EXIT_OK
        assert "no problem found" in out
        assert "status" in out
        assert "maturity" in out

    def test_it_reports_every_bad_file_in_one_run(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        """A person fixing a library wants the whole list, not the first entry."""
        (library / "one-bad.md").write_text("---\nid: [unclosed\n---\n", encoding="utf-8")
        (library / "two-bad.md").write_text("# no frontmatter\n", encoding="utf-8")
        code, out, _ = run(capsys, "validate", "--library", str(library))
        assert code == EXIT_USAGE
        assert "one-bad.md" in out
        assert "two-bad.md" in out
        assert out.count("FAIL") == 2

    def test_json_mode_reports_the_counts_and_the_problems(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        (library / "one-bad.md").write_text("# no frontmatter\n", encoding="utf-8")
        code, document = run_json(capsys, "validate", "--library", str(library))
        assert code == EXIT_USAGE
        assert document["files"] == 4
        assert document["ok"] == 3
        assert len(document["problems"]) == 1
        assert "summary" not in document

    def test_json_mode_reports_the_summary_when_clean(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        code, document = run_json(capsys, "validate", "--library", str(library))
        assert code == EXIT_OK
        assert document["problems"] == []
        assert document["summary"]["targets"] == 3
        assert document["summary"]["status"] == {"Enforced": 2, "Retired": 1}

    def test_a_missing_directory_reports_usage(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        code, _, err = run(capsys, "validate", "--library", str(tmp_path / "absent"))
        assert code == EXIT_USAGE
        assert "is not a directory" in err

    def test_a_duplicate_id_is_reported_against_the_set(
        self, capsys: pytest.CaptureFixture[str], library: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A collision is a property of the set, so no single file carries the blame.

        A directory scan cannot produce one, because the loader requires the id to match the
        file stem and two files cannot share a stem. So the test patches the per file
        validator, which is the only honest way to reach the branch.
        """
        results = targets_cmd.validate_directory(library)
        doubled = [*results, results[0]]
        monkeypatch.setattr(targets_cmd, "validate_directory", lambda _directory: doubled)
        code, out, _ = run(capsys, "validate", "--library", str(library))
        assert code == EXIT_USAGE
        assert "FAIL  the set: two targets share the id 'alpha-one'" in out


class TestABadLibraryStopsTheOtherActions:
    """``list`` and ``show`` need a whole library, so they fail and point at validate."""

    def test_list_reports_the_error_and_names_validate(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        (library / "one-bad.md").write_text("# no frontmatter\n", encoding="utf-8")
        code, _, err = run(capsys, "list", "--library", str(library))
        assert code == EXIT_USAGE
        assert "target library error" in err
        assert "sodbreak targets validate" in err

    def test_an_empty_directory_reports_the_error(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        code, _, err = run(capsys, "list", "--library", str(empty))
        assert code == EXIT_USAGE
        assert "holds no target file" in err
