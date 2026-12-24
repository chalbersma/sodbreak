"""Cover the evidence pack.

No council shape can beat its input, so these tests carry more weight than their size
suggests. Two properties get the most attention. The hash ignores the workspace path, so a
verdict cache hits across clones. The gatherer runs no command unless the caller asks, so
a policy file cannot become an execution path.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from sodbreak.councils.evidence import (
    MAX_FILE_BYTES,
    CommandResult,
    EvidenceFile,
    EvidencePack,
    Gatherer,
    GrepHit,
    LocalGatherer,
)
from sodbreak.models.target import EvidenceSpec, Target


def make_target(
    *,
    globs: list[str] | None = None,
    greps: list[str] | None = None,
    commands: list[str] | None = None,
) -> Target:
    """Build a target that declares the evidence a test needs.

    :param globs: Path patterns to read.
    :param greps: Literal strings to search for.
    :param commands: Commands to run.
    :returns: The target.
    """
    return Target(
        id="demo-target",
        title="A demo target",
        description="Scores a demo tree.",
        maturity=1,
        evidence=EvidenceSpec(
            globs=globs or [],
            greps=greps or [],
            commands=commands or [],
        ),
        rubric={1: "nothing", 2: "a little", 3: "some", 4: "most", 5: "all"},
    )


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """Build a small repository tree to gather from.

    :param tmp_path: The pytest temporary directory.
    :returns: The tree root.
    """
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("import logging\nlogger = logging.getLogger()\n")
    (tmp_path / "src" / "util.py").write_text("def helper():\n    return 1\n")
    (tmp_path / "README.md").write_text("# demo\n")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("logger = secret\n")
    return tmp_path


class TestThePackItself:
    """Cover the model, apart from the gathering."""

    def test_an_empty_pack_says_so(self) -> None:
        """A target whose globs match nothing is a real outcome, usually level 1."""
        pack = EvidencePack(target_id="demo-target")
        assert pack.is_empty() is True
        assert "found no file" in pack.to_prompt()

    def test_a_pack_with_a_file_is_not_empty(self) -> None:
        """One file is enough to score against."""
        pack = EvidencePack(
            target_id="demo-target",
            files=[EvidenceFile(path="a.py", content="x = 1")],
        )
        assert pack.is_empty() is False

    def test_the_hash_ignores_the_tree_path(self) -> None:
        """A workspace path changes per issue, and a cache that missed on it never hits."""
        first = EvidencePack(
            target_id="demo-target",
            root="/work/a",
            files=[EvidenceFile(path="a.py", content="x = 1")],
        )
        second = first.model_copy(update={"root": "/tmp/b"})
        assert first.digest() == second.digest()

    def test_the_hash_follows_the_content(self) -> None:
        """A changed file has to miss the cache, or a verdict goes stale."""
        first = EvidencePack(
            target_id="demo-target",
            files=[EvidenceFile(path="a.py", content="x = 1")],
        )
        second = EvidencePack(
            target_id="demo-target",
            files=[EvidenceFile(path="a.py", content="x = 2")],
        )
        assert first.digest() != second.digest()

    def test_the_hash_follows_the_target(self) -> None:
        """Two targets reading one file still need two verdicts."""
        first = EvidencePack(target_id="demo-target")
        second = EvidencePack(target_id="other-target")
        assert first.digest() != second.digest()

    def test_the_hash_ignores_the_notes(self) -> None:
        """A note describes the gatherer, not the project, so it must not break the cache."""
        first = EvidencePack(target_id="demo-target", notes=["one note"])
        assert first.digest() == EvidencePack(target_id="demo-target").digest()

    def test_the_prompt_holds_every_section(self) -> None:
        """Every member reads this exact text, so the rendering lives in one place."""
        pack = EvidencePack(
            target_id="demo-target",
            notes=["a note"],
            files=[EvidenceFile(path="a.py", content="x = 1", truncated=True, size_bytes=99999)],
            hits=[GrepHit(pattern="logger", path="a.py", line=2, text="  logger = x  ")],
            commands=[
                CommandResult(command="uv run pytest", exit_code=0, output="2 passed"),
                CommandResult(command="rm -rf /", skipped=True, reason="Commands are off."),
            ],
        )
        text = pack.to_prompt()
        assert "## Gatherer notes" in text
        assert "- a note" in text
        assert "`a.py:2` matched `logger`: logger = x" in text
        assert "`uv run pytest` exited 0" in text
        assert "2 passed" in text
        assert "`rm -rf /` did not run. Commands are off." in text
        assert "### a.py (truncated)" in text
        assert "found no file" not in text


class TestTheLocalGatherer:
    """Read the disk with the globs and the greps the target declares."""

    def test_the_globs_pick_the_files(self, tree: Path) -> None:
        """The common case."""
        pack = LocalGatherer().gather(make_target(globs=["src/*.py"]), tree)
        assert [item.path for item in pack.files] == ["src/app.py", "src/util.py"]
        assert pack.files[0].content.startswith("import logging")
        assert pack.files[0].truncated is False
        assert pack.root == str(tree.resolve())

    def test_a_skipped_directory_never_reaches_the_pack(self, tree: Path) -> None:
        """A pack holding .git would hash differently after every commit."""
        pack = LocalGatherer().gather(
            make_target(globs=["**/*"], greps=["logger"]),
            tree,
        )
        assert all(".git" not in item.path for item in pack.files)
        assert all(".git" not in hit.path for hit in pack.hits)

    def test_the_greps_search_the_whole_tree(self, tree: Path) -> None:
        """A planted violation often sits in a file no glob names."""
        pack = LocalGatherer().gather(make_target(greps=["getLogger"]), tree)
        assert [(hit.path, hit.line) for hit in pack.hits] == [("src/app.py", 2)]

    def test_no_grep_means_no_search(self, tree: Path) -> None:
        """A target that declares no grep must not pay for a tree walk."""
        pack = LocalGatherer().gather(make_target(globs=["README.md"]), tree)
        assert pack.hits == []

    def test_a_target_that_asks_for_nothing_gets_a_note(self, tree: Path) -> None:
        """A council reading the guidance alone usually produces a weak ballot."""
        pack = LocalGatherer().gather(make_target(), tree)
        assert pack.is_empty() is True
        assert any("declares no glob" in note for note in pack.notes)

    def test_a_directory_match_is_skipped(self, tree: Path) -> None:
        """A glob such as src/* matches the directory too."""
        pack = LocalGatherer().gather(make_target(globs=["*"]), tree)
        assert "src" not in [item.path for item in pack.files]

    def test_the_file_cap_holds_and_says_so(self, tree: Path) -> None:
        """A target matching the whole tree would otherwise fill a context window."""
        pack = LocalGatherer(max_files=1).gather(make_target(globs=["src/*.py"]), tree)
        assert len(pack.files) == 1
        assert any("the pack holds 1" in note for note in pack.notes)

    def test_the_hit_cap_holds_and_says_so(self, tree: Path) -> None:
        """A frequent match says little about the level either way."""
        pack = LocalGatherer(max_hits=1).gather(make_target(greps=["o"]), tree)
        assert len(pack.hits) == 1
        assert any("more than 1 matches" in note for note in pack.notes)

    def test_a_large_file_arrives_truncated_and_marked(self, tmp_path: Path) -> None:
        """A member that reads half a file without knowing it will score badly."""
        (tmp_path / "big.py").write_text("a" * (MAX_FILE_BYTES + 10))
        pack = LocalGatherer(max_file_bytes=10).gather(make_target(globs=["big.py"]), tmp_path)
        assert pack.files[0].truncated is True
        assert len(pack.files[0].content) == 10
        assert pack.files[0].size_bytes == MAX_FILE_BYTES + 10

    def test_a_binary_file_is_recorded_as_a_note(self, tmp_path: Path) -> None:
        """A compiled file holds no text, and the pack says why it is absent."""
        (tmp_path / "blob.bin").write_bytes(b"\xff\xfe\x00binary")
        pack = LocalGatherer().gather(make_target(globs=["blob.bin"]), tmp_path)
        assert pack.files == []
        assert any("not UTF-8" in note for note in pack.notes)

    def test_an_unreadable_file_is_recorded_as_a_note(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A permission error must not end the whole gather."""
        (tmp_path / "locked.py").write_text("x = 1")

        def refuse(self: Path) -> bytes:
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(Path, "read_bytes", refuse)
        pack = LocalGatherer().gather(make_target(globs=["locked.py"]), tmp_path)
        assert pack.files == []
        assert any("could not be read" in note for note in pack.notes)

    def test_an_unreadable_file_during_the_search_is_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The search covers the whole tree, so it meets files it cannot read."""
        (tmp_path / "locked.py").write_text("logger = 1")

        def refuse(self: Path, **kwargs: object) -> str:
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(Path, "read_text", refuse)
        pack = LocalGatherer().gather(make_target(greps=["logger"]), tmp_path)
        assert pack.hits == []

    def test_the_paths_use_forward_slashes(self, tree: Path) -> None:
        """The pack reaches a hash, so the separator has to match on every platform."""
        pack = LocalGatherer().gather(make_target(globs=["src/*.py"]), tree)
        assert all("\\" not in item.path for item in pack.files)

    def test_two_gathers_of_one_tree_hash_the_same(self, tree: Path) -> None:
        """This is what the verdict cache rests on."""
        target = make_target(globs=["src/*.py"], greps=["logger"])
        first = LocalGatherer().gather(target, tree)
        second = LocalGatherer().gather(target, tree)
        assert first.digest() == second.digest()

    def test_a_changed_file_changes_the_hash(self, tree: Path) -> None:
        """A cycle that touches a file has to re-run that target's council."""
        target = make_target(globs=["src/*.py"])
        before = LocalGatherer().gather(target, tree).digest()
        (tree / "src" / "app.py").write_text("import logging\n")
        assert LocalGatherer().gather(target, tree).digest() != before


class TestTheCommands:
    """Run a declared command, or record that it stayed off."""

    def test_a_command_is_off_by_default(self, tree: Path) -> None:
        """A target file is data, and running a string from data is an execution path."""
        pack = LocalGatherer().gather(make_target(commands=["echo hello"]), tree)
        assert pack.commands[0].skipped is True
        assert "Commands are off" in pack.commands[0].reason
        assert pack.commands[0].exit_code is None

    def test_an_allowed_command_runs_and_its_output_lands(self, tree: Path) -> None:
        """The caller opts in, and the output joins the pack."""
        gatherer = LocalGatherer(allow_commands=True)
        pack = gatherer.gather(make_target(commands=["echo hello"]), tree)
        assert pack.commands[0].exit_code == 0
        assert "hello" in pack.commands[0].output
        assert pack.commands[0].skipped is False

    def test_a_failing_command_records_its_code(self, tree: Path) -> None:
        """A failed coverage run is evidence, not an error."""
        gatherer = LocalGatherer(allow_commands=True)
        pack = gatherer.gather(make_target(commands=["exit 3"]), tree)
        assert pack.commands[0].exit_code == 3

    def test_a_slow_command_is_stopped_and_recorded(
        self, tree: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unattended run cannot wait on a command that never returns."""

        def timeout(*args: object, **kwargs: object) -> None:
            raise subprocess.TimeoutExpired(cmd="sleep 600", timeout=0.1)

        monkeypatch.setattr(subprocess, "run", timeout)
        gatherer = LocalGatherer(allow_commands=True, command_timeout=0.1)
        pack = gatherer.gather(make_target(commands=["sleep 600"]), tree)
        assert pack.commands[0].skipped is True
        assert "0.1 seconds" in pack.commands[0].reason


class TestTheProtocol:
    """Hold the seam the agent based gatherer will use later."""

    def test_the_local_gatherer_satisfies_the_protocol(self) -> None:
        """A later implementation drops in with no change to the councils."""
        assert isinstance(LocalGatherer(), Gatherer)

    def test_an_object_with_no_gather_does_not(self) -> None:
        """The protocol is runtime checkable, so a wiring error fails early."""
        assert not isinstance(object(), Gatherer)
