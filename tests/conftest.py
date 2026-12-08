"""Shared fixtures.

Two rules shape this file.

First, a test must not read the developer's own environment. `direnv` loads ``.envrc`` into
the shell, so a real Jira token or a real table name could reach a test run and change the
result. :func:`isolate_environment` is autouse, so every test starts from a clean
environment whatever the shell holds.

Second, a test must not reach the network. No fixture here builds an HTTP client or a model
client. Model calls use pydantic-ai ``TestModel``, and AWS calls use `moto`.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

#: Environment prefixes that a test run must not inherit from the shell.
_LEAKY_PREFIXES = (
    "SODBREAK_",
    "AWS_",
    "ANTHROPIC_",
    "FIREWORKS_",
    "OPENAI_",
    "LITELLM_",
)

#: Individual variables that a test run must not inherit.
_LEAKY_NAMES = ("JIRA_TOKEN", "GITHUB_TOKEN", "BITBUCKET_TOKEN")


@pytest.fixture(autouse=True)
def isolate_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove every variable that could change a test result.

    `direnv` populates the shell from ``.envrc``, so a developer running the suite locally
    would otherwise get a different result than CI. That difference is the kind that costs
    an afternoon.

    :param monkeypatch: The pytest environment patcher.
    """
    for name in list(os.environ):
        if name.startswith(_LEAKY_PREFIXES) or name in _LEAKY_NAMES:
            monkeypatch.delenv(name, raising=False)


@pytest.fixture
def repo_root() -> Path:
    """Return the repository root.

    :returns: The directory holding ``pyproject.toml``.
    """
    return Path(__file__).resolve().parent.parent


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    """Write a small TOML configuration file and return its path.

    The file sets a handful of values that differ from the defaults, so a test can tell a
    loaded value from a default one.

    :param tmp_path: A per test temporary directory.
    :returns: The path to the written file.
    """
    path = tmp_path / "sodbreak.toml"
    path.write_text(
        """
[project]
id = "fixture"
maturity = 5

[council.default]
members = 3
rounds = 1
aggregator = "president"
model_mix = ["councilor.deep"]

[models]
"councilor.deep" = "test"

[storage]
table_name = "fixture-table"

[logs]
level = "WARNING"
json_output = false
""",
        encoding="utf-8",
    )
    return path


@pytest.fixture
def no_config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Run a test from a directory holding no configuration file.

    :func:`sodbreak.config.load_settings` searches relative paths, so the working directory
    decides whether the repository's own ``config/sodbreak.toml`` applies. A test about
    defaults has to run somewhere else.

    :param tmp_path: A per test temporary directory.
    :param monkeypatch: The pytest patcher, used to change the working directory.
    :yields: The temporary working directory.
    """
    monkeypatch.chdir(tmp_path)
    yield tmp_path
