"""Read the file based prompt library, and hash it.

Every instruction a council member reads lives in a markdown file under
:mod:`sodbreak.councils.prompt_library`. One directory holds one prompt type, and the
directory name is the prompt type. :func:`render` loads the file and fills its placeholders.

Three reasons the text sits in a file rather than in a Python string.

1. A person can reword a persona without touching code. The council wording is the thing
   the experiment varies most, and a diff of one markdown file reads better than a diff of a
   string literal.
2. The text gets a content hash. :func:`library_digest` covers every file, and
   :func:`sodbreak.councils.cache.verdict_cache_key` folds that digest into the verdict cache
   key. So a persona edit invalidates a cached verdict rather than carrying a stale judgment
   forward.
3. The prompt and the output model stay apart. pydantic-ai validates the reply against the
   output model in code, so no schema file sits beside the prompt and nothing can drift.

**What this library does not hold.** A one line item renderer stays in code, beside the
model that supplies its fields. ``- `m1` picked level 3`` is coupled to the ballot field
names, so a file would only move the coupling somewhere a reader cannot see it. The library
holds the instruction prose a person would reword.

Both loaders cache, so an edit needs a restart to take effect. A council run is a process,
so that costs nothing in practice.

:var PROMPT_LIBRARY_PACKAGE: The package that holds the prompt files.
:var PROMPT_FILENAME: The file inside one prompt type's directory.
"""

from __future__ import annotations

import hashlib
from functools import cache
from importlib import resources
from pathlib import Path
from string import Formatter

__all__ = [
    "PROMPT_FILENAME",
    "PROMPT_LIBRARY_PACKAGE",
    "PromptError",
    "library_digest",
    "library_path",
    "load_prompt",
    "placeholders",
    "prompt_names",
    "render",
]

#: The package that holds the shipped prompt files.
PROMPT_LIBRARY_PACKAGE = "sodbreak.councils.prompt_library"

#: The file inside one prompt type's directory. The reviewinator library this follows uses
#: the same name, and a fixed name keeps discovery to one directory listing.
PROMPT_FILENAME = "prompt.md"


class PromptError(RuntimeError):
    """A prompt file is absent, or a placeholder it names got no value.

    Both cases are a packaging or a code error rather than an operator error. The message
    names the prompt type and the file, so the fix is one step.
    """


def library_path() -> Path:
    """Return the directory holding the shipped prompt files.

    The path comes from :mod:`importlib.resources` rather than from ``__file__``, so it
    resolves inside an installed wheel as well as in a source checkout.

    :raises PromptError: The library is not a real directory, which happens when the package
        is installed as a zip import.
    :returns: The directory.
    """
    root = resources.files(PROMPT_LIBRARY_PACKAGE)
    try:
        path = Path(str(root))
    except TypeError as exc:  # pragma: no cover - only a zip import reaches this
        raise PromptError(f"cannot read the prompt library at {root!r}") from exc
    if not path.is_dir():  # pragma: no cover - only a zip import reaches this
        raise PromptError(f"the prompt library at {path} is not a directory")
    return path


@cache
def prompt_names() -> tuple[str, ...]:
    """Return every prompt type the library carries.

    A prompt type is a directory holding :data:`PROMPT_FILENAME`. So a new prompt needs no
    edit here and no registration anywhere.

    :returns: The names, sorted.
    """
    root = library_path()
    return tuple(sorted(item.name for item in root.iterdir() if (item / PROMPT_FILENAME).is_file()))


@cache
def load_prompt(name: str) -> str:
    """Return the raw text of one prompt type.

    :param name: The prompt type, which is the directory name.
    :raises PromptError: No such prompt type.
    :returns: The file text, with the trailing newlines removed.
    """
    path = library_path() / name / PROMPT_FILENAME
    if not path.is_file():
        raise PromptError(
            f"no prompt type {name!r} in the library. It carries: {', '.join(prompt_names())}."
        )
    return path.read_text(encoding="utf-8").rstrip("\n")


def placeholders(name: str) -> frozenset[str]:
    """Return the placeholder names one prompt file uses.

    A test reads this to confirm that every call site supplies what its file asks for.

    :param name: The prompt type.
    :returns: The placeholder names.
    """
    return frozenset(field for _, field, _, _ in Formatter().parse(load_prompt(name)) if field)


def render(name: str, /, **values: object) -> str:
    """Load one prompt type and fill its placeholders.

    :param name: The prompt type.
    :param values: One value per placeholder the file names.
    :raises PromptError: The file names a placeholder this call did not supply.
    :returns: The rendered prompt.
    """
    try:
        return load_prompt(name).format(**values)
    except KeyError as exc:
        raise PromptError(
            f"prompt {name!r} names the placeholder {exc.args[0]!r}, and this call supplied "
            f"only: {', '.join(sorted(values)) or 'nothing'}."
        ) from exc


@cache
def library_digest() -> str:
    """Return the content hash of the whole prompt library.

    The verdict cache folds this in, so an edit to any prompt invalidates a cached verdict.
    The hash covers the name and the text of every file, so a renamed prompt changes it too.

    :returns: A hex sha256 digest.
    """
    digest = hashlib.sha256()
    for name in prompt_names():
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(load_prompt(name).encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()
