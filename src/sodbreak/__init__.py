"""sodbreak: a Python focused AI powered synthetic development team.

The package builds a governed agent loop. Jira supplies work. A library of markdown
policy files, called targets, says what good means. Councils of language models score
the project against those targets, and the scores steer the next cycle.

The four stages of one cycle are Improve, Plan, Act, and Observe.

:var __version__: The distribution version, read from the installed metadata.
"""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("sodbreak")
except PackageNotFoundError:  # pragma: no cover - only hit in a source tree with no install
    __version__ = "0.0.0.dev0"

__all__ = ["__version__"]
