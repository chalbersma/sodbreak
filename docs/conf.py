"""Sphinx configuration for the sodbreak documentation.

Pages use MyST flavored markdown. Docstrings use standard reStructuredText, which gives the
widest tool support, so Napoleon stays off.

Build with ``make docs``, which runs under ``MISE_ENV=docs`` so the diagram renderers are on
the path. The build passes ``-W``, which turns a warning into an error. A broken reference
therefore fails the build rather than shipping.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

DOCS_DIR = Path(__file__).parent.resolve()
REPO_ROOT = DOCS_DIR.parent

# autodoc imports the package, so the source tree has to be importable. An installed
# package works too, and `make docs` runs inside the uv environment where it is installed.
sys.path.insert(0, str(REPO_ROOT / "src"))

# ---------------------------------------------------------------------------------------
# Project
# ---------------------------------------------------------------------------------------

project = "sodbreak"
author = "chalbersma"
# Sphinx requires this exact name, which shadows a builtin. The per-file ignore in
# pyproject.toml covers it, so no inline directive is needed.
copyright = "2026, chalbersma"


def _version() -> str:
    """Read the version from the installed package.

    :returns: The version string, or a placeholder when the package is not installed.
    """
    try:
        from sodbreak import __version__

        return __version__
    except ImportError:  # pragma: no cover - only hit outside the uv environment
        return "0.0.0"


release = _version()
version = release

# ---------------------------------------------------------------------------------------
# Extensions
# ---------------------------------------------------------------------------------------

extensions = [
    "myst_parser",
    "sphinx.ext.autodoc",
    "sphinx.ext.autosummary",
    "sphinx.ext.viewcode",
    "sphinx.ext.intersphinx",
    "sphinx.ext.todo",
    "sphinx_autodoc_typehints",
    "sphinxarg.ext",
    "sphinxcontrib.mermaid",
    "sphinxcontrib.plantuml",
]

templates_path = ["_templates"]
exclude_patterns = [
    "_build",
    "Thumbs.db",
    ".DS_Store",
    # The mmdc shim is a tool, not a page. Sphinx would otherwise warn that it is not
    # in any toctree.
    "_tools/*",
]

# ---------------------------------------------------------------------------------------
# MyST
# ---------------------------------------------------------------------------------------

source_suffix = {
    ".md": "markdown",
    ".rst": "restructuredtext",
}

myst_enable_extensions = [
    "amsmath",
    "attrs_inline",
    "colon_fence",
    "deflist",
    "dollarmath",
    "fieldlist",
    "html_admonition",
    "html_image",
    "linkify",
    "replacements",
    "smartquotes",
    "strikethrough",
    "substitution",
    "tasklist",
]

# `linkify` needs linkify-it-py, which MyST does not pull in. It raises at startup rather
# than warning, so a missing package fails the build. The docs dependency group carries it.

# Give every heading down to level three an anchor, so a cross reference can target a
# section without the page adding an explicit label.
myst_heading_anchors = 3

# ---------------------------------------------------------------------------------------
# autodoc
# ---------------------------------------------------------------------------------------

autodoc_default_options = {
    "members": True,
    "undoc-members": True,
    "show-inheritance": True,
    "member-order": "bysource",
}

# Docstrings are reStructuredText, not Google or NumPy style, so Napoleon is absent from
# the extension list above on purpose.

autodoc_typehints = "description"
autodoc_typehints_description_target = "documented_params"
always_document_param_types = False
typehints_fully_qualified = False

# pydantic generates model fields at import time, and autodoc cannot always resolve their
# annotations to a documented target. Suppressing the reference warning keeps `-W` useful
# for the warnings that signal a real mistake.
nitpicky = False

# A package __init__ re-exports the names its callers need, so `from sodbreak.storage import
# StorageError` works. autodoc documents a name listed in __all__ whatever module defines it,
# so the class gets two pages and the py domain reports two targets for one reference. Both
# targets are correct, and both land on the same class.
#
# This suppression costs little, because `nitpicky` is already off. An unresolvable reference
# is therefore silent with or without this line, and ambiguity is the only python reference
# warning the build can raise. Drop the line if `nitpicky` ever turns on.
suppress_warnings = ["ref.python"]

intersphinx_mapping = {
    "python": ("https://docs.python.org/3", None),
    "pydantic": ("https://docs.pydantic.dev/latest/", None),
    "flask": ("https://flask.palletsprojects.com/en/stable/", None),
}

# ---------------------------------------------------------------------------------------
# Diagrams
# ---------------------------------------------------------------------------------------
# Diagram sources live in docs/diags/. A page references the source file rather than
# inlining the text, so one diagram has one home.

# Render Mermaid to SVG at build time rather than shipping the text and a JavaScript
# renderer. The page then works with no network and no script, and a broken diagram fails
# the build instead of rendering as an empty box in a browser.
mermaid_output_format = "svg"

# The extension splits this string with shlex and appends `-i` and `-o`, then runs it with
# no shell. shlex.join quotes each part, so a path holding a space survives the round trip.
# Running the shim through sys.executable means the file needs no execute bit, which
# survives a checkout on a filesystem that drops the mode.
#
# Both values are strings on purpose. The extension declares each default as a string, and
# Sphinx warns about a type mismatch. A warning fails this build.
mermaid_cmd = shlex.join([sys.executable, str(DOCS_DIR / "_tools" / "mmdc.py")])
mermaid_cmd_shell = "False"
mermaid_verbose = False


def _plantuml_command() -> str:
    """Build the command that runs PlantUML.

    mise installs the jar rather than a native binary, because the native builds skip
    macos-x64. So the command is ``java -jar <path>``. Three sources supply the path, in
    order of precedence: ``PLANTUML_JAR``, then ``mise which``, then ``PATH``.

    :returns: A command string for the ``plantuml`` configuration value.
    """
    jar = os.environ.get("PLANTUML_JAR")

    if not jar:
        mise = shutil.which("mise")
        if mise:
            # The command is a fixed literal and takes no caller supplied value.
            result = subprocess.run(
                [mise, "which", "plantuml.jar"],
                capture_output=True,
                text=True,
                check=False,
                cwd=REPO_ROOT,
            )
            if result.returncode == 0 and result.stdout.strip():
                jar = result.stdout.strip()

    if not jar:
        # A shim on PATH is not a jar, so this path only helps when a real jar sits there.
        found = shutil.which("plantuml.jar")
        if found and found.endswith(".jar"):
            jar = found

    if not jar:
        # Fall back to a bare `plantuml` wrapper, which some package managers install.
        return shutil.which("plantuml") or "plantuml"

    java = shutil.which("java") or "java"
    return f"{java} -jar {jar}"


plantuml = _plantuml_command()
plantuml_output_format = "svg_img"

# PlantUML 1.2026.10 lays out a class diagram with its bundled Smetana engine, so graphviz
# is optional rather than required. I confirmed that by rendering docs/diags/dynamo-keys.puml
# with GRAPHVIZ_DOT pointed at a path that does not exist. The diagram still built.
#
# Install graphviz anyway if a diagram ever lays out badly. Smetana is a port of the graphviz
# layout, and it is close rather than identical. mise does not package graphviz, so that
# install comes from apt or brew.

# ---------------------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------------------

html_theme = "furo"
html_title = f"sodbreak {release}"
html_static_path = ["_static"]
html_theme_options = {
    "source_repository": "https://github.com/chalbersma/sodbreak/",
    "source_branch": "main",
    "source_directory": "docs/",
}

# ---------------------------------------------------------------------------------------
# Misc
# ---------------------------------------------------------------------------------------

todo_include_todos = True

# linkify turns a bare URL into a link. It also flags a URL it cannot reach as a warning
# during a link check, which is a separate builder and not part of `make docs`.
linkcheck_ignore = [
    # The repository may be private, and a link check must not need a credential.
    r"https://github\.com/chalbersma/sodbreak.*",
]
