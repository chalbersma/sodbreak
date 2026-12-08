"""Tests for :mod:`sodbreak.logging`.

The redaction tests carry the weight. A council transcript, a Jira call, and an Act run all
log structured extras, so a formatter that writes a token writes it to the cluster log sink
as well. The tests therefore check both formatters, because turning off JSON must not turn
off masking.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator

import pytest

from sodbreak.logging import (
    MASK,
    REDACTED_KEYS,
    JsonFormatter,
    TextFormatter,
    configure_logging,
    get_logger,
)


@pytest.fixture(autouse=True)
def restore_root_logger() -> Iterator[None]:
    """Put the root logger back after a test changes it.

    :func:`configure_logging` replaces every root handler. Without this fixture the first
    test that calls it would redirect the output of every later test.

    :yields: Nothing. The teardown restores the handlers and the level.
    """
    root = logging.getLogger()
    handlers = list(root.handlers)
    level = root.level
    yield
    for handler in list(root.handlers):
        root.removeHandler(handler)
    for handler in handlers:
        root.addHandler(handler)
    root.setLevel(level)


def _record(message: str = "hello", **extras: object) -> logging.LogRecord:
    """Build one log record with caller supplied extras.

    :param message: The log message.
    :param extras: Structured fields, as a caller passes through ``extra=``.
    :returns: The record.
    """
    record = logging.LogRecord(
        name="sodbreak.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=message,
        args=(),
        exc_info=None,
    )
    for key, value in extras.items():
        setattr(record, key, value)
    return record


class TestJsonFormatter:
    """A cluster log shipper parses one JSON object per line."""

    def test_the_output_is_one_line_of_json(self) -> None:
        output = JsonFormatter().format(_record())
        assert "\n" not in output
        assert json.loads(output)["message"] == "hello"

    def test_the_standard_fields_are_present(self) -> None:
        payload = json.loads(JsonFormatter().format(_record()))
        assert payload["level"] == "INFO"
        assert payload["logger"] == "sodbreak.test"
        assert payload["time"].endswith("+00:00")

    def test_an_extra_reaches_the_payload(self) -> None:
        payload = json.loads(JsonFormatter().format(_record(cycle_id="c-1", members=5)))
        assert payload["cycle_id"] == "c-1"
        assert payload["members"] == 5

    def test_a_message_argument_renders(self) -> None:
        record = logging.LogRecord(
            name="sodbreak.test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="ran %d councils",
            args=(3,),
            exc_info=None,
        )
        assert json.loads(JsonFormatter().format(record))["message"] == "ran 3 councils"

    def test_an_unserializable_value_does_not_raise(self) -> None:
        """A domain object may reach a log call. A crash in the logger is never acceptable."""
        payload = json.loads(JsonFormatter().format(_record(shape=object())))
        assert isinstance(payload["shape"], str)

    def test_a_traceback_becomes_one_field(self) -> None:
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            import sys

            record = _record()
            record.exc_info = sys.exc_info()
        payload = json.loads(JsonFormatter().format(record))
        assert "RuntimeError: boom" in payload["exception"]
        assert "\n" not in JsonFormatter().format(record)

    def test_stack_info_becomes_one_field(self) -> None:
        record = _record()
        record.stack_info = 'File "x.py", line 1'
        assert "stack" in json.loads(JsonFormatter().format(record))


class TestRedaction:
    """The masking rules, checked field name by field name."""

    @pytest.mark.parametrize("key", sorted(REDACTED_KEYS))
    def test_every_named_key_masks(self, key: str) -> None:
        payload = json.loads(JsonFormatter().format(_record(**{key: "not-a-real-value"})))
        assert payload[key] == MASK

    @pytest.mark.parametrize(
        "key",
        ["JIRA_TOKEN", "Authorization", "x_api_key", "service_password", "clientSecret"],
    )
    def test_the_match_is_case_insensitive_and_partial(self, key: str) -> None:
        """``JIRA_API_KEY`` masks on the ``api_key`` entry, so a prefix cannot slip past."""
        payload = json.loads(JsonFormatter().format(_record(**{key: "not-a-real-value"})))
        assert payload[key] == MASK

    def test_an_ordinary_field_survives(self) -> None:
        payload = json.loads(JsonFormatter().format(_record(target_id="owasp-a03-injection")))
        assert payload["target_id"] == "owasp-a03-injection"

    def test_the_text_formatter_masks_too(self) -> None:
        """Turning off JSON must not turn off masking."""
        output = TextFormatter().format(_record(jira_token="not-a-real-value"))
        assert "not-a-real-value" not in output
        assert MASK in output

    def test_the_text_formatter_appends_sorted_extras(self) -> None:
        output = TextFormatter().format(_record(zeta="2", alpha="1"))
        assert output.endswith("[alpha=1 zeta=2]")

    def test_the_text_formatter_omits_an_empty_extra_block(self) -> None:
        assert not TextFormatter().format(_record()).endswith("]")

    def test_the_text_formatter_writes_the_message(self) -> None:
        assert "hello" in TextFormatter().format(_record())


class TestConfigureLogging:
    """One handler, whatever the caller does."""

    def test_json_output_installs_the_json_formatter(self) -> None:
        configure_logging(level="DEBUG", json_output=True)
        root = logging.getLogger()
        assert len(root.handlers) == 1
        assert isinstance(root.handlers[0].formatter, JsonFormatter)
        assert root.level == logging.DEBUG

    def test_text_output_installs_the_text_formatter(self) -> None:
        configure_logging(json_output=False)
        assert isinstance(logging.getLogger().handlers[0].formatter, TextFormatter)

    def test_a_second_call_replaces_rather_than_adds(self) -> None:
        """A command that builds settings twice must not log every line twice."""
        configure_logging()
        configure_logging()
        configure_logging(json_output=False)
        assert len(logging.getLogger().handlers) == 1

    def test_a_lowercase_level_name_works(self) -> None:
        configure_logging(level="warning")
        assert logging.getLogger().level == logging.WARNING

    def test_an_unknown_level_raises(self) -> None:
        with pytest.raises(ValueError, match="unknown log level"):
            configure_logging(level="LOUD")

    def test_a_configured_run_writes_json_to_stderr(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        configure_logging(level="INFO")
        get_logger("sodbreak.test").info("cycle started", extra={"cycle_id": "c-1"})
        payload = json.loads(capsys.readouterr().err.strip())
        assert payload["message"] == "cycle started"
        assert payload["cycle_id"] == "c-1"

    def test_a_secret_in_an_extra_never_reaches_the_stream(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The end to end check, because the unit tests alone could pass a broken wiring."""
        configure_logging(level="INFO")
        get_logger("sodbreak.test").info("calling jira", extra={"jira_token": "not-a-real-value"})
        assert "not-a-real-value" not in capsys.readouterr().err


class TestGetLogger:
    def test_it_returns_the_named_logger(self) -> None:
        assert get_logger("sodbreak.councils").name == "sodbreak.councils"
