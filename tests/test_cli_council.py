"""Tests for the ``sodbreak council`` command.

Three properties carry the most weight here.

1. **No test run calls a provider.** ``--models test`` answers every role with a
   pydantic-ai ``TestModel``. :class:`TestNoPaidCall` proves the negative too: without
   that flag the run reaches a paid role, and the missing key stops it before any socket
   opens.
2. **The review gate holds.** ``--out`` must refuse while any golden case carries
   ``reviewed: false``, and the refusal must be an exit code rather than a warning.
3. **Every sweep column computes.** Under ``TestModel`` the numbers mean nothing. The
   smoke test is that the table has a row per shape and no empty cell where a number
   belongs.

Every test runs through :func:`sodbreak.cli.main.main`, so the dispatcher wiring gets
checked with the command. A command that works alone and never reaches the dispatcher is a
command nobody can run.

One shape detail the ballot counts below depend on. The default shape turns the control
member on, and a control member skips the discussion on purpose. A five member council over
two rounds therefore writes five round one ballots and four round two ballots, not ten.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from sodbreak.cli import council_cmd, main
from sodbreak.cli.common import EXIT_OK, EXIT_POLICY, EXIT_USAGE, UnreachableRolesError
from sodbreak.config import Aggregator, CouncilShape, ElectionStrategy, load_settings
from sodbreak.councils.assessment import AssessmentResult, council_id_for
from sodbreak.councils.election import ElectionResult
from sodbreak.councils.evidence import EvidencePack
from sodbreak.councils.session import CouncilOutcome
from sodbreak.councils.sweep import ShapeSpec
from sodbreak.models.council import Ballot, Citation, CouncilRun, Dissent, Verdict
from sodbreak.models.usage import Usage
from sodbreak.storage.keys import ballot_round_prefix, council_key
from sodbreak.storage.memory import MemoryBlobStore, MemoryRecordStore
from test_golden import NO_CITATION, citing, write_case
from test_targets_loader import write_target

if TYPE_CHECKING:
    from sodbreak.storage.base import Record

#: The target id the golden fixtures below score against.
TARGET_ID = "demo-target"

#: The case file in :func:`write_case` quotes this line, so a planted case cites it.
PLANTED_QUOTE = "return query("


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    """Run the council command and return what it printed.

    :param capsys: The pytest output capture.
    :param argv: The arguments after ``council``.
    :returns: The exit code, the standard output text, and the standard error text.
    """
    code = main.main(["council", *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def run_json(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, Any]:
    """Run the council command in JSON mode and parse what it printed.

    This also checks that nothing else reached standard output. A status line mixed into
    the JSON would break a caller that pipes the output into another tool.

    :param capsys: The pytest output capture.
    :param argv: The arguments after ``council``.
    :returns: The exit code and the parsed document.
    """
    code, out, _ = run(capsys, *argv, "--format", "json")
    return code, json.loads(out)


@pytest.fixture
def library(no_config_file: Path) -> Path:
    """Write a one target library, and run the test from a clean working directory.

    :param no_config_file: The temporary working directory, holding no configuration.
    :returns: The directory holding the target file.
    """
    root = no_config_file / "library"
    root.mkdir()
    write_target(root, TARGET_ID, maturity=1)
    return root


@pytest.fixture
def golden(no_config_file: Path) -> Path:
    """Write a two case golden set, one clean and one planted, both unreviewed.

    :param no_config_file: The temporary working directory, holding no configuration.
    :returns: The directory holding the case files.
    """
    root = no_config_file / "golden"
    root.mkdir()
    write_case(
        root,
        "clean-case",
        target_id=TARGET_ID,
        kind="clean",
        level=5,
        status="pass",
        citations=NO_CITATION,
    )
    write_case(
        root,
        "planted-case",
        target_id=TARGET_ID,
        kind="planted",
        level=1,
        status="fail",
        citations=citing("app/db.py", PLANTED_QUOTE),
    )
    return root


@pytest.fixture
def tree(no_config_file: Path) -> Path:
    """Write a tiny source tree for the ``run`` action to gather evidence from.

    :param no_config_file: The temporary working directory.
    :returns: The directory holding the tree.
    """
    root = no_config_file / "tree"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def read() -> int:\n    return 1\n", encoding="utf-8")
    return root


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> tuple[MemoryRecordStore, MemoryBlobStore]:
    """Replace the store factories with two memory stores a test can read.

    The factories build a fresh instance per call, so a test cannot inspect what the
    command wrote through them. Patching the names the command imported gives the test the
    same instances the command used.

    :param monkeypatch: The pytest patcher.
    :returns: The record store and the blob store the command will write to.
    """
    records = MemoryRecordStore()
    blobs = MemoryBlobStore()
    monkeypatch.setattr(council_cmd, "record_store", lambda _: records)
    monkeypatch.setattr(council_cmd, "blob_store", lambda _: blobs)
    return records, blobs


def ballots(records: MemoryRecordStore, round_number: int | None = None) -> list[Record]:
    """Collect the ballot records one standalone run wrote.

    The council id is deterministic, so a test can name the partition rather than scan
    for it. See :func:`~sodbreak.councils.assessment.council_id_for`.

    :param records: The store the command wrote to.
    :param round_number: One round, or ``None`` for every round.
    :returns: The ballot records, in sort key order.
    """
    pk, _ = council_key(council_id_for("", TARGET_ID))
    return records.query(pk, sk_prefix=ballot_round_prefix(round_number))


def table_rows(out: str) -> list[list[str]]:
    """Split the comparison table into its data rows.

    :param out: What the sweep printed.
    :returns: One list of cells per shape row.
    """
    lines = [line for line in out.splitlines() if line.strip()]
    start = next(index for index, line in enumerate(lines) if line.startswith("---")) + 1
    rows = []
    for line in lines[start:]:
        if line.startswith("Lowest ") or line.startswith("No shape"):
            break
        rows.append(line.split())
    return rows


class TestTheArgparseContract:
    """The contract `sphinx-argparse` relies on. See ``tests/test_cli.py`` for the rest."""

    def test_the_action_defaults_to_run(self) -> None:
        """A bare ``sodbreak council`` must score rather than sweep."""
        assert council_cmd.get_argparse().parse_args([]).action == "run"

    def test_the_program_name_is_configurable(self) -> None:
        assert council_cmd.get_argparse(prog="other").prog == "other"

    def test_every_shape_axis_defaults_to_none(self) -> None:
        """``None`` means the configured shape decides, so ``shape_grid`` falls back."""
        args = council_cmd.get_argparse().parse_args([])
        assert args.members is None
        assert args.rounds is None
        assert args.election is None
        assert args.aggregator is None
        assert args.mix is None

    def test_the_sweep_axes_accept_a_comma_list(self) -> None:
        args = council_cmd.get_argparse().parse_args(
            ["sweep", "--members", "3,5", "--aggregator", "median,president"]
        )
        assert args.members == [3, 5]
        assert args.aggregator == [Aggregator.MEDIAN, Aggregator.PRESIDENT]

    def test_the_mix_flag_repeats_into_a_list_of_lists(self) -> None:
        """One flag is one mix. Two flags are two shapes, not one six role council."""
        args = council_cmd.get_argparse().parse_args(["sweep", "--mix", "a,b,c", "--mix", "d,e,f"])
        assert args.mix == [["a", "b", "c"], ["d", "e", "f"]]


class TestTheListParsers:
    """A bad flag value must name the problem at parse time, not inside a council."""

    def test_an_int_list_parses(self) -> None:
        assert council_cmd._int_list("3, 5,7") == [3, 5, 7]

    def test_an_int_list_rejects_a_word(self) -> None:
        with pytest.raises(argparse.ArgumentTypeError, match="not a whole number"):
            council_cmd._int_list("3,many")

    def test_an_int_list_rejects_zero(self) -> None:
        """A council of zero members has nothing to aggregate."""
        with pytest.raises(argparse.ArgumentTypeError, match="at least 1"):
            council_cmd._int_list("0")

    def test_an_int_list_rejects_nothing_at_all(self) -> None:
        with pytest.raises(argparse.ArgumentTypeError, match="empty"):
            council_cmd._int_list(" , ")

    def test_an_election_list_parses(self) -> None:
        assert council_cmd._election_list("plurality,rotating") == [
            ElectionStrategy.PLURALITY,
            ElectionStrategy.ROTATING,
        ]

    def test_an_election_list_names_the_known_values(self) -> None:
        with pytest.raises(argparse.ArgumentTypeError, match="plurality"):
            council_cmd._election_list("banana")

    def test_an_aggregator_list_parses(self) -> None:
        assert council_cmd._aggregator_list("president") == [Aggregator.PRESIDENT]

    def test_an_aggregator_list_names_the_known_values(self) -> None:
        with pytest.raises(argparse.ArgumentTypeError, match="median"):
            council_cmd._aggregator_list("mean")

    def test_a_role_list_parses(self) -> None:
        assert council_cmd._role_list("fast, deep") == ["fast", "deep"]

    def test_a_role_list_rejects_an_empty_mix(self) -> None:
        with pytest.raises(argparse.ArgumentTypeError, match="at least one role"):
            council_cmd._role_list(",,")

    def test_the_splitter_drops_an_empty_entry(self) -> None:
        """A trailing comma is a typo, not a request for an unnamed shape."""
        assert council_cmd._split("3,5,") == ["3", "5"]


class TestTheErrorMessage:
    """``KeyError`` renders with ``repr``, which would quote a whole sentence."""

    def test_a_key_error_loses_its_quotation_marks(self) -> None:
        assert council_cmd._message(KeyError("no shape named 'nope'")) == "no shape named 'nope'"

    def test_another_exception_renders_as_itself(self) -> None:
        assert council_cmd._message(ValueError("that will not work")) == "that will not work"

    def test_a_bare_key_error_renders_as_nothing_rather_than_raising(self) -> None:
        """A ``KeyError`` with no argument carries no sentence to unwrap."""
        assert council_cmd._message(KeyError()) == ""


class TestUsageErrors:
    """A bad invocation must exit 2 and say what to do, rather than raise."""

    def test_run_with_no_target_reports_usage(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        code, _, err = run(capsys, "run", "--models", "test", "--library", str(library))
        assert code == EXIT_USAGE
        assert "needs a target id" in err

    def test_a_repeat_count_below_one_reports_usage(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        code, _, err = run(capsys, "sweep", "--repeats", "0", "--library", str(library))
        assert code == EXIT_USAGE
        assert "--repeats" in err

    def test_an_unknown_target_suggests_a_near_match(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        code, _, err = run(
            capsys, "run", "--target", "demo-targt", "--models", "test", "--library", str(library)
        )
        assert code == EXIT_USAGE
        assert TARGET_ID in err

    def test_an_unknown_shape_lists_the_configured_ones(
        self, capsys: pytest.CaptureFixture[str], library: Path
    ) -> None:
        code, _, err = run(
            capsys,
            "run",
            "--target",
            TARGET_ID,
            "--shape",
            "nope",
            "--models",
            "test",
            "--library",
            str(library),
        )
        assert code == EXIT_USAGE
        assert "default" in err

    def test_a_bad_target_file_names_the_path(
        self, capsys: pytest.CaptureFixture[str], no_config_file: Path
    ) -> None:
        root = no_config_file / "broken"
        root.mkdir()
        (root / "bad.md").write_text("---\nid: bad\n---\n\nNo rubric.\n", encoding="utf-8")
        code, _, err = run(
            capsys, "run", "--target", TARGET_ID, "--models", "test", "--library", str(root)
        )
        assert code == EXIT_USAGE
        assert "council error" in err

    def test_a_bad_golden_file_names_the_path(
        self, capsys: pytest.CaptureFixture[str], library: Path, no_config_file: Path
    ) -> None:
        root = no_config_file / "bad-golden"
        root.mkdir()
        (root / "bad.md").write_text("---\nid: bad\n---\n\nNo label.\n", encoding="utf-8")
        code, _, err = run(
            capsys, "sweep", "--models", "test", "--library", str(library), "--golden", str(root)
        )
        assert code == EXIT_USAGE
        assert "golden set error" in err

    def test_an_unknown_case_reports_usage(
        self, capsys: pytest.CaptureFixture[str], library: Path, golden: Path
    ) -> None:
        code, _, err = run(
            capsys,
            "sweep",
            "--models",
            "test",
            "--library",
            str(library),
            "--golden",
            str(golden),
            "--case",
            "no-such-case",
        )
        assert code == EXIT_USAGE
        assert "unknown case" in err

    def test_run_refuses_a_grid(self, capsys: pytest.CaptureFixture[str], library: Path) -> None:
        """Two values on one axis describe two councils, and ``run`` scores with one."""
        code, _, err = run(
            capsys,
            "run",
            "--target",
            TARGET_ID,
            "--members",
            "3,5",
            "--models",
            "test",
            "--library",
            str(library),
        )
        assert code == EXIT_USAGE
        assert "2 shapes" in err
        assert "sweep action" in err

    def test_an_invalid_shape_reports_usage_rather_than_raising(
        self, capsys: pytest.CaptureFixture[str], library: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``shape_grid`` validates through pydantic, and a rejection must read as usage.

        ``shape_grid`` turns the control member off for a one member council rather than
        raising, so no flag combination reaches this path today. The handler still catches
        it, because a later axis may add a rule the grid cannot repair. The stub below
        raises the real pydantic error rather than a lookalike.
        """

        def refuse(*args: object, **kwargs: object) -> object:
            """Raise the error an invalid shape would raise.

            :param args: Ignored.
            :param kwargs: Ignored.
            :raises ValidationError: Always.
            :returns: Never.
            """
            del args, kwargs
            return [CouncilShape(members=1, control_member=True)]

        monkeypatch.setattr(council_cmd, "shape_grid", refuse)
        code, _, err = run(
            capsys, "run", "--target", TARGET_ID, "--models", "test", "--library", str(library)
        )
        assert code == EXIT_USAGE
        assert "not valid" in err


class TestOneCouncilRun:
    """The ``run`` action, against ``TestModel``, with no network call."""

    def test_it_prints_every_ballot_and_one_verdict(
        self, capsys: pytest.CaptureFixture[str], library: Path, tree: Path
    ) -> None:
        """Five members over two rounds, with the control member skipping the discussion."""
        code, out, _ = run(
            capsys,
            "run",
            "--target",
            TARGET_ID,
            "--models",
            "test",
            "--members",
            "5",
            "--rounds",
            "2",
            "--library",
            str(library),
            "--root",
            str(tree),
        )
        assert code == EXIT_OK
        lines = [line for line in out.splitlines() if line.startswith(("    1 ", "    2 "))]
        assert len([line for line in lines if line.startswith("    1 ")]) == 5
        assert len([line for line in lines if line.startswith("    2 ")]) == 4
        assert "(control)" in out
        assert "president  " in out
        assert "level      " in out

    def test_it_names_the_shape_it_ran(
        self, capsys: pytest.CaptureFixture[str], library: Path, tree: Path
    ) -> None:
        """The label is the sweep's own row label, so one run joins up with one table row."""
        code, out, _ = run(
            capsys,
            "run",
            "--target",
            TARGET_ID,
            "--models",
            "test",
            "--members",
            "3",
            "--rounds",
            "1",
            "--library",
            str(library),
            "--root",
            str(tree),
        )
        assert code == EXIT_OK
        assert "shape      m3-r1-" in out

    def test_a_one_member_council_turns_the_control_off(
        self, capsys: pytest.CaptureFixture[str], library: Path, tree: Path
    ) -> None:
        """A control member exists to skip a discussion, and a council of one holds none."""
        code, out, _ = run(
            capsys,
            "run",
            "--target",
            TARGET_ID,
            "--models",
            "test",
            "--members",
            "1",
            "--rounds",
            "1",
            "--library",
            str(library),
            "--root",
            str(tree),
        )
        assert code == EXIT_OK
        assert "(control)" not in out
        assert "control    " not in out

    def test_the_json_format_prints_one_verdict(
        self, capsys: pytest.CaptureFixture[str], library: Path, tree: Path
    ) -> None:
        code, document = run_json(
            capsys,
            "run",
            "--target",
            TARGET_ID,
            "--models",
            "test",
            "--members",
            "2",
            "--rounds",
            "1",
            "--library",
            str(library),
            "--root",
            str(tree),
        )
        assert code == EXIT_OK
        assert document["target_id"] == TARGET_ID
        assert 1 <= document["level"] <= 5
        assert document["council_score"] == (document["level"] - 1) * 25

    def test_strict_turns_a_failing_target_into_a_policy_exit(
        self, capsys: pytest.CaptureFixture[str], library: Path, tree: Path
    ) -> None:
        """``TestModel`` answers with the lowest level, so the verdict fails."""
        code, out, _ = run(
            capsys,
            "run",
            "--target",
            TARGET_ID,
            "--models",
            "test",
            "--members",
            "2",
            "--rounds",
            "1",
            "--strict",
            "--library",
            str(library),
            "--root",
            str(tree),
        )
        assert code == EXIT_POLICY
        assert "status     fail" in out

    def test_without_strict_a_failing_target_still_exits_zero(
        self, capsys: pytest.CaptureFixture[str], library: Path, tree: Path
    ) -> None:
        """A low score is a result, not a command failure. Only ``--strict`` changes that."""
        code, _, _ = run(
            capsys,
            "run",
            "--target",
            TARGET_ID,
            "--models",
            "test",
            "--members",
            "2",
            "--rounds",
            "1",
            "--library",
            str(library),
            "--root",
            str(tree),
        )
        assert code == EXIT_OK

    def test_it_reports_the_evidence_digest(
        self, capsys: pytest.CaptureFixture[str], library: Path, tree: Path
    ) -> None:
        """The digest is the verdict cache key, so an operator needs to be able to see it."""
        code, out, _ = run(
            capsys,
            "run",
            "--target",
            TARGET_ID,
            "--models",
            "test",
            "--members",
            "1",
            "--rounds",
            "1",
            "--library",
            str(library),
            "--root",
            str(tree),
        )
        assert code == EXIT_OK
        assert "evidence   1 files, digest " in out


class TestStoringARun:
    """``--store`` writes the run, every ballot, the verdict, and two blobs."""

    def test_it_writes_one_ballot_record_per_ballot(
        self,
        capsys: pytest.CaptureFixture[str],
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
    ) -> None:
        records, _ = stores
        code, _, _ = run(
            capsys,
            "run",
            "--target",
            TARGET_ID,
            "--models",
            "test",
            "--members",
            "3",
            "--rounds",
            "2",
            "--store",
            "--library",
            str(library),
            "--root",
            str(tree),
        )
        assert code == EXIT_OK
        assert len(ballots(records, 1)) == 3
        assert len(ballots(records, 2)) == 2
        assert len(ballots(records)) == 5

    def test_it_writes_the_transcript_and_the_evidence_pack(
        self,
        capsys: pytest.CaptureFixture[str],
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
    ) -> None:
        _, blobs = stores
        code, out, _ = run(
            capsys,
            "run",
            "--target",
            TARGET_ID,
            "--models",
            "test",
            "--members",
            "1",
            "--rounds",
            "1",
            "--store",
            "--library",
            str(library),
            "--root",
            str(tree),
        )
        assert code == EXIT_OK
        keys = blobs.list_keys()
        assert any(key.startswith("transcripts/") for key in keys)
        assert any(key.startswith("evidence/") for key in keys)
        assert "transcript transcripts/" in out

    def test_the_transcript_is_json_lines(
        self,
        capsys: pytest.CaptureFixture[str],
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
    ) -> None:
        """The web UI streams the file line by line, so every line has to parse alone."""
        _, blobs = stores
        run(
            capsys,
            "run",
            "--target",
            TARGET_ID,
            "--models",
            "test",
            "--members",
            "1",
            "--rounds",
            "1",
            "--store",
            "--library",
            str(library),
            "--root",
            str(tree),
        )
        key = next(key for key in blobs.list_keys() if key.startswith("transcripts/"))
        events = [json.loads(line) for line in blobs.get_text(key).splitlines()]
        assert {"brief", "ballot", "verdict"} <= {event["type"] for event in events}

    def test_without_store_nothing_gets_written(
        self,
        capsys: pytest.CaptureFixture[str],
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
    ) -> None:
        """A smoke run must need no AWS, so the default keeps everything in memory."""
        records, blobs = stores
        code, out, _ = run(
            capsys,
            "run",
            "--target",
            TARGET_ID,
            "--models",
            "test",
            "--members",
            "1",
            "--rounds",
            "1",
            "--library",
            str(library),
            "--root",
            str(tree),
        )
        assert code == EXIT_OK
        assert blobs.list_keys() == []
        assert records.describe()["items"] == 0
        assert "transcript " not in out


class TestTheVerdictCache:
    """Thirty targets per cycle is a lot of calls, and most re-decide nothing."""

    def council(
        self,
        capsys: pytest.CaptureFixture[str],
        library: Path,
        tree: Path,
        *flags: str,
    ) -> tuple[int, str, str]:
        """Run one standalone council over the fixture tree, with the stores wired.

        :param capsys: The pytest output capture.
        :param library: The target library directory.
        :param tree: The tree to gather evidence from.
        :param flags: Extra flags, such as ``--no-cache``.
        :returns: The exit code, the standard output text, and the standard error text.
        """
        return run(
            capsys,
            "run",
            "--target",
            TARGET_ID,
            "--models",
            "test",
            "--members",
            "1",
            "--rounds",
            "1",
            "--store",
            "--library",
            str(library),
            "--root",
            str(tree),
            *flags,
        )

    def test_the_second_run_over_one_unchanged_tree_hits_the_cache(
        self,
        capsys: pytest.CaptureFixture[str],
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
    ) -> None:
        """The evidence hash matches, so no council runs and no model answers."""
        records, _ = stores
        assert self.council(capsys, library, tree)[0] == EXIT_OK
        code, out, _ = self.council(capsys, library, tree)
        assert code == EXIT_OK
        assert "came from the cache" in out
        assert "no model was called" in out
        assert "ROUND  MEMBER" not in out
        assert len(ballots(records)) == 1

    def test_no_cache_forces_a_fresh_judgment(
        self,
        capsys: pytest.CaptureFixture[str],
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
    ) -> None:
        """A cached verdict rests on no fresh judgment, so a sweep always refuses one."""
        assert self.council(capsys, library, tree)[0] == EXIT_OK
        code, out, _ = self.council(capsys, library, tree, "--no-cache")
        assert code == EXIT_OK
        assert "came from the cache" not in out
        assert "ROUND  MEMBER" in out

    def test_a_changed_file_misses_the_cache(
        self,
        capsys: pytest.CaptureFixture[str],
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
    ) -> None:
        """The pack is content addressed, so one edited line re-runs the council."""
        assert self.council(capsys, library, tree)[0] == EXIT_OK
        (tree / "src" / "app.py").write_text("def read() -> int:\n    return 2\n", encoding="utf-8")
        code, out, _ = self.council(capsys, library, tree)
        assert code == EXIT_OK
        assert "came from the cache" not in out


class TestASweep:
    """The ``sweep`` action. Every column must compute, whatever the numbers mean."""

    def test_it_prints_one_row_per_shape(
        self, capsys: pytest.CaptureFixture[str], library: Path, golden: Path
    ) -> None:
        code, out, _ = run(
            capsys,
            "sweep",
            "--models",
            "test",
            "--members",
            "1,2",
            "--aggregator",
            "median,president",
            "--rounds",
            "1",
            "--library",
            str(library),
            "--golden",
            str(golden),
        )
        assert code == EXIT_OK
        assert len(table_rows(out)) == 4

    def test_every_headline_column_computes(
        self, capsys: pytest.CaptureFixture[str], library: Path, golden: Path
    ) -> None:
        """``level_mae``, ``citation_acc``, and ``false_pass`` are the columns that decide."""
        code, document = run_json(
            capsys,
            "sweep",
            "--models",
            "test",
            "--members",
            "2",
            "--rounds",
            "1",
            "--library",
            str(library),
            "--golden",
            str(golden),
        )
        assert code == EXIT_OK
        row = document["shapes"][0]
        assert row["cases"] == 2
        assert row["level_mae"] is not None
        assert row["citation_acc"] is not None
        assert row["false_pass"] == 0
        assert row["errors"] == []

    def test_it_names_the_best_shape(
        self, capsys: pytest.CaptureFixture[str], library: Path, golden: Path
    ) -> None:
        code, out, _ = run(
            capsys,
            "sweep",
            "--models",
            "test",
            "--members",
            "1,2",
            "--rounds",
            "1",
            "--library",
            str(library),
            "--golden",
            str(golden),
        )
        assert code == EXIT_OK
        assert "Lowest level_mae" in out

    def test_one_case_runs_alone(
        self, capsys: pytest.CaptureFixture[str], library: Path, golden: Path
    ) -> None:
        code, document = run_json(
            capsys,
            "sweep",
            "--models",
            "test",
            "--members",
            "1",
            "--rounds",
            "1",
            "--case",
            "planted-case",
            "--library",
            str(library),
            "--golden",
            str(golden),
        )
        assert code == EXIT_OK
        assert document["cases"] == 1

    def test_repeats_measure_the_noise(
        self, capsys: pytest.CaptureFixture[str], library: Path, golden: Path
    ) -> None:
        """One attempt per case cannot have a spread, so the column needs two."""
        code, document = run_json(
            capsys,
            "sweep",
            "--models",
            "test",
            "--members",
            "1",
            "--rounds",
            "1",
            "--repeats",
            "2",
            "--library",
            str(library),
            "--golden",
            str(golden),
        )
        assert code == EXIT_OK
        assert document["repeats"] == 2
        assert document["shapes"][0]["level_stdev"] is not None

    def test_a_mix_becomes_its_own_shape(
        self, capsys: pytest.CaptureFixture[str], library: Path, golden: Path
    ) -> None:
        code, document = run_json(
            capsys,
            "sweep",
            "--models",
            "test",
            "--members",
            "2",
            "--rounds",
            "1",
            "--mix",
            "councilor.fast",
            "--mix",
            "councilor.deep",
            "--library",
            str(library),
            "--golden",
            str(golden),
        )
        assert code == EXIT_OK
        names = [row["shape"] for row in document["shapes"]]
        assert len(names) == 2
        assert len(set(names)) == 2

    def test_a_case_naming_an_absent_target_becomes_a_note(
        self, capsys: pytest.CaptureFixture[str], library: Path, golden: Path
    ) -> None:
        """A missing target is a library problem, so it must not read as a council failure."""
        write_case(
            golden,
            "orphan-case",
            target_id="no-such-target",
            kind="clean",
            level=5,
            status="pass",
            citations=NO_CITATION,
        )
        code, document = run_json(
            capsys,
            "sweep",
            "--models",
            "test",
            "--members",
            "1",
            "--rounds",
            "1",
            "--library",
            str(library),
            "--golden",
            str(golden),
        )
        assert code == EXIT_OK
        assert document["cases"] == 2
        assert any("no-such-target" in note for note in document["notes"])


class TestTheReviewGate:
    """One model's judgment must not quietly become the benchmark."""

    def test_the_banner_names_the_unreviewed_count(
        self, capsys: pytest.CaptureFixture[str], library: Path, golden: Path
    ) -> None:
        code, out, _ = run(
            capsys,
            "sweep",
            "--models",
            "test",
            "--members",
            "1",
            "--rounds",
            "1",
            "--library",
            str(library),
            "--golden",
            str(golden),
        )
        assert code == EXIT_OK
        assert "2 of 2 golden cases carry reviewed: false" in out

    def test_it_refuses_to_write_a_result_file(
        self, capsys: pytest.CaptureFixture[str], library: Path, golden: Path, tmp_path: Path
    ) -> None:
        out_path = tmp_path / "result.json"
        code, _, err = run(
            capsys,
            "sweep",
            "--models",
            "test",
            "--members",
            "1",
            "--rounds",
            "1",
            "--library",
            str(library),
            "--golden",
            str(golden),
            "--out",
            str(out_path),
        )
        assert code == EXIT_POLICY
        assert "review gate" in err
        assert not out_path.exists()

    def test_the_waiver_writes_a_file_that_says_it_is_unreviewed(
        self, capsys: pytest.CaptureFixture[str], library: Path, golden: Path, tmp_path: Path
    ) -> None:
        out_path = tmp_path / "nested" / "result.json"
        code, _, err = run(
            capsys,
            "sweep",
            "--models",
            "test",
            "--members",
            "1",
            "--rounds",
            "1",
            "--library",
            str(library),
            "--golden",
            str(golden),
            "--out",
            str(out_path),
            "--allow-unreviewed",
        )
        assert code == EXIT_OK
        assert "wrote " in err
        assert json.loads(out_path.read_text(encoding="utf-8"))["reviewed"] is False

    def test_a_reviewed_set_opens_the_gate(
        self,
        capsys: pytest.CaptureFixture[str],
        library: Path,
        no_config_file: Path,
        tmp_path: Path,
    ) -> None:
        root = no_config_file / "reviewed"
        root.mkdir()
        write_case(
            root,
            "reviewed-case",
            target_id=TARGET_ID,
            kind="planted",
            level=1,
            status="fail",
            reviewed="true",
            citations=citing("app/db.py", PLANTED_QUOTE),
        )
        out_path = tmp_path / "result.json"
        code, out, _ = run(
            capsys,
            "sweep",
            "--models",
            "test",
            "--members",
            "1",
            "--rounds",
            "1",
            "--library",
            str(library),
            "--golden",
            str(root),
            "--out",
            str(out_path),
        )
        assert code == EXIT_OK
        assert "reviewed: false" not in out
        assert json.loads(out_path.read_text(encoding="utf-8"))["reviewed"] is True

    def test_the_status_line_stays_off_standard_output(
        self, capsys: pytest.CaptureFixture[str], library: Path, golden: Path, tmp_path: Path
    ) -> None:
        """``--format json`` has to pipe into another tool, so only JSON may reach stdout."""
        out_path = tmp_path / "result.json"
        code, document = run_json(
            capsys,
            "sweep",
            "--models",
            "test",
            "--members",
            "1",
            "--rounds",
            "1",
            "--library",
            str(library),
            "--golden",
            str(golden),
            "--out",
            str(out_path),
            "--allow-unreviewed",
        )
        assert code == EXIT_OK
        assert document["reviewed"] is False


class TestAnEmptyGoldenSet:
    """A sweep with nothing to score against is a mistake, not a result."""

    def test_a_directory_with_no_case_reports_usage(
        self, capsys: pytest.CaptureFixture[str], library: Path, no_config_file: Path
    ) -> None:
        """An empty table would read as a passing smoke test, so the loader refuses first."""
        root = no_config_file / "empty"
        root.mkdir()
        code, out, err = run(
            capsys,
            "sweep",
            "--models",
            "test",
            "--library",
            str(library),
            "--golden",
            str(root),
        )
        assert code == EXIT_USAGE
        assert "golden set error" in err
        assert out == ""


class TestNoPaidCall:
    """``--models test`` is the only path a test or a CI run may take."""

    def test_the_test_flag_answers_every_role_with_a_test_model(self, no_config_file: Path) -> None:
        """The roles come from the grid, so a mix named on the command line still resolves."""
        settings = load_settings(None)
        args = council_cmd.get_argparse().parse_args(["run", "--models", "test"])
        specs = council_cmd._specs(args, settings)
        registry = council_cmd._registry(args, settings, specs)
        assert registry.roles() == sorted(set(specs[0].shape.roles()))
        assert all(registry.is_test_role(role) for role in registry.roles())

    def test_a_mix_named_on_the_command_line_resolves(self, no_config_file: Path) -> None:
        settings = load_settings(None)
        args = council_cmd.get_argparse().parse_args(
            ["sweep", "--models", "test", "--mix", "invented.role"]
        )
        registry = council_cmd._registry(args, settings, council_cmd._specs(args, settings))
        assert registry.roles() == ["invented.role"]

    def test_without_the_flag_no_role_resolves_to_a_test_model(
        self,
        no_config_file: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A real run reads the ``[models]`` table, which names a paid provider.

        The keys are set here so the preflight passes. The point of this test is that a run
        with no flag reaches a real provider, not that the credentials resolve.

        :param no_config_file: The fixture that points the loader at no file.
        :param monkeypatch: The pytest environment patcher.
        """
        monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-testing-credential")
        monkeypatch.setenv("FIREWORKS_API_KEY", "not-a-real-testing-credential")
        settings = load_settings(None)
        args = council_cmd.get_argparse().parse_args(["run"])
        registry = council_cmd._registry(args, settings, council_cmd._specs(args, settings))
        assert registry.roles()
        assert not any(registry.is_test_role(role) for role in registry.roles())

    def test_the_preflight_refuses_a_run_with_no_api_key(self, no_config_file: Path) -> None:
        """``isolate_environment`` removes every provider key, so no role can reach a model.

        :func:`sodbreak.cli.common.refuse_unreachable_roles` raises before the first model
        call. So this is the second guard behind ``--models test``. A developer who forgets
        the flag gets an error, not a bill.

        :param no_config_file: The fixture that points the loader at no file.
        """
        settings = load_settings(None)
        args = council_cmd.get_argparse().parse_args(["run"])
        with pytest.raises(UnreachableRolesError, match="ANTHROPIC_API_KEY"):
            council_cmd._registry(args, settings, council_cmd._specs(args, settings))

    def test_a_run_with_no_api_key_exits_before_it_opens_a_socket(
        self, capsys: pytest.CaptureFixture[str], library: Path, tree: Path
    ) -> None:
        """The command reports the problem rather than raising a traceback.

        A traceback told a developer the run failed. This names the variable to set, which
        is the thing they needed. Nothing is spent either way.
        """
        code, out, err = run(
            capsys,
            "run",
            "--target",
            TARGET_ID,
            "--members",
            "1",
            "--rounds",
            "1",
            "--library",
            str(library),
            "--root",
            str(tree),
        )
        assert code == EXIT_USAGE
        assert "ANTHROPIC_API_KEY" in err
        assert "--models test" in err
        assert out == ""


class TestTheUsageLimits:
    """A ceiling pydantic-ai cannot enforce is noise, not a guard."""

    def test_a_test_run_carries_no_cost_ceiling(self, no_config_file: Path) -> None:
        """pydantic-ai holds no price for ``TestModel``, so a cost limit warns every run."""
        settings = load_settings(None)
        args = council_cmd.get_argparse().parse_args(["run", "--models", "test"])
        assert council_cmd._limits(settings, args).cost_limit is None

    def test_a_real_run_carries_the_configured_ceiling(self, no_config_file: Path) -> None:
        settings = load_settings(None)
        args = council_cmd.get_argparse().parse_args(["run"])
        limits = council_cmd._limits(settings, args)
        assert limits.cost_limit == pytest.approx(settings.budget.council_run_usd)

    def test_the_request_limit_is_set_on_purpose(self, no_config_file: Path) -> None:
        """``UsageLimits.request_limit`` defaults to 50 even when a caller passes nothing."""
        settings = load_settings(None)
        args = council_cmd.get_argparse().parse_args(["run", "--models", "test"])
        assert council_cmd._limits(settings, args).request_limit == (
            settings.budget.act_request_limit
        )


class TestThePrintedPage:
    """The parts of the page a ``TestModel`` run cannot reach.

    ``TestModel`` answers with the lowest valid value for every field, so it returns no
    prose at all. A verdict it produces carries an empty reason, no recommendation, no
    citation, and no dissent. So the blocks that render those four things never run end to
    end, and only a hand built verdict reaches them. The same applies to a failed member,
    because a ``TestModel`` member always answers.
    """

    def _verdict(self, **overrides: Any) -> Verdict:
        """Build a verdict with every prose field filled.

        :param overrides: Fields to replace.
        :returns: The verdict.
        """
        fields: dict[str, Any] = {
            "target_id": TARGET_ID,
            "council_id": "c-1",
            "level": 3,
            "president_id": "m2",
            "reason": "The query interpolates a variable, so the level stays at three.",
            "recommendations": ["Parameterize the query.", "Add a regression test."],
            "citations": [Citation(path="src/app.py", line=12, quote=PLANTED_QUOTE)],
            "dissents": [Dissent(member_id="m3", level=1, reason="The helper is unsafe.")],
            "spread_r1": 0.8,
            "spread_final": 0.4,
            "control_delta": -2.0,
            "usage": Usage(requests=9, usd=0.0123),
        }
        fields.update(overrides)
        return Verdict(**fields)

    def _result(self, verdict: Verdict, **outcome: Any) -> AssessmentResult:
        """Wrap one verdict in an assessment result with one ballot.

        :param verdict: The verdict to print.
        :param outcome: Fields to set on the council outcome.
        :returns: The result.
        """
        ballot = Ballot(
            council_id=verdict.council_id,
            target_id=verdict.target_id,
            member_id="m1",
            role="councilor.fast",
            round=2,
            level=3,
            confidence=0.7,
            revised_from=2,
            is_control=True,
        )
        run_record = CouncilRun(
            council_id=verdict.council_id,
            target_id=verdict.target_id,
            members=3,
            rounds=2,
        )
        return AssessmentResult(
            verdict=verdict,
            pack=EvidencePack(target_id=verdict.target_id),
            outcome=CouncilOutcome(
                verdict=verdict,
                ballots=[ballot],
                run=run_record,
                events=[],
                **outcome,
            ),
        )

    def _spec(self) -> ShapeSpec:
        """Build the shape the page names.

        :returns: The spec.
        """
        return ShapeSpec(name="m3", shape=CouncilShape(members=3, rounds=2))

    def _print(self, result: AssessmentResult, capsys: pytest.CaptureFixture[str]) -> str:
        """Print one result and return the page.

        :param result: The result to print.
        :param capsys: The pytest output capture.
        :returns: The standard output text.
        """
        assert council_cmd._print_run(result, self._spec(), Path("/tmp/tree")) == EXIT_OK
        return capsys.readouterr().out

    def test_it_prints_the_reason_the_president_wrote(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        page = self._print(self._result(self._verdict()), capsys)
        assert "The query interpolates a variable" in page

    def test_it_lists_every_recommendation(self, capsys: pytest.CaptureFixture[str]) -> None:
        page = self._print(self._result(self._verdict()), capsys)
        assert "Recommendations" in page
        assert "  - Parameterize the query." in page
        assert "  - Add a regression test." in page

    def test_it_prints_each_citation_as_a_clickable_locator(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A reviewer has to reach the line, so the page prints ``path:line``."""
        page = self._print(self._result(self._verdict()), capsys)
        assert f"src/app.py:12  {PLANTED_QUOTE}" in page

    def test_it_names_every_dissent_with_its_level(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        page = self._print(self._result(self._verdict()), capsys)
        assert "Dissents" in page
        assert "m3 at level 1: The helper is unsafe." in page

    def test_it_marks_the_control_member_and_the_revision(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        page = self._print(self._result(self._verdict()), capsys)
        assert "(control)" in page
        row = next(line for line in page.splitlines() if "councilor.fast" in line)
        assert row.split()[-2] == "2"

    def test_it_prints_the_control_delta_with_its_sign(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        page = self._print(self._result(self._verdict()), capsys)
        assert "control    -2.0 levels" in page

    def test_it_reports_a_member_that_produced_no_ballot(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A silent failure would read as a smaller council, so the page says it failed."""
        result = self._result(self._verdict(), failures=["m4: the model returned no ballot"])
        page = self._print(result, capsys)
        assert "FAILED     m4: the model returned no ballot" in page

    def test_it_prints_no_president_line_without_an_election(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An aggregator of ``median`` needs no president, so the page must not claim one."""
        page = self._print(self._result(self._verdict()), capsys)
        assert "president" not in page

    def test_it_names_the_president_and_the_strategy(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        election = ElectionResult(
            president_id="m2",
            strategy=ElectionStrategy.PLURALITY,
            reason="m2 took two of three nominations.",
        )
        page = self._print(self._result(self._verdict(), election=election), capsys)
        assert "president  m2 by plurality" in page
        assert "m2 took two of three nominations." in page

    def test_an_empty_reason_leaves_no_blank_gap(self, capsys: pytest.CaptureFixture[str]) -> None:
        """``TestModel`` returns empty prose, so this is the common case rather than a rare one."""
        verdict = self._verdict(reason="", recommendations=[], citations=[], dissents=[])
        page = self._print(self._result(verdict), capsys)
        assert "\n\n\n" not in page
        assert "Recommendations" not in page

    def test_the_transcript_keys_print_only_when_a_blob_store_ran(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        result = self._result(self._verdict())
        assert "transcript" not in self._print(result, capsys)
        stored = replace(result, transcript_key="t/1.jsonl", evidence_key="e/1.json")
        page = self._print(stored, capsys)
        assert "transcript t/1.jsonl" in page
        assert "evidence   e/1.json" in page
