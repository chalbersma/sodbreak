"""Tests for :mod:`sodbreak.act.redaction`.

One property carries the weight. A value the redactor knows appears in nothing it returns,
whatever shape the input had. The rest covers the two edges that would make it useless: a
short value that would blank out ordinary text, and a value nested inside another.
"""

from __future__ import annotations

import datetime as dt

from sodbreak.act.protocol import ActEvent, ActResult, ActStepOutcome, ActStepStatus
from sodbreak.act.redaction import MIN_LENGTH, PLACEHOLDER, Redactor
from sodbreak.config import Settings

#: Values no test prints. Neither is a real credential.
TOKEN = "not-a-real-token-value-9f1c"
KEY = "not-a-real-key-2b7e"

NOW = dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.UTC)


def redactor() -> Redactor:
    return Redactor.of({"API_TOKEN": TOKEN, "SIGNING_KEY": KEY})


class TestBuilding:
    def test_an_empty_mapping_redacts_nothing(self) -> None:
        empty = Redactor.of({})
        assert not empty
        assert empty.text(TOKEN) == TOKEN
        assert empty.apply({"a": [TOKEN]}) == {"a": [TOKEN]}

    def test_a_short_value_is_left_out(self) -> None:
        """A three character value matches ordinary text and would blank the transcript."""
        short = "x" * (MIN_LENGTH - 1)
        built = Redactor.of({"SHORT": short, "LONG": TOKEN})
        assert [name for name, _ in built.values] == ["LONG"]

    def test_the_longest_value_comes_first(self) -> None:
        """A value that contains another is replaced whole rather than in pieces."""
        built = Redactor.of({"INNER": "abcdefgh", "OUTER": "xx-abcdefgh-yy"})
        assert [name for name, _ in built.values] == ["OUTER", "INNER"]
        assert built.text("see xx-abcdefgh-yy here") == "see [REDACTED:OUTER] here"

    def test_from_settings_reads_the_sandbox_values(self) -> None:
        settings = Settings().with_sandbox({"API_TOKEN": TOKEN})
        built = Redactor.from_settings(settings)
        assert built.text(f"token={TOKEN}") == "token=[REDACTED:API_TOKEN]"

    def test_settings_with_no_sandbox_secret_build_an_empty_redactor(self) -> None:
        assert not Redactor.from_settings(Settings())

    def test_the_patterns_escape_the_value(self) -> None:
        built = Redactor.of({"DOTTED": "a.b+c(d)efgh"})
        assert built.patterns() == {"DOTTED": r"a\.b\+c\(d\)efgh"}


class TestText:
    def test_every_occurrence_is_replaced(self) -> None:
        text = f"first {TOKEN} then {KEY} then {TOKEN} again"
        out = redactor().text(text)
        assert TOKEN not in out
        assert KEY not in out
        assert out.count(PLACEHOLDER.format(name="API_TOKEN")) == 2
        assert out.count(PLACEHOLDER.format(name="SIGNING_KEY")) == 1

    def test_text_without_a_value_is_unchanged(self) -> None:
        assert redactor().text("nothing to see") == "nothing to see"


class TestApply:
    def test_it_walks_mappings_lists_and_tuples(self) -> None:
        shape = {
            "a": TOKEN,
            "b": [KEY, {"c": TOKEN}],
            "d": (TOKEN,),
            "e": 3,
            "f": None,
        }
        out = redactor().apply(shape)
        flat = str(out)
        assert TOKEN not in flat
        assert KEY not in flat
        assert out["e"] == 3
        assert out["f"] is None
        assert isinstance(out["d"], tuple)

    def test_a_non_text_leaf_passes_through(self) -> None:
        assert redactor().apply(42) == 42


class TestEventsAndResults:
    def test_event_payloads_are_redacted(self) -> None:
        events = [ActEvent(type="tools", at=NOW, payload={"calls": [f"echo {TOKEN}"]})]
        out = redactor().events(events)
        assert TOKEN not in str(out[0].payload)
        assert out[0].type == "tools"
        assert out[0].at == NOW

    def test_an_empty_redactor_returns_the_same_list(self) -> None:
        events = [ActEvent(type="tools", at=NOW, payload={})]
        assert Redactor.of({}).events(events) is events

    def test_a_result_is_redacted_everywhere_text_lives(self) -> None:
        result = ActResult(
            cycle_id="cy-1",
            output=f"done, the key was {KEY}",
            error=f"failed with {TOKEN}",
            steps=[
                ActStepOutcome(
                    step_id="s1",
                    status=ActStepStatus.FAILED,
                    summary=f"printed {TOKEN}",
                    error=f"saw {KEY}",
                )
            ],
            events=[ActEvent(type="result", at=NOW, payload={"summary": TOKEN})],
            tool_calls=["shell"],
        )
        out = redactor().result(result)
        text = f"{out.output} {out.error} {out.steps[0].summary} {out.steps[0].error} "
        text += str(out.events[0].payload)
        assert TOKEN not in text
        assert KEY not in text
        assert out.tool_calls == ["shell"]
        assert out.steps[0].status is ActStepStatus.FAILED

    def test_a_result_with_no_error_keeps_none(self) -> None:
        result = ActResult(cycle_id="cy-1", output="fine")
        out = redactor().result(result)
        assert out.error is None
        assert out.output == "fine"

    def test_an_empty_redactor_returns_the_same_result(self) -> None:
        result = ActResult(cycle_id="cy-1", output=TOKEN)
        assert Redactor.of({}).result(result) is result
