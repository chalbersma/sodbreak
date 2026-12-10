"""Prove the sweep measures what it claims, and that the review gate holds.

Three properties carry more weight than the rest.

A metric no case could measure reads ``n/a`` rather than zero. A zero in the
``direction_acc`` column reads as a council that got every direction wrong, which is a
different claim from "no case stated a direction".

A council that raises becomes one recorded error rather than a lost grid. A grid halfway
through has already spent the money for the earlier shapes.

:meth:`SweepResult.write` refuses while any golden case carries ``reviewed: false``. One
model's judgment must not quietly become the benchmark.

Every test here runs a scripted model. An empty :class:`ModelRegistry` is the cheapest proof
that no model call happened, because the agent builder raises before any call reaches a
provider.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from sodbreak.config import Aggregator, CouncilShape, ElectionStrategy
from sodbreak.councils.assessment import AssessmentResult
from sodbreak.councils.evidence import EvidenceFile, EvidencePack, LocalGatherer
from sodbreak.councils.sweep import (
    COLUMNS,
    NOT_MEASURED,
    CaseOutcome,
    ReviewGateError,
    ShapeReport,
    ShapeSpec,
    Sweep,
    SweepResult,
    citation_hit,
    same_path,
    shape_grid,
    shape_label,
)
from sodbreak.golden import CaseKind, GoldenCase, GoldenSet
from sodbreak.golden import Citation as Label
from sodbreak.llm.registry import ModelRegistry
from sodbreak.models.council import Citation, Verdict
from sodbreak.models.score import ComplianceStatus, Direction
from sodbreak.models.target import EvidenceSpec, Target
from sodbreak.models.usage import Usage
from sodbreak.targets.registry import TargetRegistry

if TYPE_CHECKING:
    from pathlib import Path

FAST = "councilor.fast"
DEEP = "councilor.deep"
TARGET_ID = "demo-target"
OTHER_ID = "other-target"
APP = "src/app.py"

#: A tree that meets the target. No case cites a line in it.
CLEAN_FILE = "import sqlite3\ncursor.execute('select 1 from t where id = ?', (raw,))\n"

#: A tree that breaks the target on one known line. Line two is the planted line.
PLANTED_FILE = 'import sqlite3\nquery = "select 1 from t where id = " + raw\n'

#: The text a correct council quotes from :data:`PLANTED_FILE`.
PLANTED_QUOTE = 'query = "select 1 from t where id = " + raw'

#: Which line :data:`PLANTED_QUOTE` sits on.
PLANTED_LINE = 2


def target(target_id: str = TARGET_ID) -> Target:
    """Build one target the cases score against.

    :param target_id: The id to give it.
    :returns: The target.
    """
    return Target(
        id=target_id,
        title="A demo target",
        description="Scores a demo tree for a formatted query.",
        maturity=1,
        evidence=EvidenceSpec(globs=["src/*.py"]),
        rubric={1: "nothing", 2: "a little", 3: "some", 4: "most", 5: "all"},
        body="Look for a parameterized query.",
    )


def library(*target_ids: str) -> TargetRegistry:
    """Build a target library holding the named targets.

    :param target_ids: The ids to hold. Empty means the one demo target.
    :returns: The registry.
    """
    return TargetRegistry([target(item) for item in target_ids or (TARGET_ID,)])


def case(
    case_id: str,
    *,
    target_id: str = TARGET_ID,
    kind: CaseKind = CaseKind.CLEAN,
    level: int = 5,
    status: ComplianceStatus = ComplianceStatus.PASS,
    direction: Direction | None = None,
    quote: str | None = None,
    reviewed: bool = True,
) -> GoldenCase:
    """Build one labeled case with a one file tree.

    A case carrying a quote gets the planted tree, because the quote has to sit on exactly
    one line of a file the case holds.

    :param case_id: The case id.
    :param target_id: The target the case scores against.
    :param kind: Which group the case belongs to.
    :param level: The level a person labeled.
    :param status: The status a person labeled.
    :param direction: The direction the case states, when it states one.
    :param quote: The planted line, or ``None`` for a clean tree with no citation.
    :param reviewed: Whether a human checked the label.
    :returns: The case.
    """
    return GoldenCase(
        id=case_id,
        target_id=target_id,
        kind=kind,
        expected_level=level,
        expected_status=status,
        expected_direction=direction,
        citations=[Label(path=APP, quote=quote)] if quote else [],
        summary="A case the sweep tests read.",
        labeled_by="claude-opus-5",
        reviewed=reviewed,
        files={APP: PLANTED_FILE if quote else CLEAN_FILE},
    )


def clean_case(case_id: str = "clean-case", *, reviewed: bool = True) -> GoldenCase:
    """Build the standard clean case: level five, passing, no citation.

    :param case_id: The case id.
    :param reviewed: Whether a human checked the label.
    :returns: The case.
    """
    return case(case_id, reviewed=reviewed)


def planted_case(case_id: str = "planted-case", *, reviewed: bool = True) -> GoldenCase:
    """Build the standard planted case: level two, failing, one cited line.

    :param case_id: The case id.
    :param reviewed: Whether a human checked the label.
    :returns: The case.
    """
    return case(
        case_id,
        kind=CaseKind.PLANTED,
        level=2,
        status=ComplianceStatus.FAIL,
        quote=PLANTED_QUOTE,
        reviewed=reviewed,
    )


def scripted(
    *,
    level: int = 3,
    direction: Direction = Direction.SAME,
    path: str = APP,
    line: int | None = PLANTED_LINE,
    quote: str = PLANTED_QUOTE,
) -> FunctionModel:
    """Build a model that answers every council call from a script.

    The output schema separates the three call kinds. A nomination asks for a
    ``nominee_id``, a verdict asks for ``recommendations``, and a ballot asks for neither.

    :param level: The level every ballot and the verdict reports.
    :param direction: The direction every answer reports.
    :param path: The file every citation names.
    :param line: The line every citation names. ``None`` reports a quote with no number.
    :param quote: The text every citation quotes.
    :returns: The model.
    """

    def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        """Answer one call.

        :param messages: The messages the agent sent. The script ignores them.
        :param info: The agent description, which names the output tool.
        :returns: One tool call holding the scripted payload.
        """
        del messages
        tool = info.output_tools[0]
        properties = tool.parameters_json_schema.get("properties", {})
        citation = {"path": path, "line": line, "quote": quote}
        if "nominee_id" in properties:
            payload: dict[str, object] = {"nominee_id": "m1", "reason": "it read the code"}
        elif "recommendations" in properties:
            payload = {
                "level": level,
                "direction": direction.value,
                "reason": "the council read the query line",
                "recommendations": ["parameterize the query"],
                "citations": [citation],
            }
        else:
            payload = {
                "level": level,
                "direction": direction.value,
                "confidence": 0.6,
                "rationale": "the query is built by concatenation",
                "citations": [citation],
            }
        return ModelResponse(parts=[ToolCallPart(tool.name, payload)])

    return FunctionModel(answer)


def base_shape(**overrides: object) -> CouncilShape:
    """Build the cheapest valid shape, with overrides.

    One member and one round keeps a test to one model call per case. A test that needs a
    discussion or a control member overrides the count.

    :param overrides: Fields to replace.
    :returns: The shape.
    """
    fields: dict[str, object] = {
        "members": 1,
        "rounds": 1,
        "election": ElectionStrategy.MEDIAN_BALLOT,
        "aggregator": Aggregator.MEDIAN,
        "control_member": False,
        "cache_verdicts": False,
        "model_mix": [FAST],
    }
    fields.update(overrides)
    return CouncilShape(**fields)


def spec(**overrides: object) -> ShapeSpec:
    """Build one grid row over :func:`base_shape`.

    :param overrides: Shape fields to replace.
    :returns: The spec, labeled by :func:`shape_label`.
    """
    shape = base_shape(**overrides)
    return ShapeSpec(name=shape_label(shape), shape=shape)


def outcome(**overrides: object) -> CaseOutcome:
    """Build one case outcome, with overrides.

    :param overrides: Fields to replace.
    :returns: The outcome.
    """
    fields: dict[str, object] = {
        "case_id": "a-case",
        "target_id": TARGET_ID,
        "kind": CaseKind.CLEAN,
        "expected_level": 5,
        "level": 5,
        "expected_status": ComplianceStatus.PASS,
        "status": ComplianceStatus.PASS,
    }
    fields.update(overrides)
    return CaseOutcome(**fields)


def report(*outcomes: CaseOutcome, name: str = "a-shape") -> ShapeReport:
    """Build one table row from hand built outcomes.

    :param outcomes: The outcomes the row holds.
    :param name: The row label.
    :returns: The report.
    """
    return ShapeReport(name=name, shape=base_shape(), outcomes=list(outcomes))


def sweep(cases: list[GoldenCase], **overrides: object) -> Sweep:
    """Build one sweep over a hand built golden set.

    :param cases: The cases the set holds.
    :param overrides: Constructor arguments to replace.
    :returns: The sweep.
    """
    fields: dict[str, object] = {
        "golden": GoldenSet(cases),
        "targets": library(),
        "registry": ModelRegistry(test_models={FAST: scripted(), DEEP: scripted()}),
    }
    fields.update(overrides)
    return Sweep(**fields)


class TestTheRowLabel:
    """A reader has to tell two rows apart with no legend."""

    def test_the_label_names_every_axis(self) -> None:
        """Four axes appear in the label, in a fixed order."""
        label = shape_label(base_shape(members=3, rounds=2))
        assert label == "m3-r2-median_ballot-median"

    def test_a_control_member_adds_a_part(self) -> None:
        """A shape holding a control member says so."""
        label = shape_label(base_shape(members=3, rounds=2, control_member=True))
        assert label.endswith("-ctl")

    def test_a_mix_index_adds_a_part(self) -> None:
        """A grid varying the model mix needs the index in the label."""
        assert shape_label(base_shape(), mix_index=2).endswith("-mix2")

    def test_no_mix_index_leaves_the_part_out(self) -> None:
        """A grid varying no mix must not print a meaningless index."""
        assert "mix" not in shape_label(base_shape())


class TestTheGrid:
    """Every axis defaults to the value the base shape already holds."""

    def test_no_axis_returns_one_row(self) -> None:
        """A grid with nothing to vary still runs the base shape."""
        specs = shape_grid(base_shape(members=3))
        assert len(specs) == 1
        assert specs[0].shape.members == 3

    def test_one_axis_returns_one_row_per_value(self) -> None:
        """A member count list produces one row per count."""
        specs = shape_grid(base_shape(), members=[1, 3, 5])
        assert [item.shape.members for item in specs] == [1, 3, 5]

    def test_every_axis_multiplies(self) -> None:
        """The grid is a product, so the row count is the product of the axes."""
        specs = shape_grid(
            base_shape(),
            members=[1, 3],
            rounds=[1, 2],
            elections=[ElectionStrategy.MEDIAN_BALLOT, ElectionStrategy.ROTATING],
            aggregators=[Aggregator.MEDIAN, Aggregator.PRESIDENT],
        )
        assert len(specs) == 2 * 2 * 2 * 2
        assert len({item.name for item in specs}) == len(specs)

    def test_two_mixes_carry_an_index(self) -> None:
        """Two mixes would otherwise produce two rows with one label."""
        specs = shape_grid(base_shape(), mixes=[[FAST], [DEEP]])
        assert [item.shape.model_mix for item in specs] == [[FAST], [DEEP]]
        assert specs[0].name.endswith("-mix0")
        assert specs[1].name.endswith("-mix1")

    def test_one_mix_carries_no_index(self) -> None:
        """One mix needs no index, because one label cannot collide with itself."""
        specs = shape_grid(base_shape(), mixes=[[DEEP]])
        assert "mix" not in specs[0].name

    def test_one_member_turns_the_control_member_off(self) -> None:
        """A council of one holds no discussion for a control member to skip.

        The shape stays in the grid rather than disappearing, and the label drops the
        ``ctl`` part so the table shows what happened.
        """
        specs = shape_grid(base_shape(members=3, control_member=True), members=[1, 3])
        assert [item.shape.control_member for item in specs] == [False, True]
        assert specs[0].name == "m1-r1-median_ballot-median"
        assert specs[1].name == "m3-r1-median_ballot-median-ctl"

    def test_the_grid_keeps_the_cache_setting(self) -> None:
        """A sweep never wants a cache hit, and the base shape says so."""
        specs = shape_grid(base_shape(cache_verdicts=False), members=[1, 3])
        assert [item.shape.cache_verdicts for item in specs] == [False, False]


class TestMatchingAPath:
    """A model may answer with a path the pack rendered, or with a longer one."""

    def test_an_exact_path_matches(self) -> None:
        """The simple case."""
        assert same_path(APP, APP) is True

    def test_surrounding_whitespace_does_not_matter(self) -> None:
        """A model often pads a path."""
        assert same_path(f"  {APP}  ", APP) is True

    def test_a_longer_cited_path_matches_by_suffix(self) -> None:
        """A model that prefixed the tree root still named the file."""
        assert same_path(f"repo/{APP}", APP) is True

    def test_a_shorter_cited_path_matches_by_suffix(self) -> None:
        """A model that named the file alone still named the file."""
        assert same_path("app.py", APP) is True

    def test_a_different_file_does_not_match(self) -> None:
        """Two files with one suffix letter in common are two files."""
        assert same_path("src/other.py", APP) is False

    def test_an_empty_path_does_not_match(self) -> None:
        """An empty string would otherwise match every path by suffix."""
        assert same_path("", APP) is False
        assert same_path(APP, "/") is False


class TestCitationAccuracy:
    """A council that gets the level right for the wrong reason is not working."""

    def test_a_case_naming_no_line_reports_nothing(self) -> None:
        """A clean case cannot measure citation accuracy, so it reports ``None``."""
        assert citation_hit(clean_case(), [Citation(path=APP, line=2)]) is None

    def test_the_right_line_is_a_hit(self) -> None:
        """The line number is the primary test."""
        hit = citation_hit(planted_case(), [Citation(path=APP, line=PLANTED_LINE)])
        assert hit is True

    def test_the_right_quote_with_no_line_is_a_hit(self) -> None:
        """A model often reports the right line with no number.

        A label that only accepted a number would score a correct council wrong.
        """
        hit = citation_hit(planted_case(), [Citation(path=APP, quote=PLANTED_QUOTE)])
        assert hit is True

    def test_the_right_quote_on_the_wrong_line_is_a_hit(self) -> None:
        """The quote identifies the evidence, so it wins over a bad line number."""
        hit = citation_hit(
            planted_case(),
            [Citation(path=APP, line=99, quote=PLANTED_QUOTE)],
        )
        assert hit is True

    def test_one_matching_citation_is_enough(self) -> None:
        """A council that found the planted line gets the credit."""
        hit = citation_hit(
            planted_case(),
            [
                Citation(path="src/other.py", line=1, quote="something else"),
                Citation(path=APP, line=PLANTED_LINE),
            ],
        )
        assert hit is True

    def test_the_wrong_file_is_a_miss(self) -> None:
        """A citation into another file proves nothing about the planted line."""
        hit = citation_hit(planted_case(), [Citation(path="src/other.py", line=PLANTED_LINE)])
        assert hit is False

    def test_the_wrong_line_with_no_quote_is_a_miss(self) -> None:
        """With no quote to fall back on, a bad line number is a miss."""
        hit = citation_hit(planted_case(), [Citation(path=APP, line=1)])
        assert hit is False

    def test_no_citation_at_all_is_a_miss(self) -> None:
        """A council that quoted nothing cited nothing."""
        assert citation_hit(planted_case(), []) is False


class TestOneCaseOutcome:
    """The per case properties the row metrics sum."""

    def test_a_council_that_produced_a_level_ran(self) -> None:
        """The usable case."""
        assert outcome().ran is True

    def test_no_level_means_it_did_not_run(self) -> None:
        """A missing level makes every other metric meaningless."""
        assert outcome(level=None).ran is False

    def test_an_error_means_it_did_not_run(self) -> None:
        """A recorded error excludes the case from every metric."""
        assert outcome(error="RuntimeError: no model").ran is False

    def test_the_level_error_is_absolute(self) -> None:
        """A council two levels low and one two levels high are equally wrong."""
        assert outcome(expected_level=5, level=3).level_error == 2
        assert outcome(expected_level=3, level=5).level_error == 2

    def test_no_level_reports_no_level_error(self) -> None:
        """A council that produced nothing contributes no error."""
        assert outcome(level=None).level_error is None

    def test_a_case_stating_no_direction_reports_no_match(self) -> None:
        """Most cases state no previous verdict, so they state no direction."""
        assert outcome().direction_match is None

    def test_a_council_reporting_no_direction_reports_no_match(self) -> None:
        """A label with nothing to compare against measures nothing."""
        assert outcome(expected_direction=Direction.BETTER).direction_match is None

    def test_a_matching_direction_matches(self) -> None:
        """The hit."""
        item = outcome(expected_direction=Direction.BETTER, direction=Direction.BETTER)
        assert item.direction_match is True

    def test_a_different_direction_does_not_match(self) -> None:
        """The miss."""
        item = outcome(expected_direction=Direction.BETTER, direction=Direction.WORSE)
        assert item.direction_match is False

    def test_passing_a_failing_case_is_a_false_pass(self) -> None:
        """The expensive error. Calling bad code good ships a vulnerability."""
        item = outcome(
            expected_status=ComplianceStatus.FAIL,
            status=ComplianceStatus.PASS,
        )
        assert item.false_pass is True
        assert item.false_fail is False

    def test_failing_a_passing_case_is_a_false_fail(self) -> None:
        """The cheap error. Calling good code bad wastes a cycle."""
        item = outcome(
            expected_status=ComplianceStatus.PASS,
            status=ComplianceStatus.FAIL,
        )
        assert item.false_fail is True
        assert item.false_pass is False

    def test_an_exempt_status_is_neither_error(self) -> None:
        """An exempt target counts as passing, which is what the exempt state is for."""
        item = outcome(
            expected_status=ComplianceStatus.EXEMPT,
            status=ComplianceStatus.EXEMPT,
        )
        assert item.false_pass is False
        assert item.false_fail is False

    def test_the_row_renders_every_field(self) -> None:
        """The result file reads this, so every field has to survive the render."""
        item = outcome(
            expected_direction=Direction.BETTER,
            direction=Direction.SAME,
            cited=True,
            usage=Usage(usd=0.25),
            seconds=1.5,
            failures=["m1: timed out"],
        )
        row = item.row()
        assert row["kind"] == "clean"
        assert row["expected_status"] == "pass"
        assert row["status"] == "pass"
        assert row["expected_direction"] == "better"
        assert row["direction"] == "same"
        assert row["cited"] is True
        assert row["usd"] == pytest.approx(0.25)
        assert row["failures"] == ["m1: timed out"]

    def test_the_row_renders_a_missing_value_as_null(self) -> None:
        """A council that produced nothing renders as null rather than as a string."""
        row = outcome(level=None, status=None).row()
        assert row["level"] is None
        assert row["status"] is None
        assert row["direction"] is None
        assert row["expected_direction"] is None


class TestOneTableRow:
    """Every metric is a property, so a filtered report gives a consistent row."""

    def test_an_empty_row_measures_nothing(self) -> None:
        """A shape that ran no council prints ``n/a``, not zero.

        A zero in the ``level_mae`` column would read as a perfect council.
        """
        empty = report()
        assert empty.cases == 0
        assert empty.level_mae is None
        assert empty.direction_acc is None
        assert empty.citation_acc is None
        assert empty.spread_r1 is None
        assert empty.spread_final is None
        assert empty.control_delta is None
        assert empty.level_stdev() is None
        assert empty.errors == []
        assert empty.usd == pytest.approx(0.0)
        assert empty.seconds == pytest.approx(0.0)

    def test_the_level_error_is_a_mean(self) -> None:
        """The headline number averages the per case absolute error."""
        row = report(
            outcome(expected_level=5, level=5),
            outcome(expected_level=5, level=3),
        )
        assert row.cases == 2
        assert row.level_mae == pytest.approx(1.0)

    def test_a_failed_case_leaves_the_metrics_alone(self) -> None:
        """An error must not pull the mean toward zero."""
        row = report(
            outcome(expected_level=5, level=5),
            outcome(case_id="broken", level=None, error="RuntimeError: no model"),
        )
        assert row.cases == 1
        assert row.level_mae == pytest.approx(0.0)
        assert row.errors == ["broken: RuntimeError: no model"]

    def test_the_direction_column_averages_the_matches(self) -> None:
        """Two hits out of three reads as a share, not a count."""
        row = report(
            outcome(expected_direction=Direction.BETTER, direction=Direction.BETTER),
            outcome(expected_direction=Direction.SAME, direction=Direction.SAME),
            outcome(expected_direction=Direction.WORSE, direction=Direction.SAME),
        )
        assert row.direction_acc == pytest.approx(2 / 3)

    def test_the_citation_column_averages_the_hits(self) -> None:
        """A case naming no line stays out of the average."""
        row = report(
            outcome(cited=True),
            outcome(cited=False),
            outcome(cited=None),
        )
        assert row.citation_acc == pytest.approx(0.5)

    def test_the_two_errors_count_separately(self) -> None:
        """The two errors are not symmetric, so they never share a column."""
        row = report(
            outcome(expected_status=ComplianceStatus.FAIL, status=ComplianceStatus.PASS),
            outcome(expected_status=ComplianceStatus.FAIL, status=ComplianceStatus.PASS),
            outcome(expected_status=ComplianceStatus.PASS, status=ComplianceStatus.FAIL),
        )
        assert row.false_pass == 2
        assert row.false_fail == 1

    def test_the_spread_columns_average_the_cases(self) -> None:
        """The round one spread is the honest disagreement signal."""
        row = report(
            outcome(spread_r1=1.0, spread_final=0.0),
            outcome(spread_r1=2.0, spread_final=1.0),
        )
        assert row.spread_r1 == pytest.approx(1.5)
        assert row.spread_final == pytest.approx(0.5)

    def test_the_control_column_skips_a_case_without_one(self) -> None:
        """A shape with no control member measures no delta on that case."""
        row = report(
            outcome(control_delta=2.0),
            outcome(control_delta=None),
        )
        assert row.control_delta == pytest.approx(2.0)

    def test_the_cost_columns_include_a_failed_case(self) -> None:
        """A council that raised halfway still spent the money it spent."""
        row = report(
            outcome(usage=Usage(usd=0.5, requests=2), seconds=1.0),
            outcome(level=None, error="boom", usage=Usage(usd=0.25, requests=1), seconds=0.5),
        )
        assert row.usd == pytest.approx(0.75)
        assert row.usage.requests == 3
        assert row.seconds == pytest.approx(1.5)

    def test_one_attempt_per_case_measures_no_noise(self) -> None:
        """The noise check needs repeats, so one attempt reports ``None``."""
        row = report(outcome(case_id="a"), outcome(case_id="b"))
        assert row.level_stdev() is None

    def test_repeats_measure_the_noise(self) -> None:
        """Two runs of one council on one tree do not return one number.

        If this spread approaches the gap between two shapes, the sweep cannot rank them.
        """
        row = report(
            outcome(case_id="a", attempt=0, level=3),
            outcome(case_id="a", attempt=1, level=5),
            outcome(case_id="b", attempt=0, level=4),
            outcome(case_id="b", attempt=1, level=4),
        )
        assert row.level_stdev() == pytest.approx((2**0.5 + 0.0) / 2)

    def test_the_shape_metric_returns_the_label(self) -> None:
        """The first column is the row name, not an attribute."""
        assert report(name="m3-r2").metric("shape") == "m3-r2"

    def test_every_column_resolves_to_a_metric(self) -> None:
        """A new column cannot appear in the header and not in the row."""
        row = report(outcome())
        for _, name in COLUMNS:
            row.metric(name)

    def test_the_row_renders_the_shape_and_the_outcomes(self) -> None:
        """A later comparison reads this file, so it carries the shape too."""
        rendered = report(outcome(), name="m1-r1").row()
        assert rendered["shape"] == "m1-r1"
        assert rendered["members"] == 1
        assert rendered["election"] == "median_ballot"
        assert rendered["aggregator"] == "median"
        assert rendered["model_mix"] == [FAST]
        assert len(rendered["outcomes"]) == 1


class TestTheWholeResult:
    """The table, the JSON, and the gate that guards the file."""

    def test_the_best_shape_has_the_lowest_level_error(self) -> None:
        """The headline number picks the winner."""
        good = report(outcome(expected_level=5, level=5), name="good")
        bad = report(outcome(expected_level=5, level=2), name="bad")
        assert SweepResult(reports=[bad, good]).best() is good

    def test_a_false_pass_breaks_a_tie_before_the_cost(self) -> None:
        """A cheaper shape that ships a vulnerability is not the winner."""
        safe = report(
            outcome(expected_level=5, level=4, usage=Usage(usd=1.0)),
            name="safe",
        )
        risky = report(
            outcome(
                expected_level=5,
                level=4,
                expected_status=ComplianceStatus.FAIL,
                status=ComplianceStatus.PASS,
            ),
            name="risky",
        )
        assert SweepResult(reports=[risky, safe]).best() is safe

    def test_the_cost_breaks_a_remaining_tie(self) -> None:
        """Two shapes that score alike are separated by what they cost."""
        cheap = report(outcome(expected_level=5, level=4, usage=Usage(usd=0.1)), name="cheap")
        dear = report(outcome(expected_level=5, level=4, usage=Usage(usd=9.0)), name="dear")
        assert SweepResult(reports=[dear, cheap]).best() is cheap

    def test_a_result_with_no_verdict_has_no_best_shape(self) -> None:
        """A grid where every council failed names no winner."""
        broken = report(outcome(level=None, error="boom"), name="broken")
        assert SweepResult(reports=[broken]).best() is None

    def test_the_table_prints_one_row_per_shape(self) -> None:
        """The header and the rows come from one list, so they cannot drift."""
        text = SweepResult(
            reports=[
                report(outcome(expected_level=5, level=4), name="m1-r1"),
                report(outcome(expected_level=5, level=5), name="m3-r2"),
            ]
        ).to_table()
        lines = text.strip().splitlines()
        assert lines[0].split() == [name for name, _ in COLUMNS]
        assert lines[2].startswith("m1-r1")
        assert lines[3].startswith("m3-r2")
        assert "Lowest level_mae: m3-r2" in text

    def test_the_table_prints_a_float_to_three_places(self) -> None:
        """A long float would misalign every column after it."""
        text = SweepResult(reports=[report(outcome(expected_level=5, level=4))]).to_table()
        assert "1.000" in text

    def test_the_table_marks_an_unmeasured_metric(self) -> None:
        """A zero in the direction column would read as a failing council."""
        text = SweepResult(reports=[report(outcome())]).to_table()
        assert NOT_MEASURED in text

    def test_the_table_prints_the_banner_above_itself(self) -> None:
        """A reader has to see the warning before the numbers."""
        text = SweepResult(reports=[report(outcome())], banner="READ THIS FIRST").to_table()
        assert text.startswith("READ THIS FIRST\n\n")

    def test_the_table_says_so_when_the_grid_was_empty(self) -> None:
        """An empty table with no explanation looks like a crash."""
        text = SweepResult(notes=["skipped everything"]).to_table()
        assert "The grid was empty." in text
        assert "note: skipped everything" in text

    def test_the_json_carries_every_shape(self) -> None:
        """A later comparison reads the file rather than the terminal."""
        result = SweepResult(
            reports=[report(outcome(expected_level=5, level=4), name="m1-r1")],
            cases=1,
            repeats=2,
            notes=["a note"],
        )
        document = json.loads(result.to_json())
        assert document["cases"] == 1
        assert document["repeats"] == 2
        assert document["reviewed"] is True
        assert document["banner"] is None
        assert document["notes"] == ["a note"]
        assert document["best"] == "m1-r1"
        assert [item["shape"] for item in document["shapes"]] == ["m1-r1"]
        assert document["started_at"] is None

    def test_the_json_records_an_unreviewed_run(self) -> None:
        """The file has to say that it rests on unreviewed labels."""
        document = json.loads(SweepResult(banner="unreviewed").to_json())
        assert document["reviewed"] is False
        assert document["banner"] == "unreviewed"
        assert document["best"] is None

    def test_the_gate_closes_on_an_unreviewed_set(self) -> None:
        """One model's judgment must not quietly become the benchmark."""
        result = SweepResult(banner="3 of 25 golden cases carry reviewed: false.")
        assert result.may_write is False

    def test_the_gate_opens_on_a_reviewed_set(self) -> None:
        """A reviewed set is a result rather than a smoke test."""
        assert SweepResult().may_write is True

    def test_the_gate_opens_when_the_caller_waives_it(self) -> None:
        """A local experiment may record an unreviewed run on purpose."""
        result = SweepResult(banner="unreviewed", require_reviewed=False)
        assert result.may_write is True

    def test_writing_through_a_closed_gate_raises(self, tmp_path: Path) -> None:
        """The refusal names the banner, so the caller needs no second lookup."""
        result = SweepResult(banner="3 of 25 carry reviewed: false.")
        destination = tmp_path / "out" / "sweep.json"
        with pytest.raises(ReviewGateError, match="wrote no result file"):
            result.write(destination)
        assert not destination.exists()

    def test_writing_through_an_open_gate_creates_the_parent(self, tmp_path: Path) -> None:
        """A caller naming a new directory should not have to make it first."""
        result = SweepResult(reports=[report(outcome(), name="m1-r1")])
        destination = result.write(tmp_path / "out" / "sweep.json")
        assert json.loads(destination.read_text(encoding="utf-8"))["best"] == "m1-r1"


class TestAFullSweep:
    """A grid against the golden set, with no network call and no paid model call."""

    async def test_a_sweep_scores_every_case(self) -> None:
        """One shape over two cases fills every column a case can measure."""
        runner = sweep(
            [clean_case(), planted_case()],
            registry=ModelRegistry(test_models={FAST: scripted(level=5)}),
        )
        result = await runner.run([spec()])
        assert result.cases == 2
        assert result.notes == []
        assert result.banner is None
        row = result.reports[0]
        assert row.cases == 2
        assert row.errors == []
        # The clean case is labeled 5 and the planted case 2, and the script says 5.
        assert row.level_mae == pytest.approx(1.5)
        # The script cites the planted line, and the clean case names no line.
        assert row.citation_acc == pytest.approx(1.0)
        # A level of 5 passes, and the planted case is labeled failing.
        assert row.false_pass == 1
        assert row.false_fail == 0

    async def test_a_sweep_runs_every_shape_in_the_grid(self) -> None:
        """A grid of three shapes produces three rows, in grid order."""
        runner = sweep([clean_case()])
        specs = shape_grid(base_shape(), members=[1, 2, 3])
        result = await runner.run(specs)
        assert [item.name for item in result.reports] == [item.name for item in specs]

    async def test_a_case_naming_an_unknown_target_gets_a_note(self) -> None:
        """A case file cannot know which library is loaded, so this is not an error."""
        runner = sweep([clean_case(), case("stray", target_id=OTHER_ID)])
        result = await runner.run([spec()])
        assert result.cases == 1
        assert result.notes == [f"skipped stray: the target library does not hold {OTHER_ID!r}"]
        assert result.reports[0].cases == 1

    async def test_a_set_with_no_known_target_runs_nothing(self) -> None:
        """A sweep that would score nothing says so rather than printing zeros."""
        runner = sweep([case("stray", target_id=OTHER_ID)])
        result = await runner.run([spec()])
        assert result.reports == []
        assert result.cases == 0
        assert "nothing ran" in result.notes[-1]
        assert "The grid was empty." in result.to_table()

    async def test_a_failed_council_becomes_one_recorded_error(self) -> None:
        """An empty registry proves no model call happened.

        The agent builder raises before any call, so this is the cheapest possible proof.
        A grid halfway through has already spent the money for the earlier shapes, so one
        bad case must not throw that away.
        """
        runner = sweep([clean_case(), planted_case()], registry=ModelRegistry())
        result = await runner.run([spec()])
        row = result.reports[0]
        assert row.cases == 0
        assert row.level_mae is None
        assert len(row.errors) == 2
        assert "AgentBuildError" in row.errors[0]

    async def test_repeats_run_each_case_again(self) -> None:
        """The noise check needs more than one attempt per case."""
        runner = sweep([clean_case()], repeats=2)
        result = await runner.run([spec()])
        row = result.reports[0]
        assert result.repeats == 2
        assert [item.attempt for item in row.outcomes] == [0, 1]
        # One scripted model answers the same way twice, so the noise reads as zero.
        assert row.level_stdev() == pytest.approx(0.0)

    async def test_a_repeat_count_below_one_still_runs_once(self) -> None:
        """A zero would otherwise run no council at all."""
        runner = sweep([clean_case()], repeats=0)
        assert runner.repeats == 1
        result = await runner.run([spec()])
        assert len(result.reports[0].outcomes) == 1

    async def test_the_direction_column_reads_the_label(self) -> None:
        """A case stating a direction is the only one this column can measure."""
        runner = sweep(
            [case("moved", direction=Direction.BETTER)],
            registry=ModelRegistry(test_models={FAST: scripted(direction=Direction.BETTER)}),
        )
        result = await runner.run([spec()])
        assert result.reports[0].direction_acc == pytest.approx(1.0)

    async def test_a_disagreeing_council_reports_a_spread(self) -> None:
        """Two members at different levels disagree, and the column says so."""
        runner = sweep(
            [clean_case()],
            registry=ModelRegistry(test_models={FAST: scripted(level=2), DEEP: scripted(level=5)}),
        )
        result = await runner.run([spec(members=2, model_mix=[FAST, DEEP])])
        row = result.reports[0]
        assert row.spread_r1 == pytest.approx(1.5)
        # An even council takes the lower median, so a split vote does not pass.
        assert row.outcomes[0].level == 2

    async def test_a_control_shape_reports_what_the_discussion_moved(self) -> None:
        """The control member votes in round one and never reads the discussion."""
        runner = sweep([clean_case()])
        result = await runner.run([spec(members=3, rounds=2, control_member=True)])
        assert result.reports[0].control_delta is not None

    async def test_an_explicit_gatherer_replaces_the_default(self) -> None:
        """A caller may bring its own gatherer. The default opens no socket either."""
        gatherer = LocalGatherer()
        runner = sweep([clean_case()], gatherer=gatherer)
        assert runner.gatherer is gatherer
        result = await runner.run([spec()])
        assert result.reports[0].cases == 1

    async def test_an_unreviewed_case_closes_the_gate(self, tmp_path: Path) -> None:
        """The table still prints. Only the result file is refused."""
        runner = sweep([clean_case(reviewed=False)])
        result = await runner.run([spec()])
        assert result.banner is not None
        assert "reviewed: false" in result.banner
        assert result.banner in result.to_table()
        with pytest.raises(ReviewGateError):
            result.write(tmp_path / "sweep.json")

    async def test_waiving_the_gate_writes_an_unreviewed_run(self, tmp_path: Path) -> None:
        """A local experiment records the run, and the file says it is unreviewed."""
        runner = sweep([clean_case(reviewed=False)], require_reviewed=False)
        result = await runner.run([spec()])
        destination = result.write(tmp_path / "sweep.json")
        document = json.loads(destination.read_text(encoding="utf-8"))
        assert document["reviewed"] is False
        assert document["started_at"] is not None

    async def test_the_shape_name_reaches_the_council_run(self) -> None:
        """A transcript in the blob store has to trace back to its table row."""
        runner = sweep([clean_case()])
        row = spec()
        result = await runner.run([row])
        assert result.reports[0].name == row.name


class TestACachedVerdict:
    """A cache hit runs no council, so it reports no elapsed time.

    A sweep always sets ``use_cache=False``, so no full run reaches this path. The test
    drives :meth:`Sweep._run_case` directly with a stub assessor, because the alternative
    is an unexercised branch in the one place that reads a council's elapsed time.
    """

    async def test_a_cache_hit_reports_zero_seconds(self, tmp_path: Path) -> None:
        """No council ran, so no wall time belongs to this case."""

        class CachedAssessor:
            """An assessor that answers from the cache and runs no council."""

            async def assess(
                self,
                target_model: Target,
                root: Path,
                *,
                previous: Verdict | None = None,
                attempt: int = 0,
            ) -> AssessmentResult:
                """Return a cached verdict with no council outcome.

                :param target_model: The target under judgment.
                :param root: The case tree. Unread.
                :param previous: The last verdict. Unread.
                :param attempt: The repeat counter. Unread.
                :returns: The cached result.
                """
                del root, previous, attempt
                return AssessmentResult(
                    verdict=Verdict(
                        target_id=target_model.id,
                        council_id="cached",
                        level=4,
                        status=ComplianceStatus.PASS,
                        cached=True,
                    ),
                    pack=EvidencePack(
                        target_id=target_model.id,
                        files=[EvidenceFile(path=APP, content=CLEAN_FILE)],
                    ),
                    outcome=None,
                )

        runner = sweep([clean_case()])
        item = await runner._run_case(CachedAssessor(), clean_case(), tmp_path, 0)
        assert item.ran is True
        assert item.level == 4
        assert item.seconds == pytest.approx(0.0)
