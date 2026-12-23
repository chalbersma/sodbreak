"""The shipped prompt library.

This package holds data, not code. One directory is one prompt type, and it holds one
``prompt.md``. :mod:`sodbreak.councils.prompts` reads this directory, and ``README.md``
explains the format.

An ``__init__.py`` sits here so :mod:`importlib.resources` treats the directory as package
data. A wheel then carries the prompts, and an installed sodbreak needs no checkout.
"""

from __future__ import annotations
