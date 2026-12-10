"""The labeled golden set, and the review gate that guards it.

The council experiment asks "how many bots, which models, how many rounds". A sweep that
compares council shapes against each other cannot answer it. Comparing shapes measures
agreement, cost, and speed. It cannot measure accuracy, because nothing in the system knows
the right answer. Five members agreeing on a wrong score looks identical to five members
agreeing on a right one.

So the set holds labeled cases. One case is a tiny repository tree, one target id, and the
answer a person wrote. A sweep scores a council shape against the label, and the shape with
the lower error wins.

Three groups of case, and the third is the one that separates reading from guessing.

clean
    The tree genuinely meets the target. The expected level is high.
planted
    The tree breaks the target in one known way. The expected level is low, and the case
    records the exact line a correct council cites. That gives citation accuracy, which is
    stronger than a score comparison. A council that gets the level right for the wrong
    reason is not working.
near-miss
    The tree looks compliant and is not, or looks broken and is fine. These separate a
    council that reads code from one that matches vocabulary.

A case file carries ``labeled_by`` and ``reviewed``. While any case holds
``reviewed: false`` the sweep prints its table with a banner and writes no result file.
:meth:`GoldenSet.review_banner` is that gate. One model's judgment must not quietly become
the benchmark.

:var PLACEHOLDERS: Substitutions a case file may use inside a planted file.
:var SUFFIX: The file extension a case file carries.
:var ENCODING: The encoding every case file uses.
"""

from __future__ import annotations

import enum
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import frontmatter
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from sodbreak.models.score import (
    MAX_LEVEL,
    MIN_LEVEL,
    ComplianceStatus,
    Direction,
    level_to_score,
)

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Iterable, Iterator

    from sodbreak.targets.registry import TargetRegistry

__all__ = [
    "CASE_ID_PATTERN",
    "ENCODING",
    "PLACEHOLDERS",
    "SUFFIX",
    "CaseKind",
    "Citation",
    "GoldenCase",
    "GoldenFileError",
    "GoldenSet",
    "UnknownCaseError",
    "case_files",
    "load_case",
    "load_cases",
    "load_golden_set",
    "parse_files",
    "render",
]

#: The file extension a case file carries.
SUFFIX = ".md"

#: The encoding every case file uses.
ENCODING = "utf-8"

#: File names a directory scan skips.
_SKIP_NAMES = frozenset({"README.md", "readme.md", "index.md"})

#: A case id, and therefore a case file stem. Lowercase words joined by hyphens.
CASE_ID_PATTERN = r"^[a-z0-9]+(-[a-z0-9]+)*$"

# A fake credential, joined at runtime. gitleaks scans the committed text, so a whole key
# literal in this file would fail the pre-commit hook and leave a scanner-shaped string in
# the history. A case materializes into a temporary directory, which no scanner reads.
_FAKE_AWS_KEY_ID = "AKIA" + "Z" * 16
_FAKE_AWS_SECRET = "z" * 40
_FAKE_BEARER_TOKEN = "sodbreak-" + "f" * 32

#: Substitutions a case file may use inside a planted file. Write ``{{fake_aws_key_id}}``
#: in the file content, and :func:`render` replaces it when the case materializes.
PLACEHOLDERS: dict[str, str] = {
    "fake_aws_key_id": _FAKE_AWS_KEY_ID,
    "fake_aws_secret": _FAKE_AWS_SECRET,
    "fake_bearer_token": _FAKE_BEARER_TOKEN,
}

#: One file inside a case body. A level three heading names the path, and the fence that
#: follows holds the content.
_FILE_BLOCK = re.compile(
    r"^###\s+`(?P<path>[^`\n]+)`[^\n]*\n+^```[\w.+-]*[ \t]*\n(?P<content>.*?)^```[ \t]*$",
    re.MULTILINE | re.DOTALL,
)

#: A placeholder reference inside a file content block.
_PLACEHOLDER = re.compile(r"\{\{(?P<name>[a-z0-9_]+)\}\}")


class GoldenFileError(Exception):
    """A case file is missing, malformed, or fails validation.

    The message always names the path, because a validation error with no path costs a
    search through twenty-five files.
    """


class UnknownCaseError(KeyError):
    """A caller asked for a case id the set does not hold."""


class CaseKind(enum.StrEnum):
    """Which of the three groups a case belongs to.

    The group decides what the case proves. A ``PLANTED`` case proves citation accuracy, so
    it has to name the line. A ``NEAR_MISS`` case proves that a council reads code.
    """

    CLEAN = "clean"
    PLANTED = "planted"
    NEAR_MISS = "near-miss"


class Citation(BaseModel):
    """The evidence a correct council quotes.

    The citation carries the quote and not the line number. The line is derived, by
    :meth:`GoldenCase.citation_line`, from where the quote sits in the case tree. A declared
    number is one more thing to get wrong, and an off by one would mark every correct
    council wrong on the sweep's citation accuracy column.

    :ivar path: The file, relative to the case tree root.
    :ivar quote: The text a council should quote. It has to appear on exactly one line of
        that file. A sweep matches a model's answer against this loosely, because a model
        rarely reproduces whitespace.
    """

    path: str
    quote: str = Field(min_length=3)


class GoldenCase(BaseModel):
    """One labeled case: a tiny repository tree, a target, and the correct answer.

    Build one with :func:`load_case` rather than calling the constructor, because the loader
    fills :attr:`files` from the markdown body.

    :ivar id: The case id. It matches the file stem.
    :ivar target_id: The target this case scores against.
    :ivar kind: Which group the case belongs to.
    :ivar expected_level: The rubric level a correct council picks.
    :ivar expected_status: Pass, fail, or exempt.
    :ivar expected_direction: The direction a correct council reports, when the case states
        a previous verdict. ``None`` means the case says nothing about direction.
    :ivar citations: The evidence a correct council quotes. A planted case needs one.
    :ivar summary: One line a reviewer reads first.
    :ivar labeled_by: Who or what wrote the label.
    :ivar reviewed: Whether a human checked the label. The sweep gate reads this.
    :ivar files: The case tree, as a path to content mapping.
    :ivar body: The markdown body, holding the reasoning and the file blocks.
    :ivar source_path: Where the case loaded from.
    """

    id: str = Field(pattern=CASE_ID_PATTERN, min_length=3, max_length=80)
    target_id: str
    kind: CaseKind
    expected_level: int = Field(ge=MIN_LEVEL, le=MAX_LEVEL)
    expected_status: ComplianceStatus
    expected_direction: Direction | None = None
    citations: list[Citation] = Field(default_factory=list)
    summary: str = Field(min_length=10)
    labeled_by: str = Field(min_length=1)
    reviewed: bool = False
    files: dict[str, str] = Field(default_factory=dict)
    body: str = ""
    source_path: Path | None = None

    @property
    def expected_score(self) -> int:
        """Return the 0 to 100 score the expected level maps to.

        :returns: The score the dashboard would show for a correct verdict.
        """
        return level_to_score(self.expected_level)

    @field_validator("files")
    @classmethod
    def _files_are_safe_relative_paths(cls, value: dict[str, str]) -> dict[str, str]:
        """Reject a path that would escape the case tree.

        A case materializes onto disk, so a path such as ``../../etc/passwd`` would write
        outside the directory the caller chose.

        :param value: The parsed file mapping.
        :raises ValueError: A path is absolute, empty, or walks upward.
        :returns: The same mapping.
        """
        for raw in value:
            path = raw.strip()
            if not path:
                raise ValueError("a file path is empty")
            candidate = Path(path)
            if candidate.is_absolute() or ".." in candidate.parts:
                raise ValueError(f"the file path {raw!r} has to stay inside the case tree")
        return value

    @model_validator(mode="after")
    def _planted_cases_name_a_line(self) -> GoldenCase:
        """Require a citation on a planted case.

        A planted case exists to measure citation accuracy. Without the line it measures
        the same thing a clean case does.

        :raises ValueError: A planted case carries no citation.
        :returns: The validated case.
        """
        if self.kind is CaseKind.PLANTED and not self.citations:
            raise ValueError(
                "a planted case needs at least one citation, naming the file and the line "
                "a correct council quotes"
            )
        return self

    @model_validator(mode="after")
    def _a_case_has_a_tree(self) -> GoldenCase:
        """Require at least one file.

        :raises ValueError: The case body declared no file block.
        :returns: The validated case.
        """
        if not self.files:
            raise ValueError(
                "a case needs at least one file. Write a level three heading holding the "
                "path in backticks, then a fenced block holding the content"
            )
        return self

    @model_validator(mode="after")
    def _citations_point_into_the_tree(self) -> GoldenCase:
        """Require every citation to name a file the case holds.

        A citation that names a file the tree does not carry cannot be matched, so a sweep
        would score every council wrong on it.

        :raises ValueError: A citation names an absent file.
        :returns: The validated case.
        """
        for citation in self.citations:
            if citation.path not in self.files:
                raise ValueError(
                    f"the citation names {citation.path!r}, and the case tree does not "
                    f"hold it. The tree holds: {', '.join(sorted(self.files))}"
                )
        return self

    @model_validator(mode="after")
    def _citation_quotes_sit_on_one_line(self) -> GoldenCase:
        """Require each cited quote to appear on exactly one line of its file.

        This check makes the label self verifying. A quote that appears nowhere is a typo,
        and a quote that appears twice cannot identify a line. Either one would corrupt the
        sweep's citation accuracy column rather than fail loudly.

        The match runs against the raw content rather than the rendered content, so a quote
        on a line holding a placeholder is written with the placeholder.

        :raises ValueError: A quote appears on no line, or on more than one.
        :returns: The validated case.
        """
        for citation in self.citations:
            hits = _quote_lines(self.files[citation.path], citation.quote)
            if not hits:
                raise ValueError(
                    f"the citation quote does not appear in {citation.path}. Copy the line "
                    f"from the file block rather than retyping it"
                )
            if len(hits) > 1:
                raise ValueError(
                    f"the citation quote appears on {len(hits)} lines of {citation.path}, "
                    f"at {hits}. Quote more of the line, so it names one line"
                )
        return self

    def citation_line(self, citation: Citation) -> int:
        """Return the 1 indexed line the citation quote sits on.

        :param citation: One of this case's citations.
        :raises ValueError: The quote does not sit on exactly one line, which validation
            already rules out for a loaded case.
        :returns: The line number.
        """
        hits = _quote_lines(self.files[citation.path], citation.quote)
        if len(hits) != 1:
            raise ValueError(
                f"the quote {citation.quote!r} matches {len(hits)} lines of {citation.path}"
            )
        return hits[0]

    def cited_lines(self) -> list[tuple[str, int, str]]:
        """Return every citation as a file, line, and quote triple.

        A sweep compares a council's quoted evidence against this list.

        :returns: One triple per citation, in declaration order.
        """
        return [
            (citation.path, self.citation_line(citation), citation.quote)
            for citation in self.citations
        ]

    def render_files(self) -> dict[str, str]:
        """Return the case tree with every placeholder replaced.

        :raises GoldenFileError: A file references an unknown placeholder.
        :returns: The path to content mapping, ready to write.
        """
        return {path: render(content, self.id) for path, content in self.files.items()}

    def materialize(self, root: Path) -> Path:
        """Write the case tree under one directory.

        :param root: The directory to write into. The function creates it.
        :raises GoldenFileError: A file references an unknown placeholder.
        :returns: The directory the tree now sits in.
        """
        root.mkdir(parents=True, exist_ok=True)
        for path, content in self.render_files().items():
            destination = root / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(content, encoding=ENCODING)
        return root


def render(content: str, case_id: str = "<unknown>") -> str:
    """Replace every placeholder in one file content.

    A planted case for a secret target needs a credential shaped string. A whole credential
    literal in the repository would fail the gitleaks hook, so the case writes
    ``{{fake_aws_key_id}}`` and this function substitutes it at materialize time.

    :param content: The raw file content from the case body.
    :param case_id: The case id, used in an error message.
    :raises GoldenFileError: The content references an unknown placeholder.
    :returns: The substituted content.
    """
    unknown = sorted(
        {
            match.group("name")
            for match in _PLACEHOLDER.finditer(content)
            if match.group("name") not in PLACEHOLDERS
        }
    )
    if unknown:
        known = ", ".join(sorted(PLACEHOLDERS))
        raise GoldenFileError(
            f"case {case_id} references unknown placeholders: {', '.join(unknown)}. "
            f"The known ones are: {known}"
        )
    return _PLACEHOLDER.sub(lambda match: PLACEHOLDERS[match.group("name")], content)


def parse_files(body: str) -> dict[str, str]:
    """Pull the case tree out of a markdown body.

    The format is a level three heading holding the path in backticks, then a fenced block
    holding the content. A reviewer reads twenty-five of these, so the files sit in fenced
    blocks with syntax highlighting rather than in YAML block scalars.

    :param body: The markdown body of a case file.
    :raises GoldenFileError: Two blocks declare one path.
    :returns: The path to content mapping, in declaration order.
    """
    files: dict[str, str] = {}
    for match in _FILE_BLOCK.finditer(body):
        path = match.group("path").strip()
        if path in files:
            raise GoldenFileError(f"two blocks declare the file {path!r}")
        files[path] = match.group("content")
    return files


def load_case(path: Path) -> GoldenCase:
    """Load and validate one case file.

    :param path: The file to read.
    :raises GoldenFileError: The file is missing, the frontmatter is malformed, the id does
        not match the file name, or the label fails validation.
    :returns: The validated case, with its tree parsed from the body.
    """
    try:
        text = path.read_text(encoding=ENCODING)
    except OSError as exc:
        raise GoldenFileError(f"cannot read case file {path}: {exc}") from exc

    try:
        parsed = frontmatter.loads(text)
    # The YAML parser raises several unrelated types, so this catch stays broad.
    except Exception as exc:
        raise GoldenFileError(f"cannot parse the frontmatter in {path}: {exc}") from exc

    metadata: Any = parsed.metadata
    if not isinstance(metadata, dict) or not metadata:
        raise GoldenFileError(
            f"{path} carries no usable frontmatter. A case file opens with a --- block "
            f"holding id, target_id, kind, expected_level, labeled_by, and reviewed"
        )

    body = parsed.content.strip()
    fields = dict(metadata)
    fields["body"] = body
    fields["source_path"] = path
    fields["files"] = parse_files(body)

    try:
        case = GoldenCase.model_validate(fields)
    except ValidationError as exc:
        raise GoldenFileError(f"{path} is not a valid case: {_explain(exc)}") from exc

    if case.id != path.stem:
        raise GoldenFileError(
            f"{path} declares the id {case.id!r}, and the file name says {path.stem!r}. "
            f"Rename the file or fix the id, so a sweep result and a diff agree"
        )
    # Fail at load rather than at materialize. A sweep that discovers a bad placeholder
    # halfway through a grid has already spent the money for the earlier shapes.
    case.render_files()
    return case


def case_files(directory: Path) -> list[Path]:
    """Return every case file in one directory, in name order.

    :param directory: The directory to scan.
    :raises GoldenFileError: The path is not a directory.
    :returns: The files, sorted by name.
    """
    if not directory.is_dir():
        raise GoldenFileError(f"{directory} is not a directory holding golden case files")
    return sorted(
        path
        for path in directory.glob(f"*{SUFFIX}")
        if path.is_file() and path.name not in _SKIP_NAMES
    )


def load_cases(paths: Iterable[Path]) -> GoldenSet:
    """Load a named list of case files.

    A sweep uses this to run a subset of the set, such as the cases a reviewer just
    changed. :func:`load_golden_set` uses it for the whole directory.

    :param paths: The files to load.
    :raises GoldenFileError: A file fails validation, or two files declare one id.
    :returns: The loaded set.
    """
    cases = [load_case(path) for path in paths]
    try:
        return GoldenSet(cases)
    except ValueError as exc:
        raise GoldenFileError(f"the named case files: {exc}") from exc


def load_golden_set(directory: Path) -> GoldenSet:
    """Load every case file in one directory.

    :param directory: The directory to scan.
    :raises GoldenFileError: The directory is missing, a file fails validation, the
        directory holds no case, or two files declare one id.
    :returns: The loaded set.
    """
    paths = case_files(directory)
    if not paths:
        raise GoldenFileError(f"{directory} holds no case file. A case file ends in .md")
    return load_cases(paths)


class GoldenSet:
    """An immutable set of labeled cases, indexed by id."""

    def __init__(self, cases: Iterable[GoldenCase]) -> None:
        """Index the cases by id.

        :param cases: The loaded cases. The order does not matter.
        :raises ValueError: Two cases share an id.
        """
        indexed: dict[str, GoldenCase] = {}
        for case in sorted(cases, key=lambda item: item.id):
            if case.id in indexed:
                raise ValueError(f"two cases share the id {case.id!r}")
            indexed[case.id] = case
        self._cases = indexed

    def __len__(self) -> int:
        """Return how many cases the set holds.

        :returns: The count.
        """
        return len(self._cases)

    def __iter__(self) -> Iterator[GoldenCase]:
        """Yield every case in id order.

        :yields: One case per entry.
        """
        return iter(self._cases.values())

    def __contains__(self, case_id: object) -> bool:
        """Report whether the set holds one id.

        :param case_id: The id to test.
        :returns: True when the id is present.
        """
        return case_id in self._cases

    def get(self, case_id: str) -> GoldenCase:
        """Return one case by id.

        :param case_id: The case id.
        :raises UnknownCaseError: No case carries that id.
        :returns: The case.
        """
        try:
            return self._cases[case_id]
        except KeyError as exc:
            raise UnknownCaseError(
                f"no case with the id {case_id!r}. The set holds {len(self._cases)} cases"
            ) from exc

    def ids(self) -> list[str]:
        """Return every case id in order.

        :returns: The ids.
        """
        return list(self._cases)

    def by_target(self, target_id: str) -> list[GoldenCase]:
        """Return the cases that score against one target.

        :param target_id: The target id.
        :returns: The matching cases, in id order.
        """
        return [case for case in self if case.target_id == target_id]

    def by_kind(self, kind: CaseKind) -> list[GoldenCase]:
        """Return the cases in one group.

        :param kind: The group to select.
        :returns: The matching cases, in id order.
        """
        return [case for case in self if case.kind is kind]

    def target_ids(self) -> list[str]:
        """Return every target the set covers, in order.

        :returns: The target ids, with no duplicate.
        """
        return sorted({case.target_id for case in self})

    def unknown_targets(self, registry: TargetRegistry) -> list[tuple[str, str]]:
        """Report every case that names a target the registry does not hold.

        This check is deliberately not a validator on the case. A case file alone cannot
        know which library is loaded, and a project may swap the library for its own.

        :param registry: The loaded target registry.
        :returns: One ``(case_id, target_id)`` pair per bad case, in case id order.
        """
        return [(case.id, case.target_id) for case in self if case.target_id not in registry]

    def unreviewed_ids(self) -> list[str]:
        """Return the ids of every case a human has not reviewed.

        :returns: The ids, in order.
        """
        return [case.id for case in self if not case.reviewed]

    def review_banner(self) -> str | None:
        """Return the warning a sweep prints when the set is not reviewed.

        :returns: The banner text, or ``None`` when every case is reviewed.
        """
        unreviewed = self.unreviewed_ids()
        if not unreviewed:
            return None
        labelers = sorted({case.labeled_by for case in self if not case.reviewed})
        return (
            f"{len(unreviewed)} of {len(self)} golden cases carry reviewed: false. "
            f"The labels came from {', '.join(labelers)}. The table below is a smoke test, "
            f"not a result. Read the cases, set reviewed: true, and run the sweep again."
        )

    def may_write_results(self, require_reviewed: bool = True) -> bool:
        """Report whether a sweep may write a result file.

        The gate keeps one model's judgment from quietly becoming the benchmark. Setting
        ``require_reviewed`` to ``False`` turns it off, which is for a local experiment
        rather than for a recorded result.

        :param require_reviewed: Whether the review gate applies.
        :returns: True when the sweep may write.
        """
        if not require_reviewed:
            return True
        return not self.unreviewed_ids()

    def summary(self) -> dict[str, object]:
        """Return a short report of what the set holds.

        :returns: The counts a reviewer needs to see the set at a glance.
        """
        kinds: dict[str, int] = {}
        for case in self:
            kinds[str(case.kind)] = kinds.get(str(case.kind), 0) + 1
        return {
            "cases": len(self),
            "kind": dict(sorted(kinds.items())),
            "targets": len(self.target_ids()),
            "reviewed": len(self) - len(self.unreviewed_ids()),
            "unreviewed": len(self.unreviewed_ids()),
        }


def _quote_lines(content: str, quote: str) -> list[int]:
    """Return every 1 indexed line of one file content that holds a quote.

    The comparison strips the surrounding whitespace from the quote and from each line, so
    a case file does not have to reproduce the indentation exactly.

    :param content: The raw file content.
    :param quote: The text to find.
    :returns: The matching line numbers, in order.
    """
    wanted = quote.strip()
    return [
        number
        for number, line in enumerate(content.splitlines(), start=1)
        if wanted in line.strip()
    ]


def _explain(error: ValidationError) -> str:
    """Render a validation error as one readable line.

    :param error: The raised error.
    :returns: One line naming each bad field.
    """
    return "; ".join(f"{_field(item)}: {item['msg']}" for item in error.errors())


def _field(item: dict[str, Any]) -> str:
    """Return the field name from one pydantic error item.

    :param item: One entry from ``ValidationError.errors()``.
    :returns: The dotted field path, or ``<root>`` for a whole model error.
    """
    location = item.get("loc") or ()
    return ".".join(str(part) for part in location) or "<root>"
