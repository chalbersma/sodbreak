"""Log setup for sodbreak.

A cluster reads JSON, and a developer reads text. :func:`configure_logging` picks one
from the configuration, so neither side needs a flag.

The formatter writes no credential. :data:`REDACTED_KEYS` names the fields it masks, and
:class:`JsonFormatter` masks them in the structured extras. A secret that reaches a log
message as free text is still a leak, so code logs a reference and never a value.

:var REDACTED_KEYS: Extra field names that the formatter masks.
:var MASK: The text that replaces a masked value.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import sys
from typing import Any

# See the note on __all__ in sodbreak.config: autodoc documents these names and no
# imported one, which keeps the docs build free of a third party warning.
__all__ = [
    "MASK",
    "REDACTED_KEYS",
    "JsonFormatter",
    "TextFormatter",
    "configure_logging",
    "get_logger",
]

#: Extra field names the JSON formatter masks before it writes a record.
REDACTED_KEYS: frozenset[str] = frozenset(
    {
        "token",
        "secret",
        "password",
        "api_key",
        "apikey",
        "authorization",
        "jira_token",
        "github_token",
        "bitbucket_token",
    }
)

#: The replacement text for a masked value.
MASK = "**********"

#: Attributes that :class:`logging.LogRecord` always carries. The formatter treats every
#: other attribute as a caller supplied extra and writes it into the JSON object.
_STANDARD_ATTRS: frozenset[str] = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "taskName",
        "thread",
        "threadName",
    }
)


def _redact(key: str, value: Any) -> Any:
    """Mask a value when its key looks like a secret.

    The match is case insensitive and it tests for containment, so ``JIRA_API_KEY``
    masks on the ``api_key`` entry.

    :param key: The extra field name.
    :param value: The field value.
    :returns: :data:`MASK` for a secret key, otherwise the unchanged value.
    """
    lowered = key.lower()
    if any(marker in lowered for marker in REDACTED_KEYS):
        return MASK
    return value


class JsonFormatter(logging.Formatter):
    """Render a log record as one JSON object on one line.

    A cluster log shipper parses one object per line, so the formatter never writes a
    multi line record. A traceback becomes a string field rather than extra lines.
    """

    def format(self, record: logging.LogRecord) -> str:
        """Render one record.

        :param record: The record to render.
        :returns: One line of JSON, with no trailing newline.
        """
        payload: dict[str, Any] = {
            "time": dt.datetime.fromtimestamp(record.created, tz=dt.UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key in _STANDARD_ATTRS or key.startswith("_"):
                continue
            payload[key] = _redact(key, value)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)
        return json.dumps(payload, default=str)


class TextFormatter(logging.Formatter):
    """Render a log record as readable text, with the extras appended.

    A developer reads this one. It keeps the same redaction rules as
    :class:`JsonFormatter`, so turning off JSON does not turn off masking.
    """

    def __init__(self) -> None:
        """Build the formatter with a fixed line layout."""
        super().__init__(fmt="%(asctime)s %(levelname)-8s %(name)s  %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        """Render one record, then append any caller supplied extras.

        :param record: The record to render.
        :returns: The formatted line.
        """
        base = super().format(record)
        extras = {
            key: _redact(key, value)
            for key, value in record.__dict__.items()
            if key not in _STANDARD_ATTRS and not key.startswith("_")
        }
        if not extras:
            return base
        rendered = " ".join(f"{key}={value}" for key, value in sorted(extras.items()))
        return f"{base}  [{rendered}]"


def configure_logging(level: str = "INFO", json_output: bool = True) -> None:
    """Install one handler on the root logger.

    The function replaces every existing root handler. So calling it twice is safe, and
    a second call changes the format rather than doubling the output.

    :param level: A level name, such as ``INFO`` or ``DEBUG``.
    :param json_output: Write JSON when true, readable text when false.
    :raises ValueError: The level name is not a logging level.
    """
    numeric = logging.getLevelNamesMapping().get(level.upper())
    if numeric is None:
        raise ValueError(f"unknown log level {level!r}")

    handler = logging.StreamHandler(stream=sys.stderr)
    handler.setFormatter(JsonFormatter() if json_output else TextFormatter())

    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(numeric)


def get_logger(name: str) -> logging.Logger:
    """Return a logger under the ``sodbreak`` namespace.

    :param name: A module name, usually ``__name__``.
    :returns: The logger.
    """
    return logging.getLogger(name)
