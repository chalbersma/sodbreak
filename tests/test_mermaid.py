"""Tests for the Mermaid renderer.

Two callers depend on this module. ``make docs`` renders a diagram for a page, and the
worker renders a Gantt chart for the Jira summary comment. The second one runs unattended,
so the failure that matters here is a silent one. A merman that exits zero and writes
nothing, or a merman that is missing, has to raise rather than return a path to an empty
file.

Most tests here stub the binary with a small script, so they need no merman and no network.
One test renders for real and skips when merman is absent.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from sodbreak.mermaid import MERMAN, MermaidError, find_merman, render

#: A Gantt chart in the shape the Jira summary writes.
GANTT = """gantt
    title SOD-1, week 2026-W52
    dateFormat YYYY-MM-DD HH:mm
    axisFormat %a %d
    tickInterval 1day
    section Mon 21
    plan 4f2a :2026-12-21 09:04, 9m
    act 4f2a  :2026-12-21 09:13, 94m
"""

#: The first eight bytes of every PNG.
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def fake_merman(directory: Path, body: str) -> Path:
    """Write a stand-in for the merman binary.

    The script reads ``-o`` out of its own arguments, so a test can assert what the module
    asked for as well as what it did with the answer.

    :param directory: Where to write the script.
    :param body: Shell that runs after the arguments are parsed. ``$OUT`` holds the output
        path, ``$IN`` holds the input path, and ``$ARGS`` holds every argument on one line.
    :returns: The path to the script.
    """
    path = directory / MERMAN
    path.write_text(
        "#!/bin/sh\n"
        'ARGS="$*"\n'
        "IN=\n"
        "OUT=\n"
        "while [ $# -gt 0 ]; do\n"
        '  if [ "$1" = "-i" ]; then IN="$2"; fi\n'
        '  if [ "$1" = "-o" ]; then OUT="$2"; fi\n'
        "  shift\n"
        "done\n"
        f"{body}\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


class TestFindingTheBinary:
    """Three lookups, in a fixed order. A wrong order costs a container the override."""

    def test_the_environment_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A container image points at an absolute path, so that path beats PATH."""
        monkeypatch.setenv("MERMAN_CLI", "/opt/bin/merman-cli")
        assert find_merman() == "/opt/bin/merman-cli"

    def test_the_path_comes_next(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """A mise shim and the /opt/bin symlinks both land on PATH."""
        monkeypatch.delenv("MERMAN_CLI", raising=False)
        fake_merman(tmp_path, "exit 0")
        monkeypatch.setenv("PATH", str(tmp_path))
        assert find_merman() == str(tmp_path / MERMAN)

    def test_an_absent_binary_raises(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """The message names the make target, because that is the repair."""
        monkeypatch.delenv("MERMAN_CLI", raising=False)
        monkeypatch.setenv("PATH", str(tmp_path))
        with pytest.raises(MermaidError) as caught:
            find_merman()
        assert "make tools" in str(caught.value)

    def test_mise_which_is_the_last_resort(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """This covers a shell that has mise installed and not activated."""
        monkeypatch.delenv("MERMAN_CLI", raising=False)
        mise = tmp_path / "mise"
        mise.write_text("#!/bin/sh\necho /somewhere/merman-cli\n", encoding="utf-8")
        mise.chmod(mise.stat().st_mode | stat.S_IEXEC)
        monkeypatch.setenv("PATH", str(tmp_path))
        assert find_merman() == "/somewhere/merman-cli"

    def test_a_silent_mise_raises(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """Mise answers nothing when it holds no such tool, and that is not a path."""
        monkeypatch.delenv("MERMAN_CLI", raising=False)
        mise = tmp_path / "mise"
        mise.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        mise.chmod(mise.stat().st_mode | stat.S_IEXEC)
        monkeypatch.setenv("PATH", str(tmp_path))
        with pytest.raises(MermaidError):
            find_merman()


class TestRendering:
    """What the module does with the answer, which is where a silent failure hides."""

    @pytest.fixture(autouse=True)
    def _no_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Keep a developer's own MERMAN_CLI out of every test in this class.

        :param monkeypatch: The pytest patcher.
        """
        monkeypatch.delenv("MERMAN_CLI", raising=False)

    def test_an_empty_source_raises(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """Nothing runs, because merman would draw an empty page and exit zero."""
        monkeypatch.setenv("MERMAN_CLI", str(tmp_path / "never-run"))
        with pytest.raises(MermaidError):
            render("   \n  ", tmp_path / "out.png")

    def test_it_writes_the_file(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """The happy path, with a stub that writes the magic bytes."""
        binary = fake_merman(tmp_path, 'printf "%s" "stub-png" > "$OUT"')
        monkeypatch.setenv("MERMAN_CLI", str(binary))
        out = render(GANTT, tmp_path / "chart.png")
        assert out.read_bytes() == b"stub-png"

    def test_it_makes_the_parent_directory(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A caller writes into a scratch directory that may not exist yet."""
        binary = fake_merman(tmp_path, 'printf "%s" "x" > "$OUT"')
        monkeypatch.setenv("MERMAN_CLI", str(binary))
        out = render(GANTT, tmp_path / "deep" / "deeper" / "chart.png")
        assert out.is_file()

    def test_it_passes_the_scale_and_the_background(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """An opaque background is the point. Jira serves a comment on a white page."""
        binary = fake_merman(tmp_path, 'printf "%s" "$ARGS" > "$OUT"')
        monkeypatch.setenv("MERMAN_CLI", str(binary))
        out = render(GANTT, tmp_path / "chart.png", scale=3, background="white")
        args = out.read_text(encoding="utf-8")
        assert "-s 3" in args
        assert "-b white" in args
        assert "-w" not in args.split()

    def test_the_width_is_optional(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """A Gantt chart of one week needs more than merman's own 800 pixels."""
        binary = fake_merman(tmp_path, 'printf "%s" "$ARGS" > "$OUT"')
        monkeypatch.setenv("MERMAN_CLI", str(binary))
        out = render(GANTT, tmp_path / "chart.png", width=1400)
        assert "-w 1400" in out.read_text(encoding="utf-8")

    def test_a_failed_exit_raises(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """The message carries what merman said, because that names the bad line."""
        binary = fake_merman(tmp_path, '>&2 echo "parse error on line 4"\nexit 2')
        monkeypatch.setenv("MERMAN_CLI", str(binary))
        with pytest.raises(MermaidError) as caught:
            render(GANTT, tmp_path / "chart.png")
        assert "parse error on line 4" in str(caught.value)

    def test_a_silent_success_raises(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """This is the failure the module exists to catch.

        An exit code of zero with no file would otherwise return a path the caller then
        uploads as an empty attachment.
        """
        binary = fake_merman(tmp_path, "exit 0")
        monkeypatch.setenv("MERMAN_CLI", str(binary))
        with pytest.raises(MermaidError) as caught:
            render(GANTT, tmp_path / "chart.png")
        assert "wrote nothing" in str(caught.value)

    def test_an_empty_file_raises(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """A zero byte PNG is the same failure wearing a file name."""
        binary = fake_merman(tmp_path, ': > "$OUT"')
        monkeypatch.setenv("MERMAN_CLI", str(binary))
        with pytest.raises(MermaidError):
            render(GANTT, tmp_path / "chart.png")

    def test_a_hung_render_raises(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """A worker must not block forever on one chart."""
        binary = fake_merman(tmp_path, "sleep 5")
        monkeypatch.setenv("MERMAN_CLI", str(binary))
        monkeypatch.setattr("sodbreak.mermaid.TIMEOUT_SECONDS", 1)
        with pytest.raises(MermaidError) as caught:
            render(GANTT, tmp_path / "chart.png")
        assert "did not finish" in str(caught.value)

    def test_it_reaches_merman_with_an_input_file(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The source goes to a file rather than to standard input.

        merman matches the ``mmdc`` interface, which takes an input path. A caller that
        piped the source would get a usage error rather than a chart.
        """
        binary = fake_merman(tmp_path, 'cat "$IN" > "$OUT"')
        monkeypatch.setenv("MERMAN_CLI", str(binary))
        out = render(GANTT, tmp_path / "chart.png")
        assert out.read_text(encoding="utf-8") == GANTT


class TestTheRealRenderer:
    """One test against the binary this project pins, so a version bump fails here."""

    @pytest.mark.skipif(
        shutil.which(MERMAN) is None and not os.environ.get("MERMAN_CLI"),
        reason="merman is not installed. Run `make tools`.",
    )
    def test_a_gantt_renders_to_a_png(self, tmp_path: Path) -> None:
        """The Jira summary uploads this file, so it has to be a real PNG.

        :param tmp_path: A scratch directory.
        """
        out = render(GANTT, tmp_path / "chart.png", width=1400)
        assert out.read_bytes()[:8] == PNG_MAGIC

    @pytest.mark.skipif(
        shutil.which(MERMAN) is None and not os.environ.get("MERMAN_CLI"),
        reason="merman is not installed. Run `make tools`.",
    )
    def test_a_bad_source_raises(self, tmp_path: Path) -> None:
        """A malformed chart must not reach Jira as an empty image.

        :param tmp_path: A scratch directory.
        """
        with pytest.raises(MermaidError):
            render("gantt\n    dateFormat NOT-A-FORMAT\n    oops :::::\n", tmp_path / "bad.png")


class TestTheDocumentationShim:
    """`docs/conf.py` runs this file, so an import error there breaks `make docs`."""

    def test_it_forwards_to_merman(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """The shim exists because `mermaid_cmd` holds one path and merman has no alias."""
        binary = fake_merman(tmp_path, 'printf "%s" "$ARGS" > "$OUT"')
        monkeypatch.setenv("MERMAN_CLI", str(binary))
        out = tmp_path / "shim.svg"
        shim = Path(__file__).resolve().parent.parent / "docs" / "_tools" / "mmdc.py"
        result = subprocess.run(
            [sys.executable, str(shim), "-i", str(tmp_path / "in.mmd"), "-o", str(out)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert "mmdc" in out.read_text(encoding="utf-8")

    def test_an_absent_binary_exits_one(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Sphinx reads the exit code, so a missing binary must not exit zero."""
        monkeypatch.delenv("MERMAN_CLI", raising=False)
        shim = Path(__file__).resolve().parent.parent / "docs" / "_tools" / "mmdc.py"
        result = subprocess.run(
            [sys.executable, str(shim), "-i", "x.mmd", "-o", "x.svg"],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "PATH": str(tmp_path), "MERMAN_CLI": ""},
        )
        assert result.returncode == 1
        assert "make tools" in result.stderr
