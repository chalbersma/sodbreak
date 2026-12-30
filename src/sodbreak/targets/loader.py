"""Read a target file and validate it.

One file holds one target. The YAML frontmatter carries the metadata, and the markdown body
carries the guidance. :func:`load_target` returns a validated
:class:`~sodbreak.models.target.Target`, and it raises rather than guessing.

The loader is strict on purpose. A policy file decides what a council scores, so a typo in a
rubric level is a silent change to the standard rather than a cosmetic mistake. Three checks
earn their place.

1. The frontmatter must parse as a mapping. A bare scalar or a list is a malformed file.
2. The id must match the file name. A file named ``zen-simple.md`` holding the id
   ``zen-flat`` reads correctly in a list and wrongly in a diff.
3. Every rubric level needs an anchor. The model enforces that, and the loader reports which
   file failed, because a validation error with no path costs a search.

:var SUFFIX: The file extension a target file carries.
:var ENCODING: The encoding every target file uses.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import frontmatter
from pydantic import ValidationError

from sodbreak.models.target import Target

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Iterable

__all__ = [
    "ENCODING",
    "SUFFIX",
    "TargetFileError",
    "load_directory",
    "load_files",
    "load_target",
    "parse_target",
    "target_files",
    "validate_directory",
]

#: The file extension a target file carries.
SUFFIX = ".md"

#: The encoding every target file uses. A policy file holds prose, so this never varies.
ENCODING = "utf-8"

#: File names a directory scan skips. A README explains the directory to a person.
_SKIP_NAMES = frozenset({"README.md", "readme.md", "index.md"})


class TargetFileError(Exception):
    """A target file is missing, malformed, or fails validation.

    The message always names the path. A validation error with no path costs a search
    through thirty files.
    """


def load_target(path: Path) -> Target:
    """Load and validate one target file.

    :param path: The file to read.
    :raises TargetFileError: The file is missing, the frontmatter is malformed, the id does
        not match the file name, or the metadata fails validation.
    :returns: The validated target, with ``source_path`` and ``body`` filled.
    """
    try:
        text = path.read_text(encoding=ENCODING)
    except OSError as exc:
        raise TargetFileError(f"cannot read target file {path}: {exc}") from exc

    target = parse_target(text, path)

    expected = path.stem
    if target.id != expected:
        raise TargetFileError(
            f"{path} declares the id {target.id!r}, and the file name says {expected!r}. "
            f"Rename the file or fix the id, so a list and a diff agree"
        )
    return target


def parse_target(text: str, origin: Path | str) -> Target:
    """Parse and validate one target from its markdown text.

    :func:`load_target` reads a file and calls this. A project's target override, which the
    record store holds as text, calls this directly. Both meet the same rules, so an
    override cannot carry a rubric a file could not.

    :param text: The whole file: the frontmatter block and the markdown body.
    :param origin: Where the text came from, for the error message. A path fills
        ``source_path`` on the target; any other label leaves it empty.
    :raises TargetFileError: The frontmatter is malformed, or the metadata fails validation.
    :returns: The validated target, with ``body`` filled.
    """
    try:
        parsed = frontmatter.loads(text)
    # The YAML parser raises several unrelated types, so this catch stays broad.
    except Exception as exc:
        raise TargetFileError(f"cannot parse the frontmatter in {origin}: {exc}") from exc

    # One check rather than two. `frontmatter` returns an empty mapping for a bare scalar
    # and for a YAML list, so a separate "not a mapping" branch would never run.
    metadata: Any = parsed.metadata
    if not isinstance(metadata, dict) or not metadata:
        raise TargetFileError(
            f"{origin} carries no usable frontmatter. A target file opens with a --- block "
            f"holding id, title, description, maturity, and rubric"
        )

    fields = dict(metadata)
    fields["body"] = parsed.content.strip()
    fields["source_path"] = origin if isinstance(origin, Path) else None

    try:
        return Target.model_validate(fields)
    except ValidationError as exc:
        raise TargetFileError(f"{origin} is not a valid target: {_explain(exc)}") from exc


def target_files(directory: Path) -> list[Path]:
    """Return every target file in one directory, in name order.

    The scan is shallow and it skips a README. A target library stays flat, because a
    nested one invites two files with one id.

    :param directory: The directory to scan.
    :raises TargetFileError: The path is not a directory.
    :returns: The files, sorted by name.
    """
    if not directory.is_dir():
        raise TargetFileError(f"{directory} is not a directory holding target files")
    return sorted(
        path
        for path in directory.glob(f"*{SUFFIX}")
        if path.is_file() and path.name not in _SKIP_NAMES
    )


def load_directory(directory: Path) -> list[Target]:
    """Load every target file in one directory.

    The load is all or nothing. A partial library would score a project against a different
    standard than the one on disk, and it would do so without saying so.

    :param directory: The directory to scan.
    :raises TargetFileError: The directory is missing, a file fails validation, or two
        files declare one id.
    :returns: The validated targets, in id order.
    """
    targets = [load_target(path) for path in target_files(directory)]
    _reject_duplicate_ids(targets)
    return sorted(targets, key=lambda target: target.id)


def load_files(paths: Iterable[Path]) -> list[Target]:
    """Load an explicit list of target files.

    :param paths: The files to read.
    :raises TargetFileError: A file fails validation, or two files declare one id.
    :returns: The validated targets, in id order.
    """
    targets = [load_target(path) for path in paths]
    _reject_duplicate_ids(targets)
    return sorted(targets, key=lambda target: target.id)


def _reject_duplicate_ids(targets: Iterable[Target]) -> None:
    """Raise when two targets share an id.

    An id reaches a DynamoDB sort key, a SARIF rule id, and a commit trailer. Two files
    under one id would overwrite each other's verdict and leave no trace of the collision.

    :param targets: The loaded targets.
    :raises TargetFileError: Two targets share an id.
    """
    seen: dict[str, Path | None] = {}
    for target in targets:
        if target.id in seen:
            raise TargetFileError(
                f"two files declare the target id {target.id!r}: "
                f"{seen[target.id]} and {target.source_path}"
            )
        seen[target.id] = target.source_path


def _explain(error: ValidationError) -> str:
    """Render a validation error as one readable line.

    pydantic prints a multi line report with a documentation URL. A command line reader
    wants the field and the reason.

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


def validate_directory(directory: Path) -> list[tuple[Path, Target | None, str | None]]:
    """Check every target file in one directory and report each result.

    ``sodbreak targets validate`` uses this rather than :func:`load_directory`, because a
    person fixing a library wants every bad file in one run. :func:`load_directory` is the
    strict path, and it stops at the first failure.

    A duplicate id is not reported here. Two valid files can still collide, and that is a
    property of the set rather than of one file. The registry raises on it.

    :param directory: The directory to scan.
    :raises TargetFileError: The path is not a directory.
    :returns: One entry per file, in name order. A good file carries its target and no
        error. A bad file carries no target and the error message.
    """
    results: list[tuple[Path, Target | None, str | None]] = []
    for path in target_files(directory):
        try:
            results.append((path, load_target(path), None))
        except TargetFileError as exc:
            results.append((path, None, str(exc)))
    return results
