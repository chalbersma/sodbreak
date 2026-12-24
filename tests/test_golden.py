"""Tests for the labeled golden set and the review gate.

The set is the ground truth the council experiment rests on. So two kinds of test live here,
and they guard different things.

The first kind guards the loader. A label that loads wrongly is worse than a label that
fails to load, because a wrong label marks a correct council wrong and the sweep reports it
as a result. The citation checks carry the most weight, since a citation that names no line
would corrupt the citation accuracy column rather than fail.

The second kind guards the set itself. Every case has to name a target the shipped library
holds, every planted case has to name the evidence, and every case has to stay unreviewed
until a human reads it. That last one is the gate, and it is a real assertion rather than a
formality.

:var CASE: A minimal case file that loads. Tests copy it and break one thing.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sodbreak.golden import (
    PLACEHOLDERS,
    CaseKind,
    Citation,
    GoldenCase,
    GoldenFileError,
    GoldenSet,
    UnknownCaseError,
    case_files,
    load_case,
    load_cases,
    load_golden_set,
    parse_files,
    render,
)
from sodbreak.models.score import ComplianceStatus
from sodbreak.targets.registry import load_registry

#: A minimal case file that loads. Tests copy it and break one thing at a time.
CASE = """---
id: {id}
target_id: {target_id}
kind: {kind}
expected_level: {level}
expected_status: {status}
summary: One line a reviewer reads first.
labeled_by: {labeled_by}
reviewed: {reviewed}
{citations}---

## Why this label

The reasoning a reviewer checks.

## Files

### `app/db.py`
```python
def read(status):
    return query("SELECT id FROM cycles WHERE status = %s", (status,))
```

### `app/web.py`
```python
from app.db import read
```
"""

#: The citation block the valid case carries.
ONE_CITATION = """citations:
  - path: app/db.py
    quote: return query(
"""

#: The citation block a clean case carries. An empty list, not a missing key.
NO_CITATION = "citations: []\n"


def citing(path: str, quote: str) -> str:
    """Build a one entry citation block.

    :param path: The file the citation names.
    :param quote: The text the citation quotes.
    :returns: The YAML block, already indented.
    """
    return f"citations:\n  - path: {path}\n    quote: {quote}\n"


def write_case(
    directory: Path,
    case_id: str,
    *,
    target_id: str = "owasp-a05-injection",
    kind: str = "planted",
    level: int = 1,
    status: str = "fail",
    labeled_by: str = "claude-opus-5",
    reviewed: str = "false",
    citations: str = ONE_CITATION,
    stem: str | None = None,
) -> Path:
    """Write one valid case file and return its path.

    :param directory: Where to write.
    :param case_id: The id to put in the frontmatter.
    :param target_id: The target the case scores against.
    :param kind: ``clean``, ``planted``, or ``near-miss``.
    :param level: The expected rubric level.
    :param status: The expected compliance status.
    :param labeled_by: Who or what wrote the label.
    :param reviewed: The review flag, as a YAML scalar.
    :param citations: The citation block, already indented.
    :param stem: The file stem. ``None`` uses the id, which is the valid case.
    :returns: The written path.
    """
    path = directory / f"{stem or case_id}.md"
    path.write_text(
        CASE.format(
            id=case_id,
            target_id=target_id,
            kind=kind,
            level=level,
            status=status,
            labeled_by=labeled_by,
            reviewed=reviewed,
            citations=citations,
        ),
        encoding="utf-8",
    )
    return path


@pytest.fixture
def cases(tmp_path: Path) -> Path:
    """Write a three case set covering all three groups.

    :param tmp_path: A per test temporary directory.
    :returns: The directory holding the files.
    """
    root = tmp_path / "golden"
    root.mkdir()
    write_case(root, "one-planted")
    write_case(root, "two-clean", kind="clean", level=4, status="pass", citations=NO_CITATION)
    write_case(
        root,
        "three-near-miss",
        kind="near-miss",
        level=2,
        target_id="api-authn-authz",
        labeled_by="a-person",
        reviewed="true",
    )
    (root / "README.md").write_text("Explains the set to a reviewer.\n", encoding="utf-8")
    return root


class TestLoadOneCase:
    """One file in, one validated label out, or one error naming the path."""

    def test_a_valid_case_loads(self, tmp_path: Path) -> None:
        case = load_case(write_case(tmp_path, "one-planted"))
        assert case.id == "one-planted"
        assert case.kind is CaseKind.PLANTED
        assert case.expected_level == 1
        assert case.expected_status is ComplianceStatus.FAIL
        assert case.reviewed is False
        assert case.source_path is not None

    def test_the_tree_comes_out_of_the_body(self, tmp_path: Path) -> None:
        """A reviewer reads twenty-five of these, so the files sit in fenced blocks."""
        case = load_case(write_case(tmp_path, "one-planted"))
        assert sorted(case.files) == ["app/db.py", "app/web.py"]
        assert case.files["app/db.py"].startswith("def read(status):")
        assert "## Why this label" in case.body

    def test_the_expected_level_maps_to_a_score(self, tmp_path: Path) -> None:
        """The dashboard and the promotion rule want one number, derived not asked for."""
        clean = load_case(
            write_case(tmp_path, "two-clean", kind="clean", level=5, citations=NO_CITATION)
        )
        assert clean.expected_score == 100

    def test_a_missing_file_names_the_path(self, tmp_path: Path) -> None:
        with pytest.raises(GoldenFileError, match="cannot read case file"):
            load_case(tmp_path / "absent.md")

    def test_malformed_yaml_names_the_path(self, tmp_path: Path) -> None:
        path = tmp_path / "broken.md"
        path.write_text("---\nid: [unclosed\n---\nbody\n", encoding="utf-8")
        with pytest.raises(GoldenFileError, match="cannot parse the frontmatter"):
            load_case(path)

    def test_a_file_with_no_frontmatter_is_refused(self, tmp_path: Path) -> None:
        path = tmp_path / "prose.md"
        path.write_text("# A document with no label\n", encoding="utf-8")
        with pytest.raises(GoldenFileError, match="no usable frontmatter"):
            load_case(path)

    def test_a_missing_field_names_the_field(self, tmp_path: Path) -> None:
        path = write_case(tmp_path, "one-planted")
        text = path.read_text(encoding="utf-8").replace("labeled_by: claude-opus-5\n", "")
        path.write_text(text, encoding="utf-8")
        with pytest.raises(GoldenFileError, match="labeled_by: Field required"):
            load_case(path)

    def test_an_id_that_disagrees_with_the_file_name_is_refused(self, tmp_path: Path) -> None:
        """A sweep result and a diff have to agree, so the id follows the file name."""
        path = write_case(tmp_path, "one-planted", stem="other-name")
        with pytest.raises(GoldenFileError, match="declares the id 'one-planted'"):
            load_case(path)

    def test_a_bad_placeholder_fails_at_load(self, tmp_path: Path) -> None:
        """A sweep that finds this halfway through a grid has already spent the money."""
        path = write_case(tmp_path, "one-planted")
        text = path.read_text(encoding="utf-8").replace(
            "from app.db import read", "TOKEN = '{{fake_nonsense}}'"
        )
        path.write_text(text, encoding="utf-8")
        with pytest.raises(GoldenFileError, match="unknown placeholders: fake_nonsense"):
            load_case(path)


class TestTheCaseTree:
    """A case materializes onto disk, so the paths get checked before anything writes."""

    def test_a_case_needs_at_least_one_file(self, tmp_path: Path) -> None:
        path = tmp_path / "empty-tree.md"
        path.write_text(
            CASE.format(
                id="empty-tree",
                target_id="owasp-a05-injection",
                kind="clean",
                level=4,
                status="pass",
                labeled_by="claude-opus-5",
                reviewed="false",
                citations=NO_CITATION,
            ).split("## Files")[0],
            encoding="utf-8",
        )
        with pytest.raises(GoldenFileError, match="a case needs at least one file"):
            load_case(path)

    def test_an_absolute_path_is_refused(self) -> None:
        with pytest.raises(ValueError, match="stay inside the case tree"):
            GoldenCase.model_validate(
                {
                    "id": "bad-path",
                    "target_id": "owasp-a05-injection",
                    "kind": "clean",
                    "expected_level": 4,
                    "expected_status": "pass",
                    "summary": "One line a reviewer reads.",
                    "labeled_by": "a-person",
                    "files": {"/etc/passwd": "root\n"},
                }
            )

    def test_a_path_that_walks_upward_is_refused(self) -> None:
        with pytest.raises(ValueError, match="stay inside the case tree"):
            GoldenCase.model_validate(
                {
                    "id": "bad-path",
                    "target_id": "owasp-a05-injection",
                    "kind": "clean",
                    "expected_level": 4,
                    "expected_status": "pass",
                    "summary": "One line a reviewer reads.",
                    "labeled_by": "a-person",
                    "files": {"../../escape.py": "x = 1\n"},
                }
            )

    def test_an_empty_path_is_refused(self) -> None:
        with pytest.raises(ValueError, match="a file path is empty"):
            GoldenCase.model_validate(
                {
                    "id": "bad-path",
                    "target_id": "owasp-a05-injection",
                    "kind": "clean",
                    "expected_level": 4,
                    "expected_status": "pass",
                    "summary": "One line a reviewer reads.",
                    "labeled_by": "a-person",
                    "files": {"  ": "x = 1\n"},
                }
            )

    def test_two_blocks_under_one_path_are_refused(self) -> None:
        body = "### `app/db.py`\n```python\none\n```\n\n### `app/db.py`\n```python\ntwo\n```\n"
        with pytest.raises(GoldenFileError, match="two blocks declare the file"):
            parse_files(body)

    def test_a_fence_with_no_language_still_parses(self) -> None:
        files = parse_files("### `notes.txt`\n```\nplain text\n```\n")
        assert files == {"notes.txt": "plain text\n"}

    def test_a_lower_heading_level_is_not_a_file(self) -> None:
        """Only a level three heading names a file, so the prose headings stay prose."""
        assert parse_files("## Files\n```python\nx = 1\n```\n") == {}


class TestCitations:
    """The citation carries a quote. The line is derived, which removes an error class."""

    def test_the_line_comes_from_the_quote(self, tmp_path: Path) -> None:
        case = load_case(write_case(tmp_path, "one-planted"))
        assert case.cited_lines() == [("app/db.py", 2, "return query(")]

    def test_the_match_ignores_the_indentation(self, tmp_path: Path) -> None:
        """A case file does not have to reproduce the leading whitespace exactly."""
        case = load_case(write_case(tmp_path, "one-planted"))
        assert case.citation_line(case.citations[0]) == 2

    def test_a_planted_case_needs_a_citation(self, tmp_path: Path) -> None:
        """Without the line, a planted case measures what a clean case measures."""
        path = write_case(tmp_path, "one-planted", citations=NO_CITATION)
        with pytest.raises(GoldenFileError, match="a planted case needs at least one"):
            load_case(path)

    def test_a_clean_case_needs_no_citation(self, tmp_path: Path) -> None:
        case = load_case(
            write_case(tmp_path, "two-clean", kind="clean", level=4, citations=NO_CITATION)
        )
        assert case.cited_lines() == []

    def test_a_citation_outside_the_tree_is_refused(self, tmp_path: Path) -> None:
        citations = citing("app/absent.py", "return query(")
        path = write_case(tmp_path, "one-planted", citations=citations)
        with pytest.raises(GoldenFileError, match="the case tree does not hold it"):
            load_case(path)

    def test_a_quote_that_appears_nowhere_is_refused(self, tmp_path: Path) -> None:
        citations = citing("app/db.py", "execute(sql)")
        path = write_case(tmp_path, "one-planted", citations=citations)
        with pytest.raises(GoldenFileError, match=r"quote does not appear in app/db\.py"):
            load_case(path)

    def test_a_quote_on_two_lines_is_refused(self, tmp_path: Path) -> None:
        """A quote that matches twice cannot identify a line, so it fails loudly."""
        citations = citing("app/db.py", "status")
        path = write_case(tmp_path, "one-planted", citations=citations)
        with pytest.raises(GoldenFileError, match=r"appears on 2 lines"):
            load_case(path)

    def test_a_short_quote_is_refused(self) -> None:
        with pytest.raises(ValueError, match="at least 3 characters"):
            Citation(path="app/db.py", quote="x")

    def test_the_line_lookup_refuses_an_ambiguous_quote(self, tmp_path: Path) -> None:
        """Validation rules this out at load, so the guard needs a mutated case."""
        case = load_case(write_case(tmp_path, "one-planted"))
        case.files["app/db.py"] = "return query(\nreturn query(\n"
        with pytest.raises(ValueError, match="matches 2 lines"):
            case.citation_line(case.citations[0])


class TestPlaceholders:
    """A fake credential joins at runtime, so no scanner-shaped string reaches the history."""

    def test_a_known_placeholder_substitutes(self) -> None:
        rendered = render("KEY={{fake_aws_key_id}}\n", "one-planted")
        assert rendered == f"KEY={PLACEHOLDERS['fake_aws_key_id']}\n"

    def test_an_unknown_placeholder_names_the_known_ones(self) -> None:
        with pytest.raises(GoldenFileError, match="The known ones are: fake_aws_key_id"):
            render("KEY={{fake_nonsense}}\n", "one-planted")

    def test_the_fake_key_looks_like_a_real_one(self) -> None:
        """A planted case only exercises a scanner when the shape matches."""
        assert PLACEHOLDERS["fake_aws_key_id"].startswith("AKIA")
        assert len(PLACEHOLDERS["fake_aws_key_id"]) == 20
        assert len(PLACEHOLDERS["fake_aws_secret"]) == 40

    def test_content_with_no_placeholder_passes_through(self) -> None:
        assert render("x = 1\n") == "x = 1\n"


class TestMaterialize:
    """A sweep writes the tree to a temporary directory and points a council at it."""

    def test_it_writes_every_file(self, tmp_path: Path) -> None:
        case = load_case(write_case(tmp_path, "one-planted"))
        root = case.materialize(tmp_path / "work")
        assert (root / "app" / "db.py").read_text(encoding="utf-8").startswith("def read")
        assert (root / "app" / "web.py").exists()

    def test_it_renders_the_placeholders_on_the_way_out(self, tmp_path: Path) -> None:
        path = write_case(tmp_path, "one-planted")
        text = path.read_text(encoding="utf-8").replace(
            "from app.db import read", "KEY = '{{fake_aws_key_id}}'"
        )
        path.write_text(text, encoding="utf-8")
        case = load_case(path)
        root = case.materialize(tmp_path / "work")
        written = (root / "app" / "web.py").read_text(encoding="utf-8")
        assert "{{" not in written
        assert PLACEHOLDERS["fake_aws_key_id"] in written

    def test_the_raw_tree_keeps_the_placeholder(self, tmp_path: Path) -> None:
        """The citation check runs against the raw content, so the quote holds the token."""
        path = write_case(tmp_path, "one-planted")
        text = path.read_text(encoding="utf-8").replace(
            "from app.db import read", "KEY = '{{fake_aws_key_id}}'"
        )
        path.write_text(text, encoding="utf-8")
        case = load_case(path)
        assert "{{fake_aws_key_id}}" in case.files["app/web.py"]


class TestScanADirectory:
    """The scan skips the file a person wrote for a person."""

    def test_the_scan_skips_a_readme(self, cases: Path) -> None:
        names = [path.name for path in case_files(cases)]
        assert "README.md" not in names
        assert len(names) == 3

    def test_a_path_that_is_not_a_directory_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(GoldenFileError, match="is not a directory"):
            case_files(tmp_path / "absent")

    def test_an_empty_directory_is_refused(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        with pytest.raises(GoldenFileError, match="holds no case file"):
            load_golden_set(empty)

    def test_one_bad_case_fails_the_whole_load(self, cases: Path) -> None:
        (cases / "broken.md").write_text("# no frontmatter\n", encoding="utf-8")
        with pytest.raises(GoldenFileError, match=r"broken.md"):
            load_golden_set(cases)

    def test_a_named_file_list_loads(self, cases: Path) -> None:
        """A sweep may run the cases a reviewer just changed, rather than all of them."""
        named = load_cases([cases / "two-clean.md", cases / "one-planted.md"])
        assert named.ids() == ["one-planted", "two-clean"]

    def test_a_named_file_list_rejects_a_duplicate(self, cases: Path) -> None:
        path = cases / "one-planted.md"
        with pytest.raises(GoldenFileError, match="two cases share the id"):
            load_cases([path, path])


class TestTheSet:
    """The set answers the questions a sweep asks."""

    @pytest.fixture
    def golden(self, cases: Path) -> GoldenSet:
        """Load the three case fixture set.

        :param cases: The fixture directory.
        :returns: The loaded set.
        """
        return load_golden_set(cases)

    def test_the_set_holds_every_case_in_id_order(self, golden: GoldenSet) -> None:
        assert golden.ids() == ["one-planted", "three-near-miss", "two-clean"]
        assert [case.id for case in golden] == golden.ids()
        assert len(golden) == 3

    def test_membership_reads_an_id(self, golden: GoldenSet) -> None:
        assert "one-planted" in golden
        assert "absent-case" not in golden

    def test_get_returns_the_case(self, golden: GoldenSet) -> None:
        assert golden.get("two-clean").kind is CaseKind.CLEAN

    def test_an_unknown_id_reports_the_count(self, golden: GoldenSet) -> None:
        with pytest.raises(UnknownCaseError, match="holds 3 cases"):
            golden.get("absent-case")

    def test_two_cases_under_one_id_are_refused(self, golden: GoldenSet) -> None:
        with pytest.raises(ValueError, match="two cases share the id"):
            GoldenSet([*golden, golden.get("one-planted")])

    def test_it_groups_by_target(self, golden: GoldenSet) -> None:
        found = golden.by_target("owasp-a05-injection")
        assert [case.id for case in found] == ["one-planted", "two-clean"]

    def test_it_groups_by_kind(self, golden: GoldenSet) -> None:
        assert [case.id for case in golden.by_kind(CaseKind.CLEAN)] == ["two-clean"]

    def test_it_lists_the_targets_it_covers(self, golden: GoldenSet) -> None:
        assert golden.target_ids() == ["api-authn-authz", "owasp-a05-injection"]

    def test_the_summary_reports_the_set_at_a_glance(self, golden: GoldenSet) -> None:
        assert golden.summary() == {
            "cases": 3,
            "kind": {"clean": 1, "near-miss": 1, "planted": 1},
            "targets": 2,
            "reviewed": 1,
            "unreviewed": 2,
        }

    def test_an_unknown_target_is_reported_against_the_registry(
        self, golden: GoldenSet, tmp_path: Path
    ) -> None:
        """A case cannot validate this itself, because a project may swap the library."""
        from test_targets_loader import write_target

        small = tmp_path / "library"
        small.mkdir()
        write_target(small, "api-authn-authz")
        assert golden.unknown_targets(load_registry(small)) == [
            ("one-planted", "owasp-a05-injection"),
            ("two-clean", "owasp-a05-injection"),
        ]


class TestTheReviewGate:
    """The gate keeps one model's judgment from quietly becoming the benchmark."""

    def test_an_unreviewed_set_names_the_count_and_the_labeler(self, cases: Path) -> None:
        golden = load_golden_set(cases)
        banner = golden.review_banner()
        assert banner is not None
        assert "2 of 3 golden cases carry reviewed: false" in banner
        assert "claude-opus-5" in banner
        assert "smoke test" in banner

    def test_an_unreviewed_set_may_not_write_a_result(self, cases: Path) -> None:
        assert load_golden_set(cases).may_write_results() is False

    def test_a_reviewed_set_writes_no_banner(self, cases: Path) -> None:
        for path in case_files(cases):
            text = path.read_text(encoding="utf-8").replace("reviewed: false", "reviewed: true")
            path.write_text(text, encoding="utf-8")
        golden = load_golden_set(cases)
        assert golden.review_banner() is None
        assert golden.unreviewed_ids() == []
        assert golden.may_write_results() is True

    def test_the_gate_can_be_turned_off_for_a_local_experiment(self, cases: Path) -> None:
        """A local run may ignore the gate. A recorded result may not."""
        assert load_golden_set(cases).may_write_results(require_reviewed=False) is True


@pytest.fixture(scope="module")
def shipped() -> GoldenSet:
    """Load the shipped cases in ``tests/golden`` once for the module.

    The load reads twenty-five files and every tree inside them. A per test load would
    repeat that work for no gain, because nothing here mutates the set.

    :returns: The loaded set.
    """
    return load_golden_set(Path(__file__).resolve().parent / "golden")


@pytest.mark.golden
class TestTheShippedSet:
    """The real twenty-five cases. These assertions are about the set, not the loader."""

    def test_the_set_holds_twenty_five_cases(self, shipped: GoldenSet) -> None:
        assert len(shipped) >= 25

    def test_all_three_groups_are_present(self, shipped: GoldenSet) -> None:
        """The near miss group is the one that separates reading from guessing."""
        for kind in CaseKind:
            assert len(shipped.by_kind(kind)) >= 3, kind

    def test_every_case_names_a_shipped_target(self, shipped: GoldenSet) -> None:
        assert shipped.unknown_targets(load_registry(None)) == []

    def test_the_set_covers_several_targets(self, shipped: GoldenSet) -> None:
        """A set that scored one target would tune a council to one kind of finding."""
        assert len(shipped.target_ids()) >= 10

    def test_every_planted_case_names_its_evidence(self, shipped: GoldenSet) -> None:
        for case in shipped.by_kind(CaseKind.PLANTED):
            assert case.cited_lines(), case.id

    def test_every_citation_resolves_to_one_line(self, shipped: GoldenSet) -> None:
        """The loader enforces this, so reaching here proves every quote is unambiguous."""
        for case in shipped:
            for path, line, quote in case.cited_lines():
                assert line >= 1
                assert quote.strip() in case.files[path]

    def test_every_case_carries_a_tree(self, shipped: GoldenSet) -> None:
        for case in shipped:
            assert len(case.files) >= 2, case.id

    def test_every_case_explains_its_label(self, shipped: GoldenSet) -> None:
        """The review is a reading task, so the reasoning sits in the file."""
        for case in shipped:
            assert "## Why this label" in case.body, case.id
            assert len(case.summary) >= 20, case.id

    def test_a_clean_case_passes_and_a_planted_case_fails(self, shipped: GoldenSet) -> None:
        for case in shipped.by_kind(CaseKind.CLEAN):
            assert case.expected_status is ComplianceStatus.PASS, case.id
        for case in shipped.by_kind(CaseKind.PLANTED):
            assert case.expected_status is ComplianceStatus.FAIL, case.id

    def test_the_near_miss_group_cuts_both_ways(self, shipped: GoldenSet) -> None:
        """Some look compliant and are not. Some look broken and are fine."""
        statuses = {case.expected_status for case in shipped.by_kind(CaseKind.NEAR_MISS)}
        assert statuses == {ComplianceStatus.PASS, ComplianceStatus.FAIL}

    def test_no_case_states_a_direction(self, shipped: GoldenSet) -> None:
        """A direction needs a paired before and after tree, which this format lacks.

        So a sweep cannot fill its direction accuracy column from this set. The field stays
        on the model for the later format, and ``tests/golden/README.md`` says so.
        """
        assert [case.id for case in shipped if case.expected_direction is not None] == []

    def test_the_whole_set_is_still_unreviewed(self, shipped: GoldenSet) -> None:
        """This assertion flips when a human reviews the set, and that is the point.

        A model wrote every label. The gate holds until a person reads them. Update this
        test in the same commit that flips the flags.
        """
        assert shipped.unreviewed_ids() == shipped.ids()
        assert shipped.may_write_results() is False
        assert {case.labeled_by for case in shipped} == {"claude-opus-5"}

    def test_every_case_materializes(self, shipped: GoldenSet, tmp_path: Path) -> None:
        """The sweep writes each tree to disk, so every tree has to be writable."""
        for case in shipped:
            root = case.materialize(tmp_path / case.id)
            for path in case.files:
                assert (root / path).is_file()
