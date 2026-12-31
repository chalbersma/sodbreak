"""Cover the gunicorn entry point.

The module builds one application at import time, because gunicorn needs a module level
callable. So the test imports the module rather than calling a function. It reloads the
module too, because another test may have imported it already and a cached module would
make this test prove nothing.

A worker takes no command line argument, so every value here comes from the environment
and from the TOML file. That is the property these tests check.
"""

from __future__ import annotations

import importlib
import sys
from typing import TYPE_CHECKING, Any

import pytest
from flask import Flask

from sodbreak.web.context import EXTENSION_KEY

if TYPE_CHECKING:
    from pathlib import Path

MODULE = "sodbreak.web.wsgi"


def load(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Import the entry point fresh.

    :param monkeypatch: The patching fixture, used to keep the import out of the cache.
    :returns: The imported module.
    """
    monkeypatch.setenv("SODBREAK_STORAGE_BACKEND", "memory")
    monkeypatch.delitem(sys.modules, MODULE, raising=False)
    return importlib.import_module(MODULE)


class TestTheEntryPoint:
    def test_it_builds_an_application(
        self,
        monkeypatch: pytest.MonkeyPatch,
        no_config_file: Path,
    ) -> None:
        """``gunicorn sodbreak.web.wsgi:application`` imports this name and calls it."""
        assert isinstance(load(monkeypatch).application, Flask)

    def test_the_application_carries_the_context(
        self,
        monkeypatch: pytest.MonkeyPatch,
        no_config_file: Path,
    ) -> None:
        """A worker that imports without the context would 500 on its first request."""
        assert EXTENSION_KEY in load(monkeypatch).application.extensions

    def test_both_halves_answer(
        self,
        monkeypatch: pytest.MonkeyPatch,
        no_config_file: Path,
    ) -> None:
        """One worker serves the pages and the API, the same as the development server.

        No login is configured here, so the page half answers with the redirect to the login
        rather than with the page. That is the gate working, and the redirect is the proof
        that the page half is wired.
        """
        client = load(monkeypatch).application.test_client()
        response = client.get("/")
        assert response.status_code == 302
        assert "/auth/login" in response.headers["Location"]
        assert client.get("/auth/login").status_code == 200
        assert client.get("/api/v1/health").status_code == 200

    def test_the_environment_configures_it(
        self,
        monkeypatch: pytest.MonkeyPatch,
        no_config_file: Path,
    ) -> None:
        """A ConfigMap is the only way a worker gets a value, so this path has to work."""
        monkeypatch.setenv("SODBREAK_PROJECT_ID", "another-project")
        module = load(monkeypatch)
        assert module.application.jinja_env.globals["project_id"] == "another-project"

    def test_it_exports_the_one_name(
        self,
        monkeypatch: pytest.MonkeyPatch,
        no_config_file: Path,
    ) -> None:
        """A worker names it on the command line, so the export list has to agree."""
        assert load(monkeypatch).__all__ == ["application"]
