"""The target library, and the code that reads it.

A target is one markdown file. The YAML frontmatter carries the metadata. The markdown body
carries the guidance a council reads. :mod:`sodbreak.models.target` holds the model, and
this package holds the input and output.

:mod:`sodbreak.targets.loader`
    Reads one file or one directory. It validates against the model and fails loudly on a
    bad file, so a typo in a policy never reaches a council as a silent default.
:mod:`sodbreak.targets.registry`
    Holds a loaded set and answers the questions the loop asks. The main one is "which
    targets are active at this maturity".

The shipped library sits in :mod:`sodbreak.targets.library` as package data, so an
installed wheel carries it. :func:`library_path` finds it, and a project can point at its
own directory instead.
"""

from __future__ import annotations

from importlib import resources
from pathlib import Path

__all__ = [
    "LIBRARY_PACKAGE",
    "library_path",
]

#: The package that holds the shipped target files.
LIBRARY_PACKAGE = "sodbreak.targets.library"


def library_path() -> Path:
    """Return the directory holding the shipped target files.

    The path comes from :mod:`importlib.resources` rather than from ``__file__``, so it
    resolves inside an installed wheel as well as in a source checkout.

    :raises RuntimeError: The library is not a real directory, which happens when the
        package is installed as a zip import.
    :returns: The directory.
    """
    root = resources.files(LIBRARY_PACKAGE)
    try:
        path = Path(str(root))
    except TypeError as exc:  # pragma: no cover - only a zip import reaches this
        raise RuntimeError(f"cannot read the target library at {root!r}") from exc
    if not path.is_dir():  # pragma: no cover - only a zip import reaches this
        raise RuntimeError(f"the target library at {path} is not a directory")
    return path
