#!/usr/bin/env python3
"""An ``mmdc`` compatible shim over ``merman-cli``.

`sphinxcontrib-mermaid` holds one command path in ``mermaid_cmd``. merman renders Mermaid
in Rust, with no browser and no Node, and it ships an ``mmdc`` compatible subcommand. It
installs no ``mmdc`` alias though, so the one path has to point at something that supplies
the subcommand. This file is that something.

It forwards every argument, so ``-i``, ``-o``, ``-e``, ``-t``, and ``-b`` all behave as the
upstream tool documents.

A Python shim keeps the repository in one language, which is the stated goal. A shell
wrapper would work too and would need a second language in the tree.

Run it through ``python docs/_tools/mmdc.py``, from the project virtual environment.
``docs/conf.py`` does exactly that, with ``sys.executable``, because that form needs no
execute bit and survives a checkout on Windows.

The binary lookup lives in :mod:`sodbreak.mermaid` rather than here. The worker renders a
Gantt chart for the Jira summary comment and needs the same lookup, so one copy serves both.
"""

from __future__ import annotations

import subprocess
import sys

try:
    from sodbreak.mermaid import MermaidError, find_merman
except ImportError:  # pragma: no cover - a shell outside the project environment
    sys.exit(
        "sodbreak is not importable, so this shim cannot find merman. Run it with the "
        "project interpreter, such as `uv run python docs/_tools/mmdc.py`."
    )


def main(argv: list[str] | None = None) -> int:
    """Forward every argument to ``merman-cli mmdc``.

    :param argv: Arguments to forward. ``None`` reads :data:`sys.argv`.
    :returns: The exit code merman returned, or 1 when no merman binary exists.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        binary = find_merman()
    except MermaidError as exc:
        print(exc, file=sys.stderr)
        return 1
    # Sphinx supplies the arguments, and the shim runs with no shell.
    return subprocess.run([binary, "mmdc", *args], check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
