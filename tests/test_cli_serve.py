"""Cover ``sodbreak serve``.

Only ``--check`` runs the handler to completion. The serving path calls ``app.run``, which
blocks, so :class:`TestTheServingPath` replaces that method and reads the arguments it
received. That is what proves a flag reaches the server rather than only the parser.

``--check`` is worth its own class. A deployment runs it as a readiness check, so a route
that fails to register has to show up in the printed document.
"""

from __future__ import annotations

import argparse
import json
from typing import TYPE_CHECKING, Any

import pytest
from flask import Flask

from sodbreak.cli import serve_cmd
from sodbreak.cli.common import EXIT_OK, EXIT_USAGE
from sodbreak.storage import StorageError

if TYPE_CHECKING:
    from pathlib import Path


def parse(*argv: str) -> argparse.Namespace:
    """Parse the serve arguments.

    :param argv: The command line words.
    :returns: The parsed arguments.
    """
    return serve_cmd.get_argparse().parse_args(argv)


def check(capsys: pytest.CaptureFixture[str], *argv: str) -> list[dict[str, Any]]:
    """Run ``--check`` and read the printed routes.

    :param capsys: The output capture fixture.
    :param argv: Extra command line words.
    :returns: The route list.
    """
    assert serve_cmd.run(parse("--check", *argv)) == EXIT_OK
    return json.loads(capsys.readouterr().out)


class TestTheParser:
    def test_every_flag_defaults_to_none_or_false(self) -> None:
        """A ``None`` default is what lets the configured value win."""
        args = parse()
        assert args.host is None
        assert args.port is None
        assert args.debug is False
        assert args.check is False

    def test_it_carries_the_global_flags(self) -> None:
        """``--config`` and ``--project`` work on every command, including this one."""
        args = parse("--project", "other", "--log-level", "DEBUG")
        assert args.project == "other"
        assert args.log_level == "DEBUG"

    def test_it_sets_the_handler(self) -> None:
        """``sodbreak serve`` dispatches on this attribute."""
        assert parse().handler is serve_cmd.run

    def test_a_port_parses_as_an_integer(self) -> None:
        """``app.run`` wants an integer, and argparse is where the text becomes one."""
        assert parse("--port", "9001").port == 9001

    def test_a_bad_port_is_a_usage_error(self) -> None:
        """The parser exits 2 itself, which is the usage code the rest of the CLI uses."""
        with pytest.raises(SystemExit) as raised:
            parse("--port", "not a number")
        assert raised.value.code == EXIT_USAGE

    def test_the_epilog_names_gunicorn(self) -> None:
        """The development server is wrong for a cluster, so the help text says what is right."""
        assert "gunicorn" in (serve_cmd.get_argparse().epilog or "")


class TestTheCheckFlag:
    def test_it_prints_valid_json(
        self,
        capsys: pytest.CaptureFixture[str],
        no_config_file: Any,
    ) -> None:
        """A readiness check is read by a machine, so the output has to parse."""
        assert isinstance(check(capsys), list)

    def test_every_route_carries_three_fields(
        self,
        capsys: pytest.CaptureFixture[str],
        no_config_file: Any,
    ) -> None:
        """A reader needs the rule, the endpoint, and the methods to act on the output."""
        for route in check(capsys):
            assert set(route) == {"rule", "endpoint", "methods"}

    def test_both_halves_appear(
        self,
        capsys: pytest.CaptureFixture[str],
        no_config_file: Any,
    ) -> None:
        """One process serves the pages and the API, so one check covers both."""
        rules = {route["rule"] for route in check(capsys)}
        assert "/" in rules
        assert "/api/v1/health" in rules

    def test_the_openapi_document_is_registered(
        self,
        capsys: pytest.CaptureFixture[str],
        no_config_file: Any,
    ) -> None:
        """A client builds on the document, so a missing one is a broken deployment."""
        rules = {route["rule"] for route in check(capsys)}
        assert "/api/v1/openapi.json" in rules

    def test_the_routes_are_sorted(
        self,
        capsys: pytest.CaptureFixture[str],
        no_config_file: Any,
    ) -> None:
        """A stable order lets a person compare two runs with ``diff``."""
        rules = [route["rule"] for route in check(capsys)]
        assert rules == sorted(rules)

    def test_no_route_lists_head_or_options(
        self,
        capsys: pytest.CaptureFixture[str],
        no_config_file: Any,
    ) -> None:
        """Werkzeug adds both, and neither tells a reader anything."""
        for route in check(capsys):
            assert "HEAD" not in route["methods"]
            assert "OPTIONS" not in route["methods"]

    def test_the_write_routes_accept_a_post(
        self,
        capsys: pytest.CaptureFixture[str],
        no_config_file: Any,
    ) -> None:
        """Those are the decisions a person makes, and each one arrives as a form."""
        posts = {route["rule"] for route in check(capsys) if "POST" in route["methods"]}
        assert "/p/<project_id>/project/proposal" in posts
        assert "/p/<project_id>/work/<issue_key>/requeue" in posts
        assert "/p/<project_id>/work/<issue_key>/start" in posts
        assert "/p/<project_id>/targets/<target_id>/ticket" in posts

    def test_the_api_accepts_five_writes(
        self,
        capsys: pytest.CaptureFixture[str],
        no_config_file: Any,
    ) -> None:
        """The API reads, with five exceptions, and this check names them.

        ``POST /work/<issue_key>/requeue`` returns a failed issue to the queue.
        ``POST /work/<issue_key>/start`` drops the start delay on a held issue.
        ``POST /work/<issue_key>/rejections`` sends a delivered issue back with a note.
        ``POST /targets/<target_id>/ticket`` makes the worker file a Jira issue.
        ``POST /cycles/<cycle_id>/asks`` queues an ask for the worker.
        Every one of them needs a bearer token and the actor role, and a person reading
        ``sodbreak serve --check`` before a deployment should see all five listed here rather
        than find them later. The ticket route is the one that reaches a system other people
        read.
        """
        wrote = {
            route["rule"]
            for route in check(capsys)
            if route["rule"].startswith("/api/") and route["methods"] != ["GET"]
        }
        assert wrote == {
            "/api/v1/projects/<project_id>/cycles/<cycle_id>/asks",
            "/api/v1/projects/<project_id>/targets/<target_id>/ticket",
            "/api/v1/projects/<project_id>/work/<issue_key>/rejections",
            "/api/v1/projects/<project_id>/work/<issue_key>/requeue",
            "/api/v1/projects/<project_id>/work/<issue_key>/start",
        }

    def test_it_serves_nothing(
        self,
        capsys: pytest.CaptureFixture[str],
        no_config_file: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A readiness check that started a server would never exit."""

        def refuse(self: Flask, **kwargs: Any) -> None:
            """Fail rather than serve.

            :param self: The application.
            :param kwargs: What the handler passed.
            """
            pytest.fail("--check must not serve")

        monkeypatch.setattr(Flask, "run", refuse)
        check(capsys)

    def test_a_moved_prefix_moves_the_api_routes(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        no_config_file: Any,
    ) -> None:
        """The check reads the resolved settings, so a configured prefix shows up."""
        monkeypatch.setenv("SODBREAK_WEB_API_PREFIX", "/v2")
        rules = {route["rule"] for route in check(capsys)}
        assert "/v2/health" in rules


class TestTheServingPath:
    @pytest.fixture
    def served(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
        """Record what ``app.run`` received rather than serving.

        :param monkeypatch: The patching fixture.
        :returns: The recorded keyword arguments.
        """
        seen: dict[str, Any] = {}

        def record(self: Flask, **kwargs: Any) -> None:
            """Record the arguments.

            :param self: The application.
            :param kwargs: What the handler passed.
            """
            seen.update(kwargs)

        monkeypatch.setattr(Flask, "run", record)
        return seen

    def test_it_binds_the_configured_address(
        self,
        served: dict[str, Any],
        no_config_file: Any,
    ) -> None:
        """The default refuses a connection from another host, which is the safe default."""
        assert serve_cmd.run(parse()) == EXIT_OK
        assert served["host"] == "127.0.0.1"
        assert served["port"] == 8000
        assert served["debug"] is False

    def test_a_flag_beats_the_configured_value(
        self,
        served: dict[str, Any],
        no_config_file: Any,
    ) -> None:
        """A flag beats the environment and the file, the same as every other command."""
        serve_cmd.run(parse("--host", "0.0.0.0", "--port", "9100", "--debug"))
        assert served["host"] == "0.0.0.0"
        assert served["port"] == 9100
        assert served["debug"] is True

    def test_the_environment_beats_the_default(
        self,
        served: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        no_config_file: Any,
    ) -> None:
        """A container sets the port through a ConfigMap, not through a flag."""
        monkeypatch.setenv("SODBREAK_WEB_PORT", "9200")
        serve_cmd.run(parse())
        assert served["port"] == 9200

    def test_the_debug_flag_reaches_the_application(
        self,
        served: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        no_config_file: Any,
    ) -> None:
        """The flag has to reach the application too, because the pages read it."""
        built: list[Flask] = []
        from sodbreak.web import app as app_module

        original = app_module.create_app

        def capture(*args: Any, **kwargs: Any) -> Flask:
            """Build the application and keep it.

            :param args: The factory arguments.
            :param kwargs: The factory keyword arguments.
            :returns: The application.
            """
            built.append(original(*args, **kwargs))
            return built[-1]

        monkeypatch.setattr(app_module, "create_app", capture)
        serve_cmd.run(parse("--debug"))
        assert built[0].debug


class TestFailure:
    def test_a_storage_error_exits_with_the_usage_code(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        no_config_file: Any,
    ) -> None:
        """A missing table is a configuration fault, so it reads as a usage error."""
        from sodbreak.web import app as app_module

        def fail(*args: Any, **kwargs: Any) -> None:
            """Fail the way a missing table fails.

            :param args: Ignored.
            :param kwargs: Ignored.
            :raises StorageError: Always.
            """
            raise StorageError("the table sodbreak does not exist")

        monkeypatch.setattr(app_module, "create_app", fail)
        assert serve_cmd.run(parse()) == EXIT_USAGE
        assert "the table sodbreak does not exist" in capsys.readouterr().err

    def test_the_reason_goes_to_the_error_stream(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        no_config_file: Any,
    ) -> None:
        """A readiness check reads standard output, so an error must not land there."""
        from sodbreak.web import app as app_module

        def fail(*args: Any, **kwargs: Any) -> None:
            """Fail.

            :param args: Ignored.
            :param kwargs: Ignored.
            :raises StorageError: Always.
            """
            raise StorageError("no bucket")

        monkeypatch.setattr(app_module, "create_app", fail)
        serve_cmd.run(parse("--check"))
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "no bucket" in captured.err
