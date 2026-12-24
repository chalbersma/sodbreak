"""Run a grid of council shapes against the golden set, and report which one won.

This module answers the question the project exists to ask: how many bots, which models,
how many rounds. It varies the member count, the round count, the election strategy, the
aggregator, and the model mix. It scores each shape against the labeled cases in
:mod:`sodbreak.golden`.

**Why the golden set and not a shape to shape comparison.** Comparing two shapes against
each other measures agreement, cost, and speed. It cannot measure accuracy, because nothing
in the system knows the right answer. Five members agreeing on a wrong level look identical
to five members agreeing on a right one. So every column below scores against a label a
person wrote.

**The columns, and why each one is there.**

``level_mae``
    Mean absolute error against the labeled level. The headline number.
``direction_acc``
    How often the reported direction matched the label. Only a case that states a previous
    verdict carries one, so this column reads ``n/a`` on a set that states none.
``citation_acc``
    On a planted case, how often the council cited the right line. A council that gets the
    level right for the wrong reason is not working, and only this column shows that.
``false_pass``
    Cases the label fails and the council passed. This error gets its own column because
    the two errors are not symmetric. Calling good code bad wastes a cycle. Calling bad code
    good ships a vulnerability.
``spread_r1``
    Round one disagreement, measured before any member read another ballot. Discussion
    manufactures agreement, and agreement is not accuracy, so this is the honest signal.
``spread_final``
    Disagreement after the discussion. A large gap to ``spread_r1`` means the discussion
    moved people a long way.
``control_delta``
    How far the discussion moved people, from the control member that never read it.
``usd`` and ``seconds``
    What the shape cost. A shape that costs three times more and moves ``level_mae`` by two
    points is not worth running, and the table says so in a line you can show someone.

**The review gate.** While any case carries ``reviewed: false`` the sweep prints its table
with a banner and :meth:`SweepResult.write` refuses. One model's judgment must not quietly
become the benchmark.

**The noise check.** Pass ``repeats`` above one to run each case several times under one
shape. Two runs of one council on one unchanged tree do not return one number. If the
variance across repeats approaches the gap between shapes, the sweep cannot rank them and
the rubric needs tightening before any other work proceeds. The plan calls that check a
gate on the whole experiment, so this module supports it directly.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import itertools
import json
import statistics
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic_ai.usage import UsageLimits

from sodbreak.config import Aggregator, CouncilShape, ElectionStrategy
from sodbreak.councils.assessment import Assessor
from sodbreak.councils.evidence import Gatherer, LocalGatherer
from sodbreak.councils.session import DEFAULT_CONCURRENCY
from sodbreak.golden import CaseKind, GoldenCase, GoldenSet
from sodbreak.llm.registry import ModelRegistry
from sodbreak.logging import get_logger
from sodbreak.models.council import Citation
from sodbreak.models.score import ComplianceStatus, Direction
from sodbreak.models.usage import Usage

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.targets.registry import TargetRegistry

__all__ = [
    "COLUMNS",
    "CaseOutcome",
    "ReviewGateError",
    "ShapeReport",
    "ShapeSpec",
    "Sweep",
    "SweepResult",
    "citation_hit",
    "same_path",
    "shape_grid",
    "shape_label",
]

LOGGER = get_logger(__name__)

#: The table columns, in order. The header text and the row order come from one list, so a
#: new metric cannot appear in one and not the other.
COLUMNS: list[tuple[str, str]] = [
    ("shape", "shape"),
    ("cases", "cases"),
    ("level_mae", "level_mae"),
    ("dir_acc", "direction_acc"),
    ("cite_acc", "citation_acc"),
    ("false_pass", "false_pass"),
    ("spread_r1", "spread_r1"),
    ("spread_fin", "spread_final"),
    ("ctl_delta", "control_delta"),
    ("usd", "usd"),
    ("seconds", "seconds"),
]

#: What the table prints for a metric no case could measure.
NOT_MEASURED = "n/a"


class ReviewGateError(RuntimeError):
    """A sweep tried to write a result file while the golden set is unreviewed.

    The message names the banner, so a caller does not have to read the set itself to
    understand the refusal.
    """


def shape_label(shape: CouncilShape, *, mix_index: int | None = None) -> str:
    """Build the row label for one council shape.

    The label names every axis the grid varies, so a reader can tell two rows apart with no
    legend. A one member shape carries no ``ctl`` part, because a council of one has no
    discussion for a control member to skip.

    :param shape: The shape to name.
    :param mix_index: Which model mix this shape uses. ``None`` leaves it out, which is
        right when the grid varies no mix.
    :returns: The label.
    """
    parts = [
        f"m{shape.members}",
        f"r{shape.rounds}",
        str(shape.election),
        str(shape.aggregator),
    ]
    if shape.control_member:
        parts.append("ctl")
    if mix_index is not None:
        parts.append(f"mix{mix_index}")
    return "-".join(parts)


@dataclass(slots=True)
class ShapeSpec:
    """One row of the grid: a shape and the name the table shows for it.

    :ivar name: The row label. It also becomes the ``shape_name`` on every council run, so
        a transcript in the blob store can be traced back to its row.
    :ivar shape: The shape to run.
    """

    name: str
    shape: CouncilShape


def shape_grid(
    base: CouncilShape,
    *,
    members: list[int] | None = None,
    rounds: list[int] | None = None,
    elections: list[ElectionStrategy] | None = None,
    aggregators: list[Aggregator] | None = None,
    mixes: list[list[str]] | None = None,
) -> list[ShapeSpec]:
    """Build the grid of shapes to compare.

    Every axis defaults to the one value ``base`` already carries, so a caller varies one
    axis at a time without restating the rest.

    One member plus a control member is not a valid shape, because a control member exists
    to skip a discussion and a council of one holds none. Rather than dropping a shape the
    caller asked for, this function turns the control member off for that shape alone. The
    label then carries no ``ctl`` part, so the table shows what happened.

    :param base: The shape every axis falls back to.
    :param members: Member counts to try.
    :param rounds: Round counts to try.
    :param elections: Election strategies to try.
    :param aggregators: Aggregators to try.
    :param mixes: Model mixes to try.
    :returns: The grid, in a deterministic order.
    """
    mix_list = mixes if mixes else [list(base.model_mix)]
    axes = itertools.product(
        members or [base.members],
        rounds or [base.rounds],
        elections or [base.election],
        aggregators or [base.aggregator],
        range(len(mix_list)),
    )
    specs: list[ShapeSpec] = []
    for member_count, round_count, election, aggregator, mix_index in axes:
        shape = CouncilShape(
            members=member_count,
            rounds=round_count,
            election=election,
            aggregator=aggregator,
            control_member=base.control_member and member_count > 1,
            cache_verdicts=base.cache_verdicts,
            model_mix=mix_list[mix_index],
        )
        label = shape_label(shape, mix_index=mix_index if len(mix_list) > 1 else None)
        specs.append(ShapeSpec(name=label, shape=shape))
    return specs


def same_path(cited: str, expected: str) -> bool:
    """Report whether a council cited the file the label names.

    A council may answer with the path the evidence pack showed it, which the pack renders
    relative to the tree root. A suffix match covers the case where a model prefixes the
    path with the directory it was given.

    :param cited: The path the council wrote.
    :param expected: The path the case declares.
    :returns: True when the two name one file.
    """
    left = cited.strip().strip("/")
    right = expected.strip().strip("/")
    if not left or not right:
        return False
    return left == right or left.endswith(f"/{right}") or right.endswith(f"/{left}")


def citation_hit(case: GoldenCase, citations: list[Citation]) -> bool | None:
    """Report whether a council cited the line the case planted.

    A hit needs one matching citation rather than all of them. A council that found the
    planted line gets the credit, even when it also quoted something else.

    The line number is the primary test. The quote is the fallback, because a model often
    reports the right line with no number, and a label that only accepted a number would
    score a correct council wrong.

    :param case: The labeled case.
    :param citations: What the council quoted.
    :returns: True on a hit, False on a miss, and ``None`` when the case names no line.
    """
    expected = case.cited_lines()
    if not expected:
        return None
    for path, line, quote in expected:
        wanted = quote.strip()
        for cited in citations:
            if not same_path(cited.path, path):
                continue
            if cited.line == line:
                return True
            if wanted and cited.quote.strip() and wanted in cited.quote:
                return True
    return False


@dataclass(slots=True)
class CaseOutcome:
    """What one shape did on one case, in one attempt.

    :ivar case_id: The labeled case.
    :ivar target_id: The target the case scores against.
    :ivar kind: Which group the case belongs to.
    :ivar attempt: The repeat counter, counting from zero.
    :ivar expected_level: The level a person labeled.
    :ivar level: The level the council reported.
    :ivar expected_status: The status a person labeled.
    :ivar status: The status the council reported.
    :ivar expected_direction: The direction the case states, when it states one.
    :ivar direction: The direction the council reported.
    :ivar cited: Whether the council cited the planted line. ``None`` when the case names
        no line.
    :ivar spread_r1: Round one disagreement.
    :ivar spread_final: Disagreement after the discussion.
    :ivar control_delta: What the discussion moved, from the control member.
    :ivar usage: What this council cost.
    :ivar seconds: How long it took.
    :ivar failures: One line per member that could not produce a ballot.
    :ivar error: Why the council produced nothing. Empty on a council that ran.
    """

    case_id: str
    target_id: str
    kind: CaseKind
    attempt: int = 0
    expected_level: int = 0
    level: int | None = None
    expected_status: ComplianceStatus = ComplianceStatus.FAIL
    status: ComplianceStatus | None = None
    expected_direction: Direction | None = None
    direction: Direction | None = None
    cited: bool | None = None
    spread_r1: float = 0.0
    spread_final: float = 0.0
    control_delta: float | None = None
    usage: Usage = field(default_factory=Usage)
    seconds: float = 0.0
    failures: list[str] = field(default_factory=list)
    error: str = ""

    @property
    def ran(self) -> bool:
        """Report whether a council produced a verdict for this case.

        :returns: True when the metrics below are meaningful.
        """
        return self.level is not None and not self.error

    @property
    def level_error(self) -> int | None:
        """Return how far the council was from the labeled level.

        :returns: The absolute error, or ``None`` when no council ran.
        """
        return None if self.level is None else abs(self.level - self.expected_level)

    @property
    def direction_match(self) -> bool | None:
        """Report whether the direction matched the label.

        :returns: The match, or ``None`` when the case states no direction.
        """
        if self.expected_direction is None or self.direction is None:
            return None
        return self.direction is self.expected_direction

    @property
    def false_pass(self) -> bool:
        """Report whether the council passed a case the label fails.

        The status answers this rather than the level, because the status is what the
        promotion rule reads.

        :returns: True on the expensive error.
        """
        return (
            self.expected_status is ComplianceStatus.FAIL and self.status is ComplianceStatus.PASS
        )

    @property
    def false_fail(self) -> bool:
        """Report whether the council failed a case the label passes.

        :returns: True on the cheap error.
        """
        return (
            self.expected_status is ComplianceStatus.PASS and self.status is ComplianceStatus.FAIL
        )

    def row(self) -> dict[str, object]:
        """Render this outcome for a result file.

        :returns: One JSON ready mapping.
        """
        return {
            "case_id": self.case_id,
            "target_id": self.target_id,
            "kind": str(self.kind),
            "attempt": self.attempt,
            "expected_level": self.expected_level,
            "level": self.level,
            "expected_status": str(self.expected_status),
            "status": None if self.status is None else str(self.status),
            "expected_direction": (
                None if self.expected_direction is None else str(self.expected_direction)
            ),
            "direction": None if self.direction is None else str(self.direction),
            "cited": self.cited,
            "spread_r1": self.spread_r1,
            "spread_final": self.spread_final,
            "control_delta": self.control_delta,
            "usd": self.usage.usd,
            "seconds": self.seconds,
            "failures": list(self.failures),
            "error": self.error,
        }


@dataclass(slots=True)
class ShapeReport:
    """One row of the comparison table.

    Every metric is a property rather than a stored number, so a caller that filters the
    outcomes gets a consistent row rather than a stale one.

    :ivar name: The row label.
    :ivar shape: The shape that produced it.
    :ivar outcomes: One entry per case per attempt.
    """

    name: str
    shape: CouncilShape
    outcomes: list[CaseOutcome] = field(default_factory=list)

    @property
    def ran(self) -> list[CaseOutcome]:
        """Return the outcomes a council actually produced.

        :returns: The usable outcomes.
        """
        return [item for item in self.outcomes if item.ran]

    @property
    def cases(self) -> int:
        """Return how many councils produced a verdict.

        :returns: The count.
        """
        return len(self.ran)

    @property
    def errors(self) -> list[str]:
        """Return one line per case that produced no verdict.

        :returns: The error lines, in case order.
        """
        return [f"{item.case_id}: {item.error}" for item in self.outcomes if item.error]

    @property
    def level_mae(self) -> float | None:
        """Return the mean absolute level error. The headline number.

        :returns: The mean, or ``None`` when no council ran.
        """
        errors = [item.level_error for item in self.ran if item.level_error is not None]
        return statistics.fmean(errors) if errors else None

    @property
    def direction_acc(self) -> float | None:
        """Return how often the direction matched the label.

        :returns: The share from 0 to 1, or ``None`` when no case states a direction.
        """
        matches = [item.direction_match for item in self.ran if item.direction_match is not None]
        return statistics.fmean(float(item) for item in matches) if matches else None

    @property
    def citation_acc(self) -> float | None:
        """Return how often the council cited the planted line.

        :returns: The share from 0 to 1, or ``None`` when no case names a line.
        """
        hits = [item.cited for item in self.ran if item.cited is not None]
        return statistics.fmean(float(item) for item in hits) if hits else None

    @property
    def false_pass(self) -> int:
        """Return how many failing cases the council passed.

        :returns: The count.
        """
        return sum(1 for item in self.ran if item.false_pass)

    @property
    def false_fail(self) -> int:
        """Return how many passing cases the council failed.

        :returns: The count.
        """
        return sum(1 for item in self.ran if item.false_fail)

    @property
    def spread_r1(self) -> float | None:
        """Return the mean round one disagreement.

        :returns: The mean, or ``None`` when no council ran.
        """
        values = [item.spread_r1 for item in self.ran]
        return statistics.fmean(values) if values else None

    @property
    def spread_final(self) -> float | None:
        """Return the mean disagreement after the discussion.

        :returns: The mean, or ``None`` when no council ran.
        """
        values = [item.spread_final for item in self.ran]
        return statistics.fmean(values) if values else None

    @property
    def control_delta(self) -> float | None:
        """Return the mean control member delta.

        :returns: The mean, or ``None`` when the shape ran no control member.
        """
        values = [item.control_delta for item in self.ran if item.control_delta is not None]
        return statistics.fmean(values) if values else None

    @property
    def usage(self) -> Usage:
        """Return what this shape cost across every case.

        :returns: The totals.
        """
        return Usage.total([item.usage for item in self.outcomes])

    @property
    def usd(self) -> float:
        """Return what this shape cost in dollars.

        :returns: The total.
        """
        return self.usage.usd

    @property
    def seconds(self) -> float:
        """Return the wall time every council in this row took.

        :returns: The total seconds.
        """
        return sum(item.seconds for item in self.outcomes)

    def level_stdev(self) -> float | None:
        """Return the spread of the level error across repeats of one case.

        This is the noise check. A shape whose own repeats vary as much as two shapes differ
        cannot be ranked against another shape.

        The grouping reads :attr:`ran`, which already drops an outcome that carries no
        level, so every level below is an integer.

        :returns: The mean per case standard deviation, or ``None`` with one attempt per
            case.
        """
        per_case: dict[str, list[float]] = {}
        for item in self.ran:
            per_case.setdefault(item.case_id, []).append(float(item.level))
        spreads = [statistics.stdev(levels) for levels in per_case.values() if len(levels) > 1]
        return statistics.fmean(spreads) if spreads else None

    def metric(self, name: str) -> object:
        """Return one named metric, for the table and the result file.

        :param name: The attribute name from :data:`COLUMNS`.
        :returns: The value.
        """
        if name == "shape":
            return self.name
        return getattr(self, name)

    def row(self) -> dict[str, object]:
        """Render this report for a result file.

        :returns: One JSON ready mapping.
        """
        return {
            "shape": self.name,
            "members": self.shape.members,
            "rounds": self.shape.rounds,
            "election": str(self.shape.election),
            "aggregator": str(self.shape.aggregator),
            "control_member": self.shape.control_member,
            "model_mix": list(self.shape.model_mix),
            "cases": self.cases,
            "level_mae": self.level_mae,
            "level_stdev": self.level_stdev(),
            "direction_acc": self.direction_acc,
            "citation_acc": self.citation_acc,
            "false_pass": self.false_pass,
            "false_fail": self.false_fail,
            "spread_r1": self.spread_r1,
            "spread_final": self.spread_final,
            "control_delta": self.control_delta,
            "usd": self.usd,
            "seconds": self.seconds,
            "errors": self.errors,
            "outcomes": [item.row() for item in self.outcomes],
        }


@dataclass(slots=True)
class SweepResult:
    """Every row of one sweep, plus the review gate that guards it.

    :ivar reports: One report per shape, in grid order.
    :ivar banner: The unreviewed warning, or ``None`` when the set is reviewed.
    :ivar cases: How many labeled cases the sweep ran.
    :ivar repeats: How many times each case ran under each shape.
    :ivar require_reviewed: Whether the review gate applies.
    :ivar notes: One line per case the sweep skipped before it ran anything.
    :ivar started_at: When the sweep began.
    """

    reports: list[ShapeReport] = field(default_factory=list)
    banner: str | None = None
    cases: int = 0
    repeats: int = 1
    require_reviewed: bool = True
    notes: list[str] = field(default_factory=list)
    started_at: dt.datetime | None = None

    @property
    def may_write(self) -> bool:
        """Report whether the sweep may write a result file.

        :returns: True when the gate is open.
        """
        return not (self.require_reviewed and self.banner)

    def best(self) -> ShapeReport | None:
        """Return the shape with the lowest level error, breaking a tie by cost.

        A false pass breaks a tie before the cost does, because the two errors are not
        symmetric and a cheaper shape that ships a vulnerability is not the winner.

        :returns: The best row, or ``None`` when no shape produced a verdict.
        """
        ranked = [report for report in self.reports if report.level_mae is not None]
        if not ranked:
            return None
        return min(
            ranked,
            key=lambda report: (report.level_mae, report.false_pass, report.usd),
        )

    def to_table(self) -> str:
        """Render the comparison table, with the banner above it.

        :returns: The text a terminal shows.
        """
        header = [name for name, _ in COLUMNS]
        rows = [[_cell(report.metric(name)) for _, name in COLUMNS] for report in self.reports]
        widths = [
            max([len(title), *(len(row[index]) for row in rows)])
            for index, title in enumerate(header)
        ]
        lines: list[str] = []
        if self.banner:
            lines.append(self.banner)
            lines.append("")
        lines.append("  ".join(name.ljust(widths[index]) for index, name in enumerate(header)))
        lines.append("  ".join("-" * widths[index] for index in range(len(header))))
        for row in rows:
            lines.append("  ".join(cell.ljust(widths[index]) for index, cell in enumerate(row)))
        if not rows:
            lines.append("No shape produced a row. The grid was empty.")
        for note in self.notes:
            lines.append(f"note: {note}")
        best = self.best()
        if best is not None:
            lines.append("")
            lines.append(
                f"Lowest level_mae: {best.name} at {_cell(best.level_mae)}, "
                f"{best.false_pass} false pass, {_cell(best.usd)} usd."
            )
        return "\n".join(lines) + "\n"

    def to_json(self) -> str:
        """Render the whole result as JSON.

        :returns: The document a later comparison reads.
        """
        return json.dumps(
            {
                "started_at": None if self.started_at is None else self.started_at.isoformat(),
                "cases": self.cases,
                "repeats": self.repeats,
                "reviewed": self.banner is None,
                "banner": self.banner,
                "notes": list(self.notes),
                "best": None if self.best() is None else self.best().name,
                "shapes": [report.row() for report in self.reports],
            },
            indent=2,
            sort_keys=True,
        )

    def write(self, path: Path) -> Path:
        """Write the result file, unless the review gate stops it.

        :param path: Where to write.
        :raises ReviewGateError: The golden set holds an unreviewed case.
        :returns: The path written.
        """
        if not self.may_write:
            raise ReviewGateError(
                f"the sweep wrote no result file. {self.banner} Pass "
                f"require_reviewed=False to record an unreviewed run anyway."
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.to_json(), encoding="utf-8")
        return path


class Sweep:
    """Run a grid of council shapes against the golden set.

    One sweep is reusable. It holds no per run state, so a caller may run several grids
    against one instance.
    """

    def __init__(
        self,
        *,
        golden: GoldenSet,
        targets: TargetRegistry,
        registry: ModelRegistry,
        gatherer: Gatherer | None = None,
        pass_level: int = 4,
        repeats: int = 1,
        concurrency: int = DEFAULT_CONCURRENCY,
        usage_limits: UsageLimits | None = None,
        require_reviewed: bool = True,
    ) -> None:
        """Set up the sweep.

        :param golden: The labeled cases to score against.
        :param targets: The target library the cases name.
        :param registry: The role to model mapping. Pass a test registry for a smoke run.
        :param gatherer: The evidence gatherer. Defaults to :class:`LocalGatherer`, which
            runs no command and opens no socket.
        :param pass_level: The rubric level that counts as a pass.
        :param repeats: How many times to run each case under each shape. Above one this
            measures the council's own noise.
        :param concurrency: How many cases run at once inside one shape.
        :param usage_limits: The per call limits every member inherits.
        :param require_reviewed: Whether the review gate applies to the result file.
        """
        self.golden = golden
        self.targets = targets
        self.registry = registry
        self.gatherer = gatherer or LocalGatherer()
        self.pass_level = pass_level
        self.repeats = max(1, repeats)
        self.concurrency = concurrency
        self.usage_limits = usage_limits
        self.require_reviewed = require_reviewed

    async def run(self, specs: list[ShapeSpec]) -> SweepResult:
        """Run every shape in the grid and build the comparison table.

        The shapes run one after another rather than at once. A grid of six shapes across
        twenty-five cases is a lot of concurrent model calls, and a provider rate limit
        would turn into a column of errors rather than a result.

        :param specs: The grid to run.
        :returns: The result, with the review gate already evaluated.
        """
        started = dt.datetime.now(tz=dt.UTC)
        runnable, notes = self._runnable()
        result = SweepResult(
            banner=self.golden.review_banner(),
            cases=len(runnable),
            repeats=self.repeats,
            require_reviewed=self.require_reviewed,
            notes=notes,
            started_at=started,
        )
        if not runnable:
            return result
        with tempfile.TemporaryDirectory(prefix="sodbreak-sweep-") as name:
            trees = self._materialize(Path(name), runnable)
            for spec in specs:
                LOGGER.info(
                    "sweeping shape %s over %d cases, %d repeats",
                    spec.name,
                    len(runnable),
                    self.repeats,
                )
                result.reports.append(await self.run_shape(spec, runnable, trees))
        return result

    async def run_shape(
        self,
        spec: ShapeSpec,
        cases: list[GoldenCase],
        trees: dict[str, Path],
    ) -> ShapeReport:
        """Run one shape across every case.

        :param spec: The shape and its label.
        :param cases: The cases to run.
        :param trees: Where each case tree sits on disk, keyed by case id.
        :returns: One table row.
        """
        assessor = Assessor(
            shape=spec.shape,
            registry=self.registry,
            shape_name=spec.name,
            pass_level=self.pass_level,
            use_cache=False,
            usage_limits=self.usage_limits,
        )
        limit = asyncio.Semaphore(self.concurrency)

        async def one(case: GoldenCase, attempt: int) -> CaseOutcome:
            """Run one case once, under the concurrency limit.

            :param case: The labeled case.
            :param attempt: The repeat counter.
            :returns: The outcome.
            """
            async with limit:
                return await self._run_case(assessor, case, trees[case.id], attempt)

        work = [one(case, attempt) for attempt in range(self.repeats) for case in cases]
        outcomes = list(await asyncio.gather(*work))
        return ShapeReport(name=spec.name, shape=spec.shape, outcomes=outcomes)

    async def _run_case(
        self,
        assessor: Assessor,
        case: GoldenCase,
        root: Path,
        attempt: int,
    ) -> CaseOutcome:
        """Score one case once.

        A council that raises becomes a recorded error rather than a lost sweep. A grid
        halfway through has already spent the money for the earlier shapes, so a single bad
        case must not throw that away.

        :param assessor: The assessor holding this shape.
        :param case: The labeled case.
        :param root: The materialized case tree.
        :param attempt: The repeat counter.
        :returns: The outcome.
        """
        outcome = CaseOutcome(
            case_id=case.id,
            target_id=case.target_id,
            kind=case.kind,
            attempt=attempt,
            expected_level=case.expected_level,
            expected_status=case.expected_status,
            expected_direction=case.expected_direction,
        )
        try:
            result = await assessor.assess(
                self.targets.get(case.target_id),
                root,
                previous=None,
                attempt=attempt,
            )
        except Exception as exc:
            LOGGER.warning("case %s produced no verdict: %s", case.id, exc)
            outcome.error = f"{type(exc).__name__}: {exc}"
            return outcome
        verdict = result.verdict
        outcome.level = verdict.level
        outcome.status = verdict.status
        outcome.direction = verdict.direction
        outcome.cited = citation_hit(case, verdict.citations)
        outcome.spread_r1 = verdict.spread_r1
        outcome.spread_final = verdict.spread_final
        outcome.control_delta = verdict.control_delta
        outcome.usage = verdict.usage
        outcome.seconds = result.outcome.run.elapsed_seconds if result.outcome else 0.0
        outcome.failures = result.failures
        return outcome

    def _runnable(self) -> tuple[list[GoldenCase], list[str]]:
        """Split the golden set into the cases this library can score.

        A case naming a target the registry does not hold gets skipped with a note. A case
        file cannot know which library is loaded, and a project may swap the library for its
        own, so this is a note rather than an error.

        :returns: The runnable cases, and one note per skipped case.
        """
        runnable: list[GoldenCase] = []
        notes: list[str] = []
        for case in self.golden:
            if case.target_id in self.targets:
                runnable.append(case)
            else:
                notes.append(
                    f"skipped {case.id}: the target library does not hold {case.target_id!r}"
                )
        if not runnable:
            notes.append("no case named a target the loaded library holds, so nothing ran")
        return runnable, notes

    def _materialize(self, root: Path, cases: list[GoldenCase]) -> dict[str, Path]:
        """Write every case tree under one temporary directory.

        One tree serves every shape in the grid. Writing it per shape would let a disk
        difference, rather than the shape, change a score.

        :param root: The temporary directory to write into.
        :param cases: The cases to materialize.
        :returns: The tree path per case id.
        """
        return {case.id: case.materialize(root / case.id) for case in cases}


def _cell(value: object) -> str:
    """Render one metric for the table.

    :param value: The metric.
    :returns: The cell text. A metric no case could measure reads ``n/a``.
    """
    if value is None:
        return NOT_MEASURED
    if isinstance(value, float):
        return f"{value:.3f}"
    return str(value)
