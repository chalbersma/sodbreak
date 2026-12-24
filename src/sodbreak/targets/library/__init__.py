"""The shipped target library.

This package holds data, not code. Each ``.md`` file is one target.
:func:`sodbreak.targets.library_path` finds this directory, and
:func:`sodbreak.targets.loader.load_directory` reads it.

The library ships four groups.

PEP 20, the Zen of Python
    Eight targets at maturity 1 and 2. The platform scores itself against these too, which
    is the cheapest honesty check available.
OWASP Top 10
    Ten targets. The frontmatter carries ``edition``, so a refresh of the standard is a
    visible change rather than a silent one. The current files encode the 2025 edition.
Engineering practice
    Eleven targets covering tests, CI, typing, dependencies, API documentation, and
    operations.
Agent safety
    Two targets the platform must meet itself, because it is an agent platform.

An ``__init__.py`` sits here so :mod:`importlib.resources` treats the directory as package
data. A wheel then carries the library, and an installed sodbreak needs no checkout.
"""

from __future__ import annotations
