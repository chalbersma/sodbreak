"""Gather what a council reads, and hash it.

No council shape can beat its input. A pack that dumps a file tree and some excerpts
produces vocabulary matching rather than code reading, and then every sweep result measures
the wrong thing. So this module is the first one to read when a verdict looks wrong.

Two properties carry the experiment, and both are tested.

**One pack per council, built once.** Every member reads the identical pack. If members
gathered their own evidence, a score difference could come from different evidence rather
than from different judgment, and the comparison would be confounded.

**The pack is content addressed.** :meth:`EvidencePack.digest` hashes the target id, every
gathered file, every grep hit, and every command result. That hash does two jobs. The
verdict cache keys on it, so a cycle that touches three files runs three councils instead of
thirty. And a stored pack explains a strange verdict, because you can read exactly what the
council saw.

:class:`Gatherer` is the seam. :class:`LocalGatherer` is the only implementation here. It
reads the disk and runs no model, so a test and a sweep cost nothing. The plan also
describes a read-only harness agent as a gatherer, which would read a repository it cannot
enumerate by glob. That one needs a container and a paid model call, so it is a future
option rather than the default. ``possible_todo.md`` records it.

:var SKIP_DIRECTORIES: Directory names the walk never enters.
:var MAX_FILE_BYTES: How much of one file reaches the pack.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, Field

from sodbreak.models.target import Target

__all__ = [
    "MAX_FILES",
    "MAX_FILE_BYTES",
    "MAX_HITS",
    "SKIP_DIRECTORIES",
    "CommandResult",
    "EvidenceFile",
    "EvidencePack",
    "Gatherer",
    "GrepHit",
    "LocalGatherer",
]

#: Directory names the walk never enters. ``.git`` holds the history, and a pack that
#: carried it would hash differently after every commit and break the verdict cache.
SKIP_DIRECTORIES: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "node_modules",
        ".tox",
        "_build",
        ".pydantic-ai-harness",
    }
)

#: How much of one file reaches the pack. A file over this arrives truncated, and the pack
#: says so, because a member that reads half a file without knowing it will score badly.
MAX_FILE_BYTES = 20_000

#: How many files one pack holds. A target whose globs match the whole tree would otherwise
#: fill a context window with files nobody asked for.
MAX_FILES = 40

#: How many grep hits one pack holds.
MAX_HITS = 120


class EvidenceFile(BaseModel):
    """One file a council reads.

    :ivar path: The path, relative to the tree root and written with forward slashes.
    :ivar content: The text. Truncated when the file is large.
    :ivar truncated: Whether the content stops short of the end of the file.
    :ivar size_bytes: The full size on disk, which the truncated content does not show.
    """

    path: str = Field(min_length=1)
    content: str = ""
    truncated: bool = False
    size_bytes: int = Field(default=0, ge=0)


class GrepHit(BaseModel):
    """One line that holds a string the target asked for.

    A hit names the line, so a member can cite it. Citation accuracy is the measure that
    separates a council reading code from one matching vocabulary.
    """

    pattern: str = Field(min_length=1)
    path: str = Field(min_length=1)
    line: int = Field(ge=1)
    text: str = ""


class CommandResult(BaseModel):
    """What one declared command produced, or why it did not run.

    A command is off by default. See :class:`LocalGatherer` for the reasoning.
    """

    command: str = Field(min_length=1)
    exit_code: int | None = None
    output: str = ""
    skipped: bool = False
    reason: str = ""


class EvidencePack(BaseModel):
    """Everything one council reads about one target.

    Build this through a :class:`Gatherer` rather than by hand, so the hash covers the same
    fields every time.
    """

    target_id: str = Field(min_length=1)
    root: str = Field(default="", description="The tree the pack describes, for the reader.")
    files: list[EvidenceFile] = Field(default_factory=list)
    hits: list[GrepHit] = Field(default_factory=list)
    commands: list[CommandResult] = Field(default_factory=list)
    notes: list[str] = Field(
        default_factory=list,
        description="What the gatherer could not do, such as a truncated or skipped file.",
    )

    def is_empty(self) -> bool:
        """Report whether the pack holds no evidence at all.

        An empty pack is a real outcome, not an error. A target whose globs match nothing
        tells the council the thing it asks about is absent, which is usually level 1. The
        caller decides, and the prompt says the pack is empty.

        :returns: True when no file, hit, or command result is present.
        """
        return not (self.files or self.hits or self.commands)

    def digest(self) -> str:
        """Return the content hash the verdict cache keys on.

        The hash covers the target id and every gathered value. It excludes :attr:`root`,
        because the same tree checked out at a different path has to hash the same. A
        workspace path changes per issue, and a cache that missed on it would never hit.

        :returns: A hex sha256 digest.
        """
        material = {
            "target_id": self.target_id,
            "files": [
                {"path": item.path, "content": item.content, "truncated": item.truncated}
                for item in self.files
            ],
            "hits": [
                {"pattern": item.pattern, "path": item.path, "line": item.line}
                for item in self.hits
            ],
            "commands": [
                {"command": item.command, "exit_code": item.exit_code, "output": item.output}
                for item in self.commands
            ],
        }
        encoded = json.dumps(material, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()

    def to_prompt(self) -> str:
        """Render the pack as the text every member reads.

        The rendering lives here rather than in a prompt template, because every member has
        to read the identical text. A per member template would reintroduce the confound
        this module exists to remove.

        :returns: The pack as markdown.
        """
        parts: list[str] = [f"# Evidence for {self.target_id}"]
        if self.is_empty():
            parts.append(
                "\nThe gatherer found no file, no match, and no command output. The thing "
                "this target asks about may be absent from the project."
            )
        if self.notes:
            parts.append("\n## Gatherer notes\n")
            parts.extend(f"- {note}" for note in self.notes)
        if self.hits:
            parts.append("\n## Matches\n")
            parts.extend(
                f"- `{hit.path}:{hit.line}` matched `{hit.pattern}`: {hit.text.strip()}"
                for hit in self.hits
            )
        if self.commands:
            parts.append("\n## Command output\n")
            for result in self.commands:
                if result.skipped:
                    parts.append(f"- `{result.command}` did not run. {result.reason}")
                else:
                    parts.append(f"- `{result.command}` exited {result.exit_code}:")
                    parts.append(f"```\n{result.output}\n```")
        if self.files:
            parts.append("\n## Files\n")
            for item in self.files:
                suffix = " (truncated)" if item.truncated else ""
                parts.append(f"### {item.path}{suffix}\n")
                parts.append(f"```\n{item.content}\n```")
        return "\n".join(parts)


@runtime_checkable
class Gatherer(Protocol):
    """Builds one evidence pack for one target against one tree."""

    def gather(self, target: Target, root: Path) -> EvidencePack:
        """Read the tree and return the pack.

        :param target: The target, whose ``evidence`` block says what to read.
        :param root: The root of the tree to read.
        :returns: The pack.
        """
        ...


class LocalGatherer:
    """Read the disk with the globs and the greps the target declares.

    This gatherer runs no model and opens no socket, so a full sweep across the golden set
    costs nothing and finishes in seconds.

    A declared command stays off unless the caller passes ``allow_commands``. Two reasons.
    A target file is data, and running a string from a data file is how a policy library
    becomes an execution vector. And an unattended run has to stay deterministic, which a
    command that reaches the network does not. A skipped command is recorded in the pack
    with its reason, so a reader sees the gap rather than guessing at it.
    """

    def __init__(
        self,
        *,
        max_file_bytes: int = MAX_FILE_BYTES,
        max_files: int = MAX_FILES,
        max_hits: int = MAX_HITS,
        allow_commands: bool = False,
        command_timeout: float = 120.0,
    ) -> None:
        """Set the caps this gatherer works within.

        :param max_file_bytes: How much of one file to read.
        :param max_files: How many files one pack holds.
        :param max_hits: How many grep hits one pack holds.
        :param allow_commands: Run the commands the target declares. Off by default.
        :param command_timeout: Seconds one command may take.
        """
        self.max_file_bytes = max_file_bytes
        self.max_files = max_files
        self.max_hits = max_hits
        self.allow_commands = allow_commands
        self.command_timeout = command_timeout

    def gather(self, target: Target, root: Path) -> EvidencePack:
        """Build the pack for one target.

        :param target: The target to gather for.
        :param root: The root of the tree to read.
        :returns: The pack. Every list inside it is sorted, so two runs over one unchanged
            tree produce one hash.
        """
        notes: list[str] = []
        root = root.resolve()
        if target.evidence.is_empty():
            notes.append(
                "The target declares no glob, grep, or command. The council reads the "
                "guidance body alone, which usually produces a weak ballot."
            )
        files = self._read_files(target, root, notes)
        hits = self._search(target, root, notes)
        commands = self._run_commands(target)
        return EvidencePack(
            target_id=target.id,
            root=str(root),
            files=files,
            hits=hits,
            commands=commands,
            notes=notes,
        )

    def _read_files(self, target: Target, root: Path, notes: list[str]) -> list[EvidenceFile]:
        """Read every file the globs match.

        :param target: The target holding the globs.
        :param root: The tree root.
        :param notes: The note list to append to.
        :returns: The files, sorted by path.
        """
        matched: dict[str, Path] = {}
        for pattern in target.evidence.globs:
            for path in sorted(root.glob(pattern)):
                if not path.is_file() or _is_skipped(path, root):
                    continue
                matched[_relative(path, root)] = path
        selected = sorted(matched)
        if len(selected) > self.max_files:
            notes.append(
                f"The globs matched {len(selected)} files and the pack holds "
                f"{self.max_files}. The rest are absent, so judge the level on what is here."
            )
            selected = selected[: self.max_files]
        files: list[EvidenceFile] = []
        for relative in selected:
            entry = self._read_one(matched[relative], relative, notes)
            if entry is not None:
                files.append(entry)
        return files

    def _read_one(self, path: Path, relative: str, notes: list[str]) -> EvidenceFile | None:
        """Read one file, or record why it could not be read.

        :param path: The file on disk.
        :param relative: Its path relative to the tree root.
        :param notes: The note list to append to.
        :returns: The entry, or ``None`` when the file is unreadable.
        """
        try:
            raw = path.read_bytes()
        except OSError as exc:
            notes.append(f"{relative} could not be read: {exc.strerror or exc}")
            return None
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            notes.append(f"{relative} is not UTF-8 text, so the pack holds no content for it.")
            return None
        truncated = len(raw) > self.max_file_bytes
        if truncated:
            text = raw[: self.max_file_bytes].decode("utf-8", errors="ignore")
        return EvidenceFile(
            path=relative,
            content=text,
            truncated=truncated,
            size_bytes=len(raw),
        )

    def _search(self, target: Target, root: Path, notes: list[str]) -> list[GrepHit]:
        """Find every line holding one of the declared strings.

        The search covers the whole tree rather than the globbed files alone. A planted
        violation often sits in a file no glob names, and a council that never sees it
        cannot cite it.

        :param target: The target holding the grep strings.
        :param root: The tree root.
        :param notes: The note list to append to.
        :returns: The hits, sorted by path, line, and pattern.
        """
        if not target.evidence.greps:
            return []
        hits: list[GrepHit] = []
        for path in _walk(root):
            try:
                text = path.read_text(encoding="utf-8")
            except OSError, UnicodeDecodeError:
                continue
            relative = _relative(path, root)
            for number, line in enumerate(text.splitlines(), start=1):
                for pattern in target.evidence.greps:
                    if pattern in line:
                        hits.append(
                            GrepHit(
                                pattern=pattern,
                                path=relative,
                                line=number,
                                text=line[:300],
                            )
                        )
        hits.sort(key=lambda hit: (hit.path, hit.line, hit.pattern))
        if len(hits) > self.max_hits:
            hits = hits[: self.max_hits]
            notes.append(
                f"The search found more than {self.max_hits} matches, so the list stops "
                "there. A frequent match says little about the level either way."
            )
        return hits

    def _run_commands(self, target: Target) -> list[CommandResult]:
        """Run the declared commands, or record that they stayed off.

        :param target: The target holding the commands.
        :returns: One result per declared command.
        """
        results: list[CommandResult] = []
        for command in target.evidence.commands:
            if not self.allow_commands:
                results.append(
                    CommandResult(
                        command=command,
                        skipped=True,
                        reason=(
                            "Commands are off. A target file is data, and running a string "
                            "from a data file would make the policy library an execution "
                            "path. Pass allow_commands to turn this on."
                        ),
                    )
                )
                continue
            results.append(self._run_one(command))
        return results

    def _run_one(self, command: str) -> CommandResult:
        """Run one command and capture its output.

        :param command: The command line, as the target file wrote it.
        :returns: The result.
        """
        try:
            completed = subprocess.run(
                command,
                shell=True,
                capture_output=True,
                text=True,
                timeout=self.command_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return CommandResult(
                command=command,
                skipped=True,
                reason=f"The command passed {self.command_timeout} seconds and was stopped.",
            )
        output = (completed.stdout + completed.stderr)[: self.max_file_bytes]
        return CommandResult(command=command, exit_code=completed.returncode, output=output)


def _relative(path: Path, root: Path) -> str:
    """Return a path relative to the tree root, with forward slashes.

    The pack reaches a prompt and a hash, so the separator has to be the same on every
    platform. A Windows separator would change the hash and miss the verdict cache.

    :param path: The file.
    :param root: The tree root.
    :returns: The relative path.
    """
    return path.relative_to(root).as_posix()


def _is_skipped(path: Path, root: Path) -> bool:
    """Report whether a path sits inside a skipped directory.

    :param path: The file.
    :param root: The tree root.
    :returns: True when any parent directory name is skipped.
    """
    return any(part in SKIP_DIRECTORIES for part in path.relative_to(root).parts[:-1])


def _walk(root: Path) -> list[Path]:
    """Return every file under the root, skipping the noisy directories.

    :param root: The tree root.
    :returns: The files, sorted by path.
    """
    found: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if _is_skipped(path, root):
            continue
        found.append(path)
    return found
