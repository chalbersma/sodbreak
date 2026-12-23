"""Shared fixtures.

Two rules shape this file.

First, a test must not read the developer's own environment. `direnv` loads ``.envrc`` into
the shell, so a real Jira token or a real table name could reach a test run and change the
result. :func:`isolate_environment` is autouse, so every test starts from a clean
environment whatever the shell holds.

Second, a test must not reach the network. No fixture here builds an HTTP client or a model
client. Model calls use pydantic-ai ``TestModel``, and AWS calls use `moto`.

:func:`mocked_aws` lives here rather than in one test module, because both the storage tests
and the ``sodbreak storage`` command tests need it. A later phase needs it too.

:var AWS_REGION: The region every mocked test runs in.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from moto import mock_aws

#: The region every mocked AWS test runs in.
AWS_REGION = "us-east-1"

#: Environment prefixes that a test run must not inherit from the shell.
#:
#: Every variable in :data:`sodbreak.llm.providers.PROVIDERS` has to match one of these.
#: ``test_llm_providers.py`` asserts that, so a new provider cannot leak a developer's key
#: into a test run without failing the suite first.
_LEAKY_PREFIXES = (
    "SODBREAK_",
    "AWS_",
    "ANTHROPIC_",
    "FIREWORKS_",
    "OPENAI_",
    "LITELLM_",
    "OLLAMA_",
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
def aws_credentials(monkeypatch: pytest.MonkeyPatch, isolate_environment: None) -> None:
    """Set throwaway AWS credentials for `moto`.

    :func:`isolate_environment` removes every ``AWS_`` variable, which is what stops a test
    from reaching a real account. `moto` still needs a credential to exist, so this fixture
    puts fake ones back. It names the isolation fixture, so the order is explicit rather
    than incidental.

    :param monkeypatch: The pytest environment patcher.
    :param isolate_environment: The autouse isolation fixture, named for ordering.
    """
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(name, "not-a-real-testing-credential")
    monkeypatch.setenv("AWS_DEFAULT_REGION", AWS_REGION)


@pytest.fixture
def reachable_providers(monkeypatch: pytest.MonkeyPatch, isolate_environment: None) -> None:
    """Set a throwaway value for every credential a run cannot start without.

    :func:`sodbreak.cli.common.refuse_unreachable_roles` stops a run when a configured role
    has no credential. A test that checks something else, such as which executor a flag
    picks, then fails on the gate rather than on its own subject. This fixture satisfies the
    gate and nothing more.

    The values come from :data:`sodbreak.llm.providers.PROVIDERS`, so a new required
    credential needs no edit here. No value is real, and no test here opens a socket.

    :param monkeypatch: The pytest environment patcher.
    :param isolate_environment: The autouse isolation fixture, named for ordering.
    """
    from sodbreak.llm.providers import PROVIDERS

    for spec in PROVIDERS.values():
        for arg in spec.args:
            if arg.required:
                monkeypatch.setenv(arg.env_var, "not-a-real-testing-credential")


@pytest.fixture
def mocked_aws(aws_credentials: None) -> Iterator[None]:
    """Start `moto` for one test.

    Every boto3 client built inside this fixture reaches the mock. A client built before it
    would reach real AWS, which is why :mod:`sodbreak.storage.dynamo` and
    :mod:`sodbreak.storage.blobs` build their clients lazily.

    :param aws_credentials: The fake credentials, named for ordering.
    :yields: Nothing. The mock stays up for the test body.
    """
    with mock_aws():
        yield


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
