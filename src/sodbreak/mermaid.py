"""Render one Mermaid diagram to a PNG, through merman.

Two callers need this. ``make docs`` renders a diagram for a page, and the worker renders a
Gantt chart for the Jira summary comment. So the binary is pinned in ``mise.toml`` rather
than in ``mise.docs.toml``, and both callers find it here.

merman renders Mermaid in Rust. It needs no browser and no Node, which is why this project
uses it rather than the upstream ``mmdc``. It ships an ``mmdc`` compatible subcommand and
installs no ``mmdc`` alias, so every call here names the subcommand.

merman needs a font to write a PNG. It measures text with a real font and discovers a system
font by default, so no call here passes a font option. A container image has to supply one.
``docker/Dockerfile`` installs ``fonts-dejavu-core`` for that reason.

Nothing in this module reaches the network and nothing reads a credential. It writes the
diagram source to a temporary file, runs one program, and reads the result.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

__all__ = ["MERMAN", "MermaidError", "find_merman", "render"]

LOGGER = logging.getLogger(__name__)

#: The binary that does the work. mise installs it from mise.toml.
MERMAN = "merman-cli"

#: How long one render may take. A Gantt chart of one week renders in well under a second,
#: so a minute here only bounds a hung process.
TIMEOUT_SECONDS = 60


class MermaidError(RuntimeError):
    """A diagram could not be rendered.

    Every caller treats this as a cosmetic failure. The documentation build reports it and
    stops, because a missing diagram is a broken page. The Jira summary drops the chart and
    posts its prose, because the prose is the valuable part.
    """


def find_merman() -> str:
    """Locate the merman binary.

    Three places, in order. ``MERMAN_CLI`` wins, so a container image can point at an
    absolute path. ``PATH`` comes next, which covers a mise shim and the ``/opt/bin``
    symlinks every image holds. ``mise which`` comes last, which covers a shell that has
    mise installed but not activated.

    :raises MermaidError: No merman binary was found anywhere.
    :returns: A path to the binary.
    """
    override = os.environ.get("MERMAN_CLI")
    if override:
        return override

    found = shutil.which(MERMAN)
    if found:
        return found

    mise = shutil.which("mise")
    if mise:
        # The command is a fixed literal and takes no caller supplied value.
        result = subprocess.run(
            [mise, "which", MERMAN],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()

    raise MermaidError(
        f"{MERMAN} not found. Run `make tools`, which installs it from mise.toml, or set "
        "MERMAN_CLI to its path."
    )


def render(
    source: str,
    out_path: Path,
    *,
    scale: int = 2,
    background: str = "white",
    width: int | None = None,
) -> Path:
    """Render one Mermaid diagram to a file.

    The source goes to a temporary file rather than to standard input, because the
    ``mmdc`` interface takes an input path and merman matches it.

    The background is opaque by default. A PNG with a transparent background reads badly in
    Jira, which serves a comment on a white page and a dark page both.

    :param source: The Mermaid text, such as a ``gantt`` block with no code fence.
    :param out_path: Where to write the result. The suffix picks the format, so ``.png``
        writes a PNG and ``.svg`` writes an SVG.
    :param scale: The pixel density multiplier. 2 reads well on a high density display.
    :param background: The background color.
    :param width: The page width in CSS pixels. ``None`` leaves merman's own default, which
        is 800. A wide diagram, such as a Gantt chart of one week, needs more.
    :raises MermaidError: The source is empty, merman is missing, merman failed, or merman
        wrote nothing.
    :returns: ``out_path``, so a caller can chain the call.
    """
    if not source.strip():
        raise MermaidError("A Mermaid diagram needs a source")
    binary = find_merman()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="sodbreak-mermaid-") as scratch:
        in_path = Path(scratch) / "diagram.mmd"
        in_path.write_text(source, encoding="utf-8")
        command = [
            binary,
            "mmdc",
            "-i",
            str(in_path),
            "-o",
            str(out_path),
            "-s",
            str(scale),
            "-b",
            background,
        ]
        if width is not None:
            command += ["-w", str(width)]
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                check=False,
                timeout=TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise MermaidError(f"{MERMAN} did not finish in {TIMEOUT_SECONDS} seconds") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().replace("\n", " ")[:400]
        raise MermaidError(f"{MERMAN} exited {result.returncode}: {detail}")
    if not out_path.is_file() or out_path.stat().st_size == 0:
        raise MermaidError(f"{MERMAN} reported success and wrote nothing to {out_path}")
    LOGGER.debug("rendered a diagram of %d bytes to %s", out_path.stat().st_size, out_path)
    return out_path
