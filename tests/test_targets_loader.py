"""Tests for the target loader and the target registry.

Two properties carry real weight here, and both are about failing loudly.

A target file decides what a council scores. So a typo in a rubric level is a silent change
to the standard rather than a cosmetic mistake. Every test about a bad file therefore
asserts the error names the path, because a validation error with no path costs a search
through thirty files.

A registry answers "which targets are active at this maturity". That one call decides the
model bill, so the maturity ladder and the status filter get tested together.

:var VALID: A minimal target file that loads. Tests copy it and break one thing.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sodbreak.models.target import Target, TargetStatus
from sodbreak.targets import library_path
from sodbreak.targets.loader import (
    TargetFileError,
    load_directory,
    load_files,
    load_target,
    target_files,
    validate_directory,
)
from sodbreak.targets.registry import TargetRegistry, UnknownTargetError, load_registry

#: A minimal target file that loads. Tests copy it and break one thing at a time.
VALID = """---
id: {id}
title: {title}
status: {status}
description: One short sentence that says what good means.
maturity: {maturity}
tags: {tags}
references:
  - https://example.invalid/standard
evidence:
  globs: ["src/**/*.py"]
  greps: ["logger."]
  commands: []
rubric:
  1: Nothing at all.
  2: Something, and it is not wired up.
  3: Wired up, and not checked.
  4: Checked, and not enforced.
  5: Enforced, and a test proves it.
---

## Intent

The body a council reads.
"""


def write_target(
    directory: Path,
    target_id: str,
    *,
    title: str | None = None,
    status: str = "Enforced",
    maturity: int = 1,
    tags: str = "[quality]",
    stem: str | None = None,
) -> Path:
    """Write one valid target file and return its path.

    :param directory: Where to write.
    :param target_id: The id to put in the frontmatter.
    :param title: The title. ``None`` derives one from the id.
    :param status: The status value.
    :param maturity: The maturity value.
    :param tags: The tags, as a YAML flow sequence.
    :param stem: The file stem. ``None`` uses the id, which is the valid case.
    :returns: The written path.
    """
    path = directory / f"{stem or target_id}.md"
    path.write_text(
        VALID.format(
            id=target_id,
            title=title or target_id.replace("-", " ").capitalize(),
            status=status,
            maturity=maturity,
            tags=tags,
        ),
        encoding="utf-8",
    )
    return path


@pytest.fixture
def library(tmp_path: Path) -> Path:
    """Write a four file library covering every status and two maturity bands.

    :param tmp_path: A per test temporary directory.
    :returns: The directory holding the files.
    """
    root = tmp_path / "library"
    root.mkdir()
    write_target(root, "alpha-one", maturity=1, tags="[style, quality]")
    write_target(root, "beta-two", maturity=4, tags="[security]")
    write_target(root, "gamma-three", maturity=2, status="Draft", tags="[security]")
    write_target(root, "delta-four", maturity=1, status="Retired", tags="[style]")
    (root / "README.md").write_text("Explains the directory to a person.\n", encoding="utf-8")
    return root


class TestLoadOneFile:
    """One file in, one validated target out, or one error naming the path."""

    def test_a_valid_file_loads(self, tmp_path: Path) -> None:
        path = write_target(tmp_path, "alpha-one", maturity=3)
        target = load_target(path)
        assert isinstance(target, Target)
        assert target.id == "alpha-one"
        assert target.maturity == 3
        assert target.status is TargetStatus.ENFORCED
        assert target.evidence.globs == ["src/**/*.py"]
        assert target.anchor(5).startswith("Enforced")

    def test_the_loader_fills_the_body_and_the_source_path(self, tmp_path: Path) -> None:
        """A council reads the body, and an error message needs the path."""
        path = write_target(tmp_path, "alpha-one")
        target = load_target(path)
        assert target.source_path == path
        assert "The body a council reads." in target.body
        assert not target.body.startswith("\n")

    def test_a_missing_file_names_the_path(self, tmp_path: Path) -> None:
        with pytest.raises(TargetFileError, match="cannot read target file"):
            load_target(tmp_path / "absent.md")

    def test_malformed_yaml_names_the_path(self, tmp_path: Path) -> None:
        path = tmp_path / "broken.md"
        path.write_text("---\nid: [unclosed\n---\nbody\n", encoding="utf-8")
        with pytest.raises(TargetFileError, match="cannot parse the frontmatter"):
            load_target(path)

    def test_a_file_with_no_frontmatter_is_refused(self, tmp_path: Path) -> None:
        path = tmp_path / "prose.md"
        path.write_text("# Just a document\n\nNo frontmatter at all.\n", encoding="utf-8")
        with pytest.raises(TargetFileError, match="no usable frontmatter"):
            load_target(path)

    def test_a_yaml_list_is_refused(self, tmp_path: Path) -> None:
        """`frontmatter` returns an empty mapping for a list, so one check covers both."""
        path = tmp_path / "listy.md"
        path.write_text("---\n- one\n- two\n---\nbody\n", encoding="utf-8")
        with pytest.raises(TargetFileError, match="no usable frontmatter"):
            load_target(path)

    def test_a_missing_rubric_level_names_the_field(self, tmp_path: Path) -> None:
        """The whole point of the rubric is that every level names its own evidence."""
        path = write_target(tmp_path, "alpha-one")
        text = path.read_text(encoding="utf-8").replace(
            "  5: Enforced, and a test proves it.\n", ""
        )
        path.write_text(text, encoding="utf-8")
        with pytest.raises(TargetFileError, match=r"rubric: .*missing an anchor for level"):
            load_target(path)

    def test_a_bad_id_shape_is_refused(self, tmp_path: Path) -> None:
        path = write_target(tmp_path, "Alpha One", stem="alpha-one")
        with pytest.raises(TargetFileError, match="id: String should match pattern"):
            load_target(path)

    def test_an_id_that_disagrees_with_the_file_name_is_refused(self, tmp_path: Path) -> None:
        """A list and a diff have to agree, so the id follows the file name."""
        path = write_target(tmp_path, "alpha-one", stem="beta-two")
        with pytest.raises(TargetFileError, match="declares the id 'alpha-one'"):
            load_target(path)


class TestScanADirectory:
    """The scan stays shallow, and it skips the file a person wrote for a person."""

    def test_the_scan_skips_a_readme(self, library: Path) -> None:
        names = [path.name for path in target_files(library)]
        assert "README.md" not in names
        assert len(names) == 4

    def test_the_scan_returns_name_order(self, library: Path) -> None:
        names = [path.name for path in target_files(library)]
        assert names == sorted(names)

    def test_the_scan_ignores_a_nested_directory(self, library: Path) -> None:
        """A library stays flat. A nested one invites two files with one id."""
        nested = library / "deeper"
        nested.mkdir()
        write_target(nested, "epsilon-five")
        assert "epsilon-five.md" not in [path.name for path in target_files(library)]

    def test_a_path_that_is_not_a_directory_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(TargetFileError, match="is not a directory"):
            target_files(tmp_path / "absent")


class TestLoadAWholeDirectory:
    """The load is all or nothing, because a partial library scores a different standard."""

    def test_every_file_loads_in_id_order(self, library: Path) -> None:
        targets = load_directory(library)
        assert [target.id for target in targets] == [
            "alpha-one",
            "beta-two",
            "delta-four",
            "gamma-three",
        ]

    def test_one_bad_file_fails_the_whole_load(self, library: Path) -> None:
        (library / "broken.md").write_text("---\nid: [unclosed\n---\n", encoding="utf-8")
        with pytest.raises(TargetFileError, match=r"broken.md"):
            load_directory(library)

    def test_a_copied_file_fails_on_the_id_rather_than_the_duplicate(self, library: Path) -> None:
        """The id has to match the stem, so a copy fails before the duplicate check.

        The duplicate check in :func:`load_directory` is defense in depth. A directory scan
        cannot reach it, because two files in one directory cannot share a stem.
        """
        write_target(library, "alpha-one", stem="alpha-one-copy")
        with pytest.raises(TargetFileError, match="declares the id 'alpha-one'"):
            load_directory(library)

    def test_an_explicit_file_list_loads(self, library: Path) -> None:
        targets = load_files([library / "beta-two.md", library / "alpha-one.md"])
        assert [target.id for target in targets] == ["alpha-one", "beta-two"]

    def test_an_explicit_file_list_rejects_a_duplicate(self, library: Path) -> None:
        path = library / "alpha-one.md"
        with pytest.raises(TargetFileError, match="two files declare the target id"):
            load_files([path, path])


class TestValidateADirectory:
    """``sodbreak targets validate`` reports every bad file in one run."""

    def test_a_clean_library_reports_no_error(self, library: Path) -> None:
        results = validate_directory(library)
        assert len(results) == 4
        assert all(error is None for _, _, error in results)
        assert all(target is not None for _, target, _ in results)

    def test_every_bad_file_appears_in_one_run(self, library: Path) -> None:
        """A person fixing a library wants the whole list, not the first entry."""
        (library / "one-bad.md").write_text("---\nid: [unclosed\n---\n", encoding="utf-8")
        (library / "two-bad.md").write_text("# no frontmatter\n", encoding="utf-8")
        results = validate_directory(library)
        failed = {path.name for path, _, error in results if error}
        assert failed == {"one-bad.md", "two-bad.md"}
        assert len(results) == 6

    def test_a_bad_file_carries_no_target(self, library: Path) -> None:
        (library / "one-bad.md").write_text("# no frontmatter\n", encoding="utf-8")
        results = validate_directory(library)
        bad = [entry for entry in results if entry[0].name == "one-bad.md"]
        assert bad[0][1] is None
        assert "no usable frontmatter" in str(bad[0][2])

    def test_a_path_that_is_not_a_directory_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(TargetFileError, match="is not a directory"):
            validate_directory(tmp_path / "absent")


class TestTheRegistry:
    """The registry answers the questions the loop asks, and nothing else."""

    @pytest.fixture
    def registry(self, library: Path) -> TargetRegistry:
        """Load the four file fixture library.

        :param library: The fixture directory.
        :returns: The loaded registry.
        """
        return load_registry(library)

    def test_the_registry_holds_every_file(self, registry: TargetRegistry) -> None:
        assert len(registry) == 4
        assert registry.ids() == ["alpha-one", "beta-two", "delta-four", "gamma-three"]
        assert [target.id for target in registry] == registry.ids()

    def test_membership_reads_an_id(self, registry: TargetRegistry) -> None:
        assert "alpha-one" in registry
        assert "absent-one" not in registry

    def test_get_returns_the_target(self, registry: TargetRegistry) -> None:
        assert registry.get("beta-two").maturity == 4

    def test_an_unknown_id_suggests_the_family(self, registry: TargetRegistry) -> None:
        """A target id is a hyphenated path, so a shared prefix finds the family."""
        with pytest.raises(UnknownTargetError, match="Near matches: alpha-one"):
            registry.get("alpha-nine")

    def test_an_unknown_id_with_no_near_match_reports_the_count(
        self, registry: TargetRegistry
    ) -> None:
        with pytest.raises(UnknownTargetError, match="holds 4 targets"):
            registry.get("nothing-like-it")

    def test_two_targets_under_one_id_are_refused(self, library: Path) -> None:
        targets = load_directory(library)
        with pytest.raises(ValueError, match="two targets share the id"):
            TargetRegistry([*targets, targets[0]])

    def test_an_empty_directory_is_refused(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        with pytest.raises(TargetFileError, match="holds no target file"):
            load_registry(empty)


class TestWhichTargetsRun:
    """The maturity ladder is the cost control, so it gets its own class."""

    @pytest.fixture
    def registry(self, library: Path) -> TargetRegistry:
        """Load the four file fixture library.

        :param library: The fixture directory.
        :returns: The loaded registry.
        """
        return load_registry(library)

    def test_a_low_maturity_activates_few_targets(self, registry: TargetRegistry) -> None:
        assert [target.id for target in registry.active(1)] == ["alpha-one"]

    def test_raising_maturity_activates_more(self, registry: TargetRegistry) -> None:
        assert [target.id for target in registry.active(4)] == ["alpha-one", "beta-two"]

    def test_a_draft_target_never_runs(self, registry: TargetRegistry) -> None:
        """``gamma-three`` sits at maturity 2 and stays out at every maturity."""
        assert "gamma-three" not in [target.id for target in registry.active(10)]

    def test_a_retired_target_never_runs(self, registry: TargetRegistry) -> None:
        assert "delta-four" not in [target.id for target in registry.active(10)]

    def test_enforced_ignores_maturity(self, registry: TargetRegistry) -> None:
        assert [target.id for target in registry.enforced()] == ["alpha-one", "beta-two"]


class TestFilterAndReport:
    """The filters the CLI and the dashboard read."""

    @pytest.fixture
    def registry(self, library: Path) -> TargetRegistry:
        """Load the four file fixture library.

        :param library: The fixture directory.
        :returns: The loaded registry.
        """
        return load_registry(library)

    def test_a_tag_match_is_a_union(self, registry: TargetRegistry) -> None:
        """A sweep asks for the security targets or the style targets, never for both."""
        found = [target.id for target in registry.by_tag("style", "security")]
        assert found == ["alpha-one", "beta-two", "delta-four", "gamma-three"]

    def test_one_tag_selects_one_family(self, registry: TargetRegistry) -> None:
        assert [target.id for target in registry.by_tag("security")] == [
            "beta-two",
            "gamma-three",
        ]

    def test_a_tag_match_ignores_case_and_padding(self, registry: TargetRegistry) -> None:
        assert [target.id for target in registry.by_tag("  SECURITY ")] == [
            "beta-two",
            "gamma-three",
        ]

    def test_no_tag_matches_nothing(self, registry: TargetRegistry) -> None:
        """An empty filter means the caller passed nothing, not "match everything"."""
        assert registry.by_tag() == []
        assert registry.by_tag("   ") == []

    def test_the_bands_hold_only_enforced_targets(self, registry: TargetRegistry) -> None:
        """The dashboard plots a score per band, so a promotion reads as a new band."""
        bands = registry.by_maturity()
        assert list(bands) == [1, 4]
        assert [target.id for target in bands[1]] == ["alpha-one"]

    def test_the_tag_count_orders_by_count_then_name(self, registry: TargetRegistry) -> None:
        assert list(registry.tags()) == ["security", "style", "quality"]
        assert registry.tags() == {"security": 2, "style": 2, "quality": 1}

    def test_the_summary_reports_the_library_at_a_glance(self, registry: TargetRegistry) -> None:
        summary = registry.summary()
        assert summary["targets"] == 4
        assert summary["status"] == {"Draft": 1, "Enforced": 2, "Retired": 1}
        assert summary["maturity"] == {1: 1, 4: 1}


class TestTheShippedLibraryLoads:
    """The default path. ``load_registry(None)`` reads the package data."""

    def test_the_default_directory_is_the_shipped_library(self) -> None:
        assert load_registry(None).ids() == load_registry(library_path()).ids()

    def test_the_shipped_library_is_not_empty(self) -> None:
        assert len(load_registry(None)) > 20
