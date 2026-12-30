"""Tests for the two seams a project's target overrides use.

:func:`sodbreak.targets.loader.parse_target` reads text the way :func:`load_target` reads a
file, so an override meets the same rules. :meth:`sodbreak.targets.registry.TargetRegistry
.overlay` lays a project's targets over the shipped library without touching it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sodbreak.targets.loader import TargetFileError, load_target, parse_target
from sodbreak.targets.registry import TargetRegistry, load_registry

SOURCE = """---
id: {id}
title: {title}
description: A target supplied as text.
maturity: {maturity}
tags: [House]
rubric:
  1: nothing
  2: a little
  3: some
  4: most
  5: all
---

Read the code.
"""


def source(target_id: str = "house-rule", *, title: str = "House", maturity: int = 1) -> str:
    return SOURCE.format(id=target_id, title=title, maturity=maturity)


class TestParseTarget:
    def test_text_parses_like_a_file(self, tmp_path: Path) -> None:
        path = tmp_path / "house-rule.md"
        path.write_text(source(), encoding="utf-8")
        from_file = load_target(path)
        from_text = parse_target(source(), "an override")
        assert from_text.model_dump(exclude={"source_path"}) == from_file.model_dump(
            exclude={"source_path"}
        )

    def test_a_string_origin_leaves_the_source_path_empty(self) -> None:
        assert parse_target(source(), "an override").source_path is None

    def test_a_path_origin_fills_the_source_path(self, tmp_path: Path) -> None:
        path = tmp_path / "house-rule.md"
        assert parse_target(source(), path).source_path == path

    def test_the_body_is_stripped_and_the_tags_lower_cased(self) -> None:
        target = parse_target(source(), "x")
        assert target.body == "Read the code."
        assert target.tags == ["house"]

    def test_the_error_names_the_origin(self) -> None:
        with pytest.raises(TargetFileError, match="alpha override"):
            parse_target("---\nid: house-rule\ntitle: T\n---\nbody\n", "alpha override")

    def test_no_frontmatter_is_refused(self) -> None:
        with pytest.raises(TargetFileError, match="no usable frontmatter"):
            parse_target("just prose\n", "x")

    def test_a_bad_rubric_is_refused(self) -> None:
        text = source().replace("  5: all\n", "")
        with pytest.raises(TargetFileError, match="rubric"):
            parse_target(text, "x")

    def test_unparseable_yaml_is_refused(self) -> None:
        with pytest.raises(TargetFileError, match="cannot parse"):
            parse_target("---\nid: [unclosed\n---\n", "x")

    def test_load_target_still_checks_the_file_name(self, tmp_path: Path) -> None:
        path = tmp_path / "other-name.md"
        path.write_text(source(), encoding="utf-8")
        with pytest.raises(TargetFileError, match="file name"):
            load_target(path)


class TestOverlay:
    @pytest.fixture
    def library(self) -> TargetRegistry:
        return load_registry()

    def test_a_new_id_is_added(self, library: TargetRegistry) -> None:
        merged = library.overlay([parse_target(source(), "x")])
        assert "house-rule" in merged
        assert len(merged) == len(library) + 1

    def test_a_known_id_is_replaced(self, library: TargetRegistry) -> None:
        shipped = library.ids()[0]
        merged = library.overlay([parse_target(source(shipped, title="Replaced"), "x")])
        assert merged.get(shipped).title == "Replaced"
        assert len(merged) == len(library)

    def test_a_disabled_id_drops_out(self, library: TargetRegistry) -> None:
        shipped = library.ids()[0]
        merged = library.overlay([], disabled=[shipped])
        assert shipped not in merged
        assert len(merged) == len(library) - 1

    def test_a_disabled_id_beats_an_override(self, library: TargetRegistry) -> None:
        shipped = library.ids()[0]
        merged = library.overlay([parse_target(source(shipped), "x")], disabled=[shipped])
        assert shipped not in merged

    def test_the_original_is_untouched(self, library: TargetRegistry) -> None:
        before = library.ids()
        shipped = before[0]
        library.overlay([parse_target(source(), "x")], disabled=[shipped])
        assert library.ids() == before
        assert shipped in library

    def test_the_result_sorts_by_id(self, library: TargetRegistry) -> None:
        merged = library.overlay([parse_target(source("aaa-first"), "x")])
        assert merged.ids() == sorted(merged.ids())
        assert merged.ids()[0] == "aaa-first"

    def test_an_unknown_disabled_id_is_harmless(self, library: TargetRegistry) -> None:
        assert len(library.overlay([], disabled=["never-existed"])) == len(library)
