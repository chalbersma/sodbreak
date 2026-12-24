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

Run it directly, or through ``python docs/_tools/mmdc.py``. ``docs/conf.py`` does the latter,
because that form needs no execute bit and survives a checkout on Windows.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

#: The binary that does the work. mise installs it from mise.docs.toml.
MERMAN = "merman-cli"


def find_merman() -> str:
    """Locate the merman binary.

    Three places, in order. ``MERMAN_CLI`` wins, so a container image can point at an
    absolute path. ``PATH`` comes next, which covers a mise shim. ``mise which`` comes
    last, which covers a shell that has mise installed but not activated.

    :raises SystemExit: No merman binary was found anywhere.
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

    sys.exit(
        f"{MERMAN} not found. Run `make tools-docs`, which installs it from "
        "mise.docs.toml, or set MERMAN_CLI to its path."
    )


def main(argv: list[str] | None = None) -> int:
    """Forward every argument to ``merman-cli mmdc``.

    :param argv: Arguments to forward. ``None`` reads :data:`sys.argv`.
    :returns: The exit code merman returned.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    # Sphinx supplies the arguments, and the shim runs with no shell.
    command = [find_merman(), "mmdc", *args]
    return subprocess.run(command, check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
