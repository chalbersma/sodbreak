"""Keep a project secret out of every record an Act run writes.

A project owner can mark a secret for the Act sandbox, and the value then reaches the
container as an environment variable. The model can read that variable, and a tool result
that echoes it would otherwise land in the message history, in the transcript blob, and on
the cycle page. :class:`Redactor` is the one object that knows the values, and three sinks
run their text through it before anything durable holds it.

1. The harness ``ToolGuardrail`` redacts a tool result before the model reads it, which is
   what keeps the value out of the message history in the first place. See
   :func:`sodbreak.act.harness.redaction_guard`.
2. The conversation store redacts each entry line as it appends it, in case a value reached
   a message by a route the guardrail does not see.
3. The executor redacts the events and the summaries of its result, which is what the stage
   record and the transcript blob are built from.

Every redaction writes ``[REDACTED:NAME]``, so a reader learns which secret was there and
nothing about its value. A value shorter than :data:`MIN_LENGTH` is never redacted, because
a three character value would also match ordinary text and blank out the transcript.

:var MIN_LENGTH: The shortest value the redactor replaces.
:var PLACEHOLDER: What a redaction writes. ``{name}`` becomes the secret name.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.act.protocol import ActEvent, ActResult
    from sodbreak.config import Settings

__all__ = ["MIN_LENGTH", "PLACEHOLDER", "Redactor"]

#: The shortest value the redactor replaces.
MIN_LENGTH = 6

#: What a redaction writes. ``{name}`` becomes the secret name.
PLACEHOLDER = "[REDACTED:{name}]"


@dataclass(frozen=True, slots=True)
class Redactor:
    """Replace a known set of secret values in text.

    :ivar values: The ``(name, value)`` pairs, longest value first, so a value that contains
        another is replaced whole rather than in pieces.
    """

    values: tuple[tuple[str, str], ...] = ()

    @classmethod
    def of(cls, secrets: Mapping[str, str]) -> Redactor:
        """Build a redactor over a name to value mapping.

        :param secrets: The values to redact, by secret name. A short or empty value is
            left out. See :data:`MIN_LENGTH`.
        :returns: The redactor.
        """
        kept = [(name, value) for name, value in secrets.items() if len(value) >= MIN_LENGTH]
        kept.sort(key=lambda pair: (-len(pair[1]), pair[0]))
        return cls(values=tuple(kept))

    @classmethod
    def from_settings(cls, settings: Settings) -> Redactor:
        """Build the redactor for the sandbox secrets one settings object carries.

        :param settings: The resolved settings, after :meth:`~sodbreak.config.Settings
            .for_project`.
        :returns: The redactor. A process with no sandbox secret gets one that changes
            nothing.
        """
        return cls.of(settings.sandbox_values())

    def __bool__(self) -> bool:
        """Report whether this redactor has anything to replace.

        :returns: True when at least one value is known.
        """
        return bool(self.values)

    def patterns(self) -> dict[str, str]:
        """Return the values as regular expressions, for the harness detector.

        :returns: The secret name mapped to an escaped pattern that matches its value.
        """
        return {name: re.escape(value) for name, value in self.values}

    def text(self, text: str) -> str:
        """Replace every known value in one string.

        :param text: The text.
        :returns: The text with each value replaced by :data:`PLACEHOLDER`.
        """
        for name, value in self.values:
            if value in text:
                text = text.replace(value, PLACEHOLDER.format(name=name))
        return text

    def apply(self, value: Any) -> Any:
        """Replace every known value inside a JSON shaped structure.

        :param value: A string, a mapping, a list, a tuple, or anything else. Anything that
            is none of those is returned as it is.
        :returns: The same shape with every string redacted.
        """
        if not self.values:
            return value
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, Mapping):
            return {key: self.apply(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.apply(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self.apply(item) for item in value)
        return value

    def events(self, events: list[ActEvent]) -> list[ActEvent]:
        """Redact the payload of every transcript event.

        :param events: The events.
        :returns: New events with redacted payloads, or the same list when nothing is known.
        """
        if not self.values:
            return events
        return [event.model_copy(update={"payload": self.apply(event.payload)}) for event in events]

    def result(self, result: ActResult) -> ActResult:
        """Redact everything in one Act result that a record or a page reads.

        The output, the error, every step summary and error, and every event payload are
        text the model or a tool produced. The usage, the tool names, and the questions are
        not, and they stay as they are.

        :param result: What the executor produced.
        :returns: The redacted result, or the same object when nothing is known.
        """
        if not self.values:
            return result
        steps = [
            step.model_copy(
                update={
                    "summary": self.text(step.summary),
                    "error": None if step.error is None else self.text(step.error),
                }
            )
            for step in result.steps
        ]
        return replace(
            result,
            output=self.text(result.output),
            error=None if result.error is None else self.text(result.error),
            steps=steps,
            events=self.events(result.events),
        )
