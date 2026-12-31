"""Cover the cycle state machine.

Five properties carry the design, and each one has a test.

1. **A stage record appends.** :meth:`~sodbreak.loop.budget.CycleBudget.from_cycle` counts
   the Act attempts by counting the Act records. A replaced record would reset that count,
   and a cycle could then retry the Act stage forever.
2. **The engine charges the budget once.** A stage reports its usage and spends nothing, so
   nothing is counted twice.
3. **A blocked cycle resumes.** The Act record stays ``RUNNING``, so
   :meth:`~sodbreak.models.cycle.Cycle.next_stage` returns Act again.
4. **A deciding cycle scores fresh.** A cached verdict rests on no fresh judgment, so the
   engine turns the cache off for the Observe stage of a cycle that could promote.
5. **A promotion needs a person.** ``advance_project`` raises a proposal, and only
   ``apply_proposal`` moves the maturity.

Most tests here replace the stage runners with a script, so the walk is testable on its own.
The last class runs one whole cycle under ``TestModel``, with no git, no forge, and no
executor.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai.models.test import TestModel

from sodbreak.config import Settings, load_settings
from sodbreak.forges.workspace import Workspace
from sodbreak.jira.queue import work_record
from sodbreak.llm.registry import ModelRegistry
from sodbreak.loop.budget import CycleBudget
from sodbreak.loop.engine import (
    CYCLE_PREFIX,
    CycleEngine,
    CycleResult,
    advance_project,
    apply_proposal,
    needs_fresh_scoring,
    new_cycle_id,
)
from sodbreak.loop.stages import CycleState, StageContext, StageOutcome
from sodbreak.models.cycle import (
    CONTINUE_LABEL,
    STAGE_ORDER,
    Cycle,
    CycleStatus,
    Stage,
    StageRecord,
    StageStatus,
)
from sodbreak.models.plan import Plan, PlanStep
from sodbreak.models.score import (
    MAX_MATURITY,
    ComplianceStatus,
    MaturityMove,
    MaturityProposal,
    ProjectState,
    Scorecard,
    TargetScore,
)
from sodbreak.models.usage import Usage
from sodbreak.models.work import WorkItem
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import (
    cycle_key,
    plan_key,
    project_key,
    stage_prefix,
    verdict_key,
    work_key,
)
from sodbreak.storage.memory import MemoryBlobStore, MemoryRecordStore
from sodbreak.targets.registry import TargetRegistry
from test_loop_stages import FAST, PLANNER, SHAPES, make_target, make_verdict


def card_at(*levels: int, cached: bool = False, pass_level: int = 4) -> Scorecard:
    """Build a scorecard holding one score per level given.

    A level at or above ``pass_level`` carries ``PASS``, and every other level carries
    ``FAIL``. A default of ``FAIL`` on a level 5 score would block every promotion, because
    ``promote_blocking_fail`` is zero.

    :param levels: One rubric level per target, in order.
    :param cached: Mark every score as a cache hit.
    :param pass_level: The level that earns a passing status.
    :returns: The scorecard.
    """
    return Scorecard(
        cycle_id="cy-1",
        project_id="sodbreak",
        maturity=1,
        scores=[
            TargetScore(
                target_id=f"t-{number}",
                level=level,
                status=(ComplianceStatus.PASS if level >= pass_level else ComplianceStatus.FAIL),
                cached=cached,
            )
            for number, level in enumerate(levels, start=1)
        ],
    )


@dataclass(slots=True)
class ScriptedRunner:
    """One stage runner that answers from a script.

    :ivar stage: The stage this runner stands in for.
    :ivar script: The script that holds the answers and the record.
    """

    stage: Stage
    script: Script

    async def run(self, ctx: StageContext) -> StageOutcome:
        """Record the call and answer from the script.

        :param ctx: The context the real stage would read.
        :raises Exception: Whatever the script holds for this stage.
        :returns: The scripted outcome.
        """
        self.script.seen.append(self.stage)
        self.script.cache_flags[self.stage] = ctx.use_cache
        self.script.instructions[self.stage] = ctx.instruction
        self.script.turns[self.stage] = ctx.turn
        self.script.budgets[self.stage] = ctx.budget
        if self.stage is Stage.OBSERVE and self.script.observed is not None:
            ctx.state.observed = self.script.observed
        if self.stage is Stage.ACT and self.script.pull_request_url:
            ctx.state.pull_request_url = self.script.pull_request_url
        raising = self.script.raises.get(self.stage)
        if raising is not None:
            raise raising
        return self.script.outcomes.get(self.stage, StageOutcome(status=StageStatus.DONE))


@dataclass(slots=True)
class Script:
    """Replaces the four stage runners, so the walk is testable on its own.

    :ivar outcomes: What one stage returns. A missing stage returns a plain DONE.
    :ivar raises: What one stage raises instead of answering.
    :ivar observed: The scorecard the Observe stage writes into the state.
    :ivar pull_request_url: The url the Act stage writes into the state.
    :ivar seen: Every stage that ran, in run order.
    :ivar cache_flags: The cache flag each stage read.
    :ivar instructions: What a person told each stage to do.
    :ivar turns: Which conversational turn each stage read.
    :ivar budgets: The budget each stage ran under. A turn gets a different one.
    """

    outcomes: dict[Stage, StageOutcome] = field(default_factory=dict)
    raises: dict[Stage, Exception] = field(default_factory=dict)
    observed: Scorecard | None = None
    pull_request_url: str = ""
    seen: list[Stage] = field(default_factory=list)
    cache_flags: dict[Stage, bool] = field(default_factory=dict)
    instructions: dict[Stage, str] = field(default_factory=dict)
    turns: dict[Stage, int] = field(default_factory=dict)
    budgets: dict[Stage, CycleBudget] = field(default_factory=dict)

    def __call__(self, stage: Stage) -> ScriptedRunner:
        """Build the runner for one stage.

        :param stage: The stage the engine asked for.
        :returns: The scripted runner.
        """
        return ScriptedRunner(stage=stage, script=self)


class FakeGit:
    """Stand in for the workspace manager. No git process runs."""

    def __init__(self, root: Path) -> None:
        """Hold the tree the fake workspaces point at.

        :param root: The directory every workspace reports.
        """
        self.root = root
        self.added: list[tuple[str, str]] = []
        self.removed: list[Workspace] = []
        self.refreshed: list[Workspace] = []
        self.discarded: list[Workspace] = []

    def add(self, name: str, branch: str) -> Workspace:
        """Record the call and return a workspace.

        :param name: The worktree name.
        :param branch: The work branch.
        :returns: The workspace.
        """
        self.added.append((name, branch))
        return Workspace(path=self.root, branch=branch, name=name)

    def refresh_branch(self, workspace: Workspace) -> str | None:
        """Record the refresh and report a new commit.

        :param workspace: The workspace to refresh.
        :returns: A short sha, because the fake always finds the branch on origin.
        """
        self.refreshed.append(workspace)
        return "abc1234"

    def discard_branch(self, workspace: Workspace) -> str:
        """Record the discard and report the default branch tip.

        :param workspace: The workspace to reset.
        :returns: A short sha.
        """
        self.discarded.append(workspace)
        return "def5678"

    def remove(self, workspace: Workspace) -> None:
        """Record the removal.

        :param workspace: The workspace to remove.
        """
        self.removed.append(workspace)


@pytest.fixture
def settings(no_config_file: Path) -> Settings:
    """Load the defaults, with the two small council shapes.

    :param no_config_file: The temporary working directory, holding no configuration.
    :returns: The resolved settings.
    """
    return load_settings(None, council=SHAPES)


@pytest.fixture
def registry() -> ModelRegistry:
    """Build a registry that answers every role this module names.

    :returns: The registry. No key and no network are needed.
    """
    return ModelRegistry(test_models={FAST: TestModel(), PLANNER: TestModel()})


@pytest.fixture
def targets() -> TargetRegistry:
    """Build a one target library, active at maturity 1.

    :returns: The registry.
    """
    return TargetRegistry([make_target("demo-one")])


@pytest.fixture
def tree(no_config_file: Path) -> Path:
    """Build a small tree for the evidence gatherer to read.

    :param no_config_file: The temporary working directory.
    :returns: The tree root.
    """
    (no_config_file / "src").mkdir(exist_ok=True)
    (no_config_file / "src" / "app.py").write_text(
        "import logging\nlogger = logging.getLogger()\n", encoding="utf-8"
    )
    return no_config_file


def make_engine(
    settings: Settings,
    registry: ModelRegistry,
    targets: TargetRegistry,
    root: Path,
    **overrides: Any,
) -> CycleEngine:
    """Build an engine with every optional collaborator absent unless a test adds it.

    :param settings: The resolved settings.
    :param registry: The role to model mapping.
    :param targets: The target library.
    :param root: The tree the stages read.
    :param overrides: Anything a test replaces.
    :returns: The engine.
    """
    options: dict[str, Any] = {
        "settings": settings,
        "registry": registry,
        "targets": targets,
        "root": root,
        "test_models": True,
    }
    options.update(overrides)
    return CycleEngine(**options)


class TestTheCycleId:
    """A key listing reads in time order, because the timestamp comes first."""

    def test_the_id_starts_with_the_prefix(self) -> None:
        assert new_cycle_id().startswith(CYCLE_PREFIX)

    def test_the_timestamp_comes_before_the_tail(self) -> None:
        moment = dt.datetime(2026, 12, 8, 14, 30, 5, tzinfo=dt.UTC)
        assert new_cycle_id(moment, "abc123") == "cy-20261208T143005-abc123"

    def test_two_ids_from_one_second_differ(self) -> None:
        """A worker may start two cycles inside one second, and both need their own key."""
        moment = dt.datetime(2026, 12, 8, 14, 30, 5, tzinfo=dt.UTC)
        assert new_cycle_id(moment) != new_cycle_id(moment)


class TestWhenScoringHasToBeFresh:
    """A promotion rests on fresh judgment, so the deciding cycle drops the cache."""

    def test_the_cycle_that_completes_the_streak_scores_fresh(self, settings: Settings) -> None:
        state = ProjectState(project_id="sodbreak", maturity=3, passing_streak=1)
        assert needs_fresh_scoring(state, settings.project) is True

    def test_an_earlier_cycle_keeps_the_cache(self, settings: Settings) -> None:
        """Keeping the cache here is what holds the cost of a long run down."""
        state = ProjectState(project_id="sodbreak", maturity=3, passing_streak=0)
        assert needs_fresh_scoring(state, settings.project) is False

    def test_the_top_band_never_needs_it(self, settings: Settings) -> None:
        """No promotion is possible, so a full rescore would buy nothing."""
        state = ProjectState(project_id="sodbreak", maturity=MAX_MATURITY, passing_streak=5)
        assert needs_fresh_scoring(state, settings.project) is False

    def test_a_one_cycle_rule_turns_the_cache_off_for_observe(self, no_config_file: Path) -> None:
        """That is the rule saying what it says, rather than a bug."""
        eager = load_settings(None, project={"promote_cycles": 1})
        state = ProjectState(project_id="sodbreak", maturity=1)
        assert needs_fresh_scoring(state, eager.project) is True


class TestTheStreaks:
    """One cycle moves the streaks by one, and nothing else moves them."""

    def test_a_fresh_passing_cycle_extends_the_promotion_streak(self, settings: Settings) -> None:
        state = ProjectState(project_id="sodbreak", maturity=3, failing_streak=2)
        moved = advance_project(state, card_at(4, 5), settings.project, cycle_id="cy-9")
        assert moved.passing_streak == 1
        assert moved.failing_streak == 0

    def test_a_cached_passing_cycle_holds_the_streak(self, settings: Settings) -> None:
        """A cache hit rests on no fresh judgment, so it cannot carry a promotion."""
        state = ProjectState(project_id="sodbreak", maturity=3, passing_streak=1)
        moved = advance_project(
            state, card_at(4, 5, cached=True), settings.project, cycle_id="cy-9"
        )
        assert moved.passing_streak == 1
        assert moved.failing_streak == 0

    def test_a_missed_quorum_clears_the_promotion_streak(self, settings: Settings) -> None:
        state = ProjectState(project_id="sodbreak", maturity=3, passing_streak=1)
        moved = advance_project(state, card_at(4, 2), settings.project, cycle_id="cy-9")
        assert moved.passing_streak == 0
        assert moved.failing_streak == 1

    def test_a_blocking_failure_cancels_the_quorum(self, no_config_file: Path) -> None:
        """A quorum must not hide a target in outright failure."""
        lenient = load_settings(None, project={"promote_quorum": 0.5})
        card = Scorecard(
            cycle_id="cy-1",
            project_id="sodbreak",
            maturity=1,
            scores=[
                TargetScore(target_id="t-1", level=5),
                TargetScore(target_id="t-2", level=1, status=ComplianceStatus.FAIL),
            ],
        )
        state = ProjectState(project_id="sodbreak", maturity=3)
        moved = advance_project(state, card, lenient.project, cycle_id="cy-9")
        assert moved.passing_streak == 0

    def test_the_cycle_and_the_quorum_land_on_the_record(self, settings: Settings) -> None:
        state = ProjectState(project_id="sodbreak", maturity=3)
        moved = advance_project(state, card_at(4, 2), settings.project, cycle_id="cy-9")
        assert moved.last_cycle_id == "cy-9"
        assert moved.last_quorum == pytest.approx(0.5)

    def test_the_argument_comes_back_unchanged(self, settings: Settings) -> None:
        """The caller decides whether to store the move, so nothing changes in place."""
        state = ProjectState(project_id="sodbreak", maturity=3)
        advance_project(state, card_at(4, 5), settings.project, cycle_id="cy-9")
        assert state.passing_streak == 0
        assert state.last_cycle_id is None


class TestTheMaturityProposal:
    """A maturity change is a proposal, because it is the decision with no undo."""

    def test_the_streak_raises_a_promotion(self, settings: Settings) -> None:
        state = ProjectState(project_id="sodbreak", maturity=3, passing_streak=1)
        moved = advance_project(state, card_at(4, 5), settings.project, cycle_id="cy-9")
        assert moved.proposal is not None
        assert moved.proposal.move is MaturityMove.PROMOTE
        assert moved.proposal.from_maturity == 3
        assert moved.proposal.to_maturity == 4
        assert moved.proposal.applied is False

    def test_the_maturity_holds_until_a_person_confirms(self, settings: Settings) -> None:
        state = ProjectState(project_id="sodbreak", maturity=3, passing_streak=1)
        moved = advance_project(state, card_at(4, 5), settings.project, cycle_id="cy-9")
        assert moved.maturity == 3

    def test_the_reason_names_the_streak_and_the_quorum(self, settings: Settings) -> None:
        """A person reads this line before confirming, so it has to carry the numbers."""
        state = ProjectState(project_id="sodbreak", maturity=3, passing_streak=1)
        moved = advance_project(state, card_at(4, 5), settings.project, cycle_id="cy-9")
        assert moved.proposal is not None
        assert "2 consecutive cycles" in moved.proposal.reason
        assert "1.00 against 0.9" in moved.proposal.reason

    def test_the_top_band_raises_nothing(self, settings: Settings) -> None:
        state = ProjectState(project_id="sodbreak", maturity=MAX_MATURITY, passing_streak=5)
        moved = advance_project(state, card_at(5), settings.project, cycle_id="cy-9")
        assert moved.proposal is None

    def test_the_failing_streak_raises_a_demotion(self, settings: Settings) -> None:
        state = ProjectState(project_id="sodbreak", maturity=3, failing_streak=2)
        moved = advance_project(state, card_at(1, 1), settings.project, cycle_id="cy-9")
        assert moved.proposal is not None
        assert moved.proposal.move is MaturityMove.DEMOTE
        assert moved.proposal.to_maturity == 2

    def test_the_bottom_band_raises_no_demotion(self, settings: Settings) -> None:
        state = ProjectState(project_id="sodbreak", maturity=1, failing_streak=5)
        moved = advance_project(state, card_at(1), settings.project, cycle_id="cy-9")
        assert moved.proposal is None

    def test_a_demotion_always_waits_for_a_person(self, no_config_file: Path) -> None:
        """A project that quietly drops a band hides the regression that caused it."""
        auto = load_settings(None, project={"promote_confirm": False})
        state = ProjectState(project_id="sodbreak", maturity=3, failing_streak=2)
        moved = advance_project(state, card_at(1, 1), auto.project, cycle_id="cy-9")
        assert moved.maturity == 3
        assert moved.proposal is not None
        assert moved.proposal.applied is False

    def test_a_promotion_applies_itself_when_confirmation_is_off(
        self, no_config_file: Path
    ) -> None:
        auto = load_settings(None, project={"promote_confirm": False})
        state = ProjectState(project_id="sodbreak", maturity=3, passing_streak=1)
        moved = advance_project(state, card_at(4, 5), auto.project, cycle_id="cy-9")
        assert moved.maturity == 4
        assert moved.proposal is not None
        assert moved.proposal.applied is True

    def test_a_quiet_cycle_raises_nothing(self, settings: Settings) -> None:
        state = ProjectState(project_id="sodbreak", maturity=3)
        moved = advance_project(state, card_at(4, 2), settings.project, cycle_id="cy-9")
        assert moved.proposal is None


class TestApplyingTheProposal:
    """The web UI calls this when a person confirms."""

    def proposal(self, **overrides: Any) -> MaturityProposal:
        """Build an open promotion proposal.

        :param overrides: Anything a test replaces.
        :returns: The proposal.
        """
        options: dict[str, Any] = {
            "project_id": "sodbreak",
            "cycle_id": "cy-9",
            "move": MaturityMove.PROMOTE,
            "from_maturity": 3,
            "to_maturity": 4,
        }
        options.update(overrides)
        return MaturityProposal(**options)

    def test_the_maturity_moves_and_both_streaks_reset(self) -> None:
        """The new band starts low by definition, so the old streaks say nothing."""
        state = ProjectState(
            project_id="sodbreak",
            maturity=3,
            passing_streak=2,
            failing_streak=1,
            proposal=self.proposal(),
        )
        moved = apply_proposal(state)
        assert moved.maturity == 4
        assert moved.passing_streak == 0
        assert moved.failing_streak == 0

    def test_the_proposal_is_marked_applied(self) -> None:
        """A second confirm must not move the maturity twice."""
        state = ProjectState(project_id="sodbreak", maturity=3, proposal=self.proposal())
        once = apply_proposal(state)
        assert once.proposal is not None
        assert once.proposal.applied is True
        assert apply_proposal(once).maturity == 4

    def test_a_demotion_applies_too(self) -> None:
        state = ProjectState(
            project_id="sodbreak",
            maturity=3,
            proposal=self.proposal(move=MaturityMove.DEMOTE, to_maturity=2),
        )
        assert apply_proposal(state).maturity == 2

    def test_no_proposal_comes_back_unchanged(self) -> None:
        state = ProjectState(project_id="sodbreak", maturity=3)
        assert apply_proposal(state).maturity == 3

    def test_a_hold_proposal_moves_nothing(self) -> None:
        state = ProjectState(
            project_id="sodbreak",
            maturity=3,
            proposal=self.proposal(move=MaturityMove.HOLD, to_maturity=3),
        )
        moved = apply_proposal(state)
        assert moved.proposal is not None
        assert moved.proposal.applied is False


class TestTheProjectRecord:
    """The record is the truth about maturity, and the configuration file is a default."""

    def test_no_store_reads_the_configured_maturity(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        engine = make_engine(settings, registry, targets, tmp_path)
        assert engine.project_state().maturity == settings.project.maturity

    def test_a_missing_record_reads_the_configured_maturity(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        engine = make_engine(settings, registry, targets, tmp_path, records=MemoryRecordStore())
        assert engine.project_state().maturity == settings.project.maturity

    def test_the_record_wins_over_the_configuration_file(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A confirmed promotion must survive a file that still says 1."""
        records = MemoryRecordStore()
        engine = make_engine(settings, registry, targets, tmp_path, records=records)
        engine.save_project(ProjectState(project_id="sodbreak", maturity=6))
        assert engine.project_state().maturity == 6

    def test_the_status_index_carries_the_maturity(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The dashboard groups the projects by band, so the band is the index value."""
        records = MemoryRecordStore()
        engine = make_engine(settings, registry, targets, tmp_path, records=records)
        engine.save_project(ProjectState(project_id="sodbreak", maturity=6))
        found = records.get(*project_key("sodbreak"))
        assert found is not None
        assert found.status == "6"

    def test_a_save_with_no_store_does_nothing(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        engine = make_engine(settings, registry, targets, tmp_path)
        engine.save_project(ProjectState(project_id="sodbreak", maturity=6))
        assert engine.project_state().maturity == settings.project.maturity


class TestANewCycle:
    """The cycle record carries the branch, so the Act stage needs no second decision."""

    def test_the_cycle_reads_the_project_maturity(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        records = MemoryRecordStore()
        engine = make_engine(settings, registry, targets, tmp_path, records=records)
        engine.save_project(ProjectState(project_id="sodbreak", maturity=5))
        assert engine.new_cycle().maturity == 5

    def test_an_explicit_maturity_wins(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A sweep scores one band at a time, so it names the band it wants."""
        engine = make_engine(settings, registry, targets, tmp_path)
        assert engine.new_cycle(maturity=7).maturity == 7

    def test_a_cycle_with_no_issue_branches_off_its_own_id(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        engine = make_engine(settings, registry, targets, tmp_path)
        cycle = engine.new_cycle(cycle_id="cy-1")
        assert cycle.branch == f"{settings.forge.branch_prefix}cy-1"

    def test_the_issue_branch_wins(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A resumed issue keeps its branch, so the earlier commits stay reachable."""
        engine = make_engine(settings, registry, targets, tmp_path)
        item = WorkItem(key="SOD-412", summary="Add the sink", branch="sodbreak/sod-412-sink")
        cycle = engine.new_cycle(work_item=item)
        assert cycle.branch == "sodbreak/sod-412-sink"
        assert cycle.work_item_key == "SOD-412"

    def test_an_issue_with_no_branch_gets_a_generated_one(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        engine = make_engine(settings, registry, targets, tmp_path)
        item = WorkItem(key="SOD-412", summary="Add the central log sink")
        assert engine.new_cycle(work_item=item).branch.startswith(
            f"{settings.forge.branch_prefix}sod-412"
        )

    def test_a_new_cycle_starts_pending_with_no_stage(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        cycle = make_engine(settings, registry, targets, tmp_path).new_cycle(dry_run=True)
        assert cycle.status is CycleStatus.PENDING
        assert cycle.stages == []
        assert cycle.dry_run is True
        assert cycle.next_stage() is Stage.IMPROVE


class TestLoadingACycleBack:
    """The stage records are the queryable copy, so the cycle record holds no stage list."""

    async def test_no_store_loads_nothing(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        engine = make_engine(settings, registry, targets, tmp_path)
        assert engine.load_cycle("cy-1") is None

    async def test_a_missing_cycle_loads_nothing(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        engine = make_engine(settings, registry, targets, tmp_path, records=MemoryRecordStore())
        assert engine.load_cycle("cy-1") is None

    async def test_every_stage_comes_back_in_run_order(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The stage key carries its index first, so a prefix query reads in order."""
        records = MemoryRecordStore()
        engine = make_engine(
            settings, registry, targets, tmp_path, records=records, runner=Script()
        )
        result = await engine.run()
        found = engine.load_cycle(result.cycle.id)
        assert found is not None
        assert [record.stage for record in found.stages] == list(STAGE_ORDER)

    async def test_the_cycle_record_stores_no_stage_list(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """Storing them twice would only grow the item toward the DynamoDB size limit."""
        records = MemoryRecordStore()
        engine = make_engine(
            settings, registry, targets, tmp_path, records=records, runner=Script()
        )
        result = await engine.run()
        stored = records.get(*cycle_key(result.cycle.id))
        assert stored is not None
        assert "stages" not in stored.data


class TestRehydrating:
    """A resumed cycle reads back what the earlier stages left in the records."""

    def context(self, engine: CycleEngine, cycle: Cycle) -> StageContext:
        """Build the context the engine would hand a resumed stage.

        :param engine: The engine under test.
        :param cycle: The cycle being resumed.
        :returns: The context.
        """
        return engine.context(cycle, CycleBudget(settings=engine.settings.budget))

    def resumed(self) -> Cycle:
        """Build a cycle that already finished its Improve stage.

        :returns: The cycle, with one stage record.
        """
        cycle = Cycle(id="cy-1", project_id="sodbreak", maturity=1)
        cycle.stages.append(
            StageRecord(
                cycle_id="cy-1",
                index=0,
                stage=Stage.IMPROVE,
                status=StageStatus.DONE,
                usage=Usage(requests=2, input_tokens=100, output_tokens=20, usd=0.5),
            )
        )
        return cycle

    def test_no_store_fills_nothing(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        engine = make_engine(settings, registry, targets, tmp_path)
        ctx = self.context(engine, self.resumed())
        engine.rehydrate(ctx)
        assert ctx.state.verdicts == []

    def test_a_cycle_with_no_stage_record_fills_nothing(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A fresh cycle has nothing to read back, so the query never runs."""
        records = MemoryRecordStore()
        engine = make_engine(settings, registry, targets, tmp_path, records=records)
        records.put(
            Record(
                pk=verdict_key("cy-1", "demo-one")[0],
                sk=verdict_key("cy-1", "demo-one")[1],
                kind=RecordKind.VERDICT,
                data=make_verdict("demo-one").model_dump(mode="json"),
            )
        )
        ctx = self.context(engine, Cycle(id="cy-1", project_id="sodbreak", maturity=1))
        engine.rehydrate(ctx)
        assert ctx.state.verdicts == []

    def test_the_verdicts_and_the_scorecard_come_back(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The Plan stage needs the Improve verdicts, and nothing else holds them."""
        records = MemoryRecordStore()
        pk, sk = verdict_key("cy-1", "demo-one")
        records.put(
            Record(
                pk=pk,
                sk=sk,
                kind=RecordKind.VERDICT,
                data=make_verdict("demo-one", level=2).model_dump(mode="json"),
            )
        )
        engine = make_engine(settings, registry, targets, tmp_path, records=records)
        ctx = self.context(engine, self.resumed())
        engine.rehydrate(ctx)
        assert [verdict.target_id for verdict in ctx.state.verdicts] == ["demo-one"]
        assert ctx.state.scorecard is not None
        assert ctx.state.scorecard.scores[0].level == 2

    def test_the_plan_comes_back(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A cycle blocked in Act resumes in Act, and the plan is what it carries out."""
        records = MemoryRecordStore()
        plan = Plan(cycle_id="cy-1", steps=[PlanStep(id="step-1", intent="Add the sink")])
        pk, sk = plan_key("cy-1")
        records.put(Record(pk=pk, sk=sk, kind=RecordKind.PLAN, data=plan.model_dump(mode="json")))
        engine = make_engine(settings, registry, targets, tmp_path, records=records)
        ctx = self.context(engine, self.resumed())
        engine.rehydrate(ctx)
        assert ctx.state.plan is not None
        assert ctx.state.plan.steps[0].id == "step-1"

    def test_a_state_that_already_holds_a_plan_keeps_it(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        records = MemoryRecordStore()
        stored = Plan(cycle_id="cy-1", steps=[PlanStep(id="stored", intent="From the store")])
        pk, sk = plan_key("cy-1")
        records.put(Record(pk=pk, sk=sk, kind=RecordKind.PLAN, data=stored.model_dump(mode="json")))
        engine = make_engine(settings, registry, targets, tmp_path, records=records)
        memory = Plan(cycle_id="cy-1", steps=[PlanStep(id="memory", intent="In memory")])
        ctx = engine.context(
            self.resumed(),
            CycleBudget(settings=settings.budget),
            state=CycleState(plan=memory),
        )
        engine.rehydrate(ctx)
        assert ctx.state.plan is not None
        assert ctx.state.plan.steps[0].id == "memory"


class TestTheStageWalk:
    """Four stages, in order, each with its own record."""

    async def test_every_stage_runs_in_order(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        script = Script()
        engine = make_engine(settings, registry, targets, tmp_path, runner=script)
        result = await engine.run()
        assert script.seen == list(STAGE_ORDER)
        assert result.cycle.status is CycleStatus.DONE

    async def test_one_record_lands_per_stage(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        engine = make_engine(settings, registry, targets, tmp_path, runner=Script())
        result = await engine.run()
        assert [record.index for record in result.cycle.stages] == [0, 1, 2, 3]
        assert all(record.status is StageStatus.DONE for record in result.cycle.stages)

    async def test_the_record_carries_the_summary_and_the_blob_keys(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The dashboard reads the stage record, so the record carries what it shows."""
        script = Script(
            outcomes={
                Stage.IMPROVE: StageOutcome(
                    status=StageStatus.DONE,
                    summary="1/1 targets pass",
                    blob_keys={"scorecard": "scorecards/cy-1/improve.json"},
                )
            }
        )
        engine = make_engine(settings, registry, targets, tmp_path, runner=script)
        result = await engine.run()
        record = result.cycle.stage_record(Stage.IMPROVE)
        assert record is not None
        assert record.summary == "1/1 targets pass"
        assert record.blob_keys == {"scorecard": "scorecards/cy-1/improve.json"}

    async def test_the_record_timestamps_bracket_the_stage(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        engine = make_engine(settings, registry, targets, tmp_path, runner=Script())
        result = await engine.run()
        record = result.cycle.stages[0]
        assert record.started_at is not None
        assert record.finished_at is not None
        assert record.elapsed_seconds() is not None

    async def test_the_engine_charges_the_budget_once(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """One place charges, so a cycle is never counted twice."""
        spend = Usage(requests=1, input_tokens=10, output_tokens=5, usd=0.25)
        script = Script(
            outcomes={
                stage: StageOutcome(status=StageStatus.DONE, usage=spend) for stage in STAGE_ORDER
            }
        )
        engine = make_engine(settings, registry, targets, tmp_path, runner=script)
        result = await engine.run()
        assert result.cycle.usage().usd == pytest.approx(1.0)

    async def test_a_skipped_stage_does_not_block_the_walk(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A scoring only cycle skips Plan and Act, and it still finishes."""
        script = Script(
            outcomes={
                Stage.PLAN: StageOutcome.skipped("nothing to plan"),
                Stage.ACT: StageOutcome.skipped("no executor"),
            }
        )
        engine = make_engine(settings, registry, targets, tmp_path, runner=script)
        result = await engine.run()
        assert result.cycle.status is CycleStatus.DONE
        assert script.seen == list(STAGE_ORDER)

    async def test_the_pull_request_url_reaches_the_cycle_record(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        script = Script(pull_request_url="https://forge.invalid/pull/7")
        engine = make_engine(settings, registry, targets, tmp_path, runner=script)
        result = await engine.run()
        assert result.cycle.pull_request_url == "https://forge.invalid/pull/7"

    async def test_the_cycle_record_is_written_before_and_after(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A worker that dies mid cycle must leave a RUNNING record, not nothing."""
        records = MemoryRecordStore()
        script = Script(raises={Stage.IMPROVE: RuntimeError("the council raised")})
        engine = make_engine(settings, registry, targets, tmp_path, records=records, runner=script)
        result = await engine.run()
        stored = records.get(*cycle_key(result.cycle.id))
        assert stored is not None
        assert stored.status == CycleStatus.FAILED.value


class TestTheConversationalTurn:
    """A person re-opens a finished Act run and tells it what to fix.

    Four properties make a turn different from a retry, and each one has a test. It runs Act
    alone. It does not spend one of ``max_act_runs``. It writes its own record. It leaves the
    worktree where a further turn can still read it.
    """

    async def finished(
        self,
        settings: Settings,
        registry: ModelRegistry,
        targets: TargetRegistry,
        root: Path,
        **overrides: Any,
    ) -> tuple[CycleEngine, Cycle, Script]:
        """Run one whole cycle, so there is something to continue.

        :param settings: The resolved settings.
        :param registry: The role to model mapping.
        :param targets: The target library.
        :param root: The tree the stages read.
        :param overrides: Anything a test replaces on the engine.
        :returns: The engine, the finished cycle, and the script the next turn reads.
        """
        script = Script()
        engine = make_engine(settings, registry, targets, root, runner=script, **overrides)
        cycle = (await engine.run()).cycle
        script.seen.clear()
        return engine, cycle, script

    async def test_the_turn_runs_act_alone(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """Scoring and planning again would spend a council on a question nobody asked."""
        engine, cycle, script = await self.finished(settings, registry, targets, tmp_path)
        await engine.continue_act(cycle, instruction="fix the lint error")
        assert script.seen == [Stage.ACT]

    async def test_the_instruction_reaches_the_stage(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        engine, cycle, script = await self.finished(settings, registry, targets, tmp_path)
        await engine.continue_act(cycle, instruction="fix the lint error")
        assert script.instructions[Stage.ACT] == "fix the lint error"

    async def test_the_first_turn_is_turn_one(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        engine, cycle, script = await self.finished(settings, registry, targets, tmp_path)
        await engine.continue_act(cycle, instruction="fix the lint error")
        assert script.turns[Stage.ACT] == 1

    async def test_a_second_turn_counts_on(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The number comes from the records, so a worker restart cannot lose count."""
        engine, cycle, script = await self.finished(settings, registry, targets, tmp_path)
        turn = StageOutcome(
            status=StageStatus.DONE,
            blob_keys={f"{CONTINUE_LABEL}1": "transcripts/cy-1/act-c1.jsonl"},
        )
        script.outcomes[Stage.ACT] = turn
        await engine.continue_act(cycle, instruction="fix the lint error")
        await engine.continue_act(cycle, instruction="now run the tests")
        assert script.turns[Stage.ACT] == 2

    async def test_the_record_appends(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A replaced record would lose the Act run the person is talking about."""
        engine, cycle, _ = await self.finished(settings, registry, targets, tmp_path)
        result = await engine.continue_act(cycle, instruction="fix the lint error")
        assert [record.index for record in result.cycle.stages] == [0, 1, 2, 3, 4]
        assert result.cycle.stages[-1].stage is Stage.ACT

    async def test_the_turn_keeps_the_worktree(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A person who talks once usually talks twice."""
        git = FakeGit(tmp_path)
        engine, cycle, _ = await self.finished(settings, registry, targets, tmp_path, git=git)
        git.removed.clear()
        await engine.continue_act(cycle, instruction="fix the lint error")
        assert git.removed == []

    async def test_the_turn_adopts_the_same_worktree(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The edits the last run made are in there, and the turn builds on them."""
        git = FakeGit(tmp_path)
        item = WorkItem(key="SOD-412", summary="Add the sink")
        engine, cycle, _ = await self.finished(settings, registry, targets, tmp_path, git=git)
        git.added.clear()
        await engine.continue_act(cycle, instruction="fix the lint error", work_item=item)
        assert git.added == [("SOD-412", cycle.branch)]

    async def test_the_spend_charges_the_cycle(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A turn costs money, so the dollar ceiling has to see it."""
        engine, cycle, script = await self.finished(settings, registry, targets, tmp_path)
        script.outcomes[Stage.ACT] = StageOutcome(
            status=StageStatus.DONE, usage=Usage(requests=1, input_tokens=10, usd=0.25)
        )
        result = await engine.continue_act(cycle, instruction="fix the lint error")
        assert result.cycle.usage().usd == pytest.approx(0.25)

    async def test_a_token_exhausted_cycle_still_answers(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """This is the failure the turn exists for.

        A run that stopped at the cycle token ceiling is the one a person most wants to
        continue. Reading ``max_cycle_tokens`` refused exactly that turn, because a cycle
        that reached the ceiling has nothing left by definition.
        """
        engine, cycle, script = await self.finished(settings, registry, targets, tmp_path)
        cycle.stages[0].usage = Usage(input_tokens=settings.budget.max_cycle_tokens)
        result = await engine.continue_act(cycle, instruction="keep going")
        assert script.seen == [Stage.ACT]
        assert result.cycle.stages[-1].status is StageStatus.DONE

    async def test_the_turn_runs_under_the_turn_ceiling(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A fresh allowance is not an absent one. ``turn_tokens`` bounds the run."""
        engine, cycle, script = await self.finished(settings, registry, targets, tmp_path)
        cycle.stages[0].usage = Usage(input_tokens=settings.budget.max_cycle_tokens)
        await engine.continue_act(cycle, instruction="keep going")
        budget = script.budgets[Stage.ACT]
        assert budget.remaining_tokens() == settings.budget.turn_tokens
        assert budget.act_limits(settings).total_tokens_limit == settings.budget.turn_tokens

    async def test_a_turn_never_rewrites_a_finished_cycle(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """Asking a question must not rewrite the answer to an earlier one.

        A turn that fails used to mark the finished cycle ``failed`` and move its
        ``finished_at``, because :meth:`_finish` read one turn as the whole cycle. The
        record of a cycle that succeeded then said it had not.
        """
        engine, cycle, script = await self.finished(settings, registry, targets, tmp_path)
        assert cycle.status is CycleStatus.DONE
        finished = cycle.finished_at
        script.outcomes[Stage.ACT] = StageOutcome.failed("the agent gave up")
        result = await engine.continue_act(cycle, instruction="keep going")
        assert result.cycle.stages[-1].status is StageStatus.FAILED
        assert result.cycle.status is CycleStatus.DONE
        assert result.cycle.finished_at == finished

    async def test_a_blocked_turn_blocks_the_cycle(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """One outcome still moves it. A cycle waiting on an approval is blocked."""
        engine, cycle, script = await self.finished(settings, registry, targets, tmp_path)
        script.outcomes[Stage.ACT] = StageOutcome(status=StageStatus.RUNNING, blocked=True)
        result = await engine.continue_act(cycle, instruction="keep going")
        assert result.cycle.status is CycleStatus.BLOCKED

    async def test_the_turn_writes_the_cycle_record(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A web page reads the store, so the turn has to land there."""
        records = MemoryRecordStore()
        engine, cycle, _ = await self.finished(
            settings, registry, targets, tmp_path, records=records
        )
        await engine.continue_act(cycle, instruction="fix the lint error")
        stored = records.query(cycle_key(cycle.id)[0], sk_prefix=stage_prefix())
        assert len(stored) == 5

    async def test_the_turn_reads_the_stored_plan_back(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A turn runs in a new process, so the plan comes from the records."""
        records = MemoryRecordStore()
        engine, cycle, _ = await self.finished(
            settings, registry, targets, tmp_path, records=records
        )
        records.put(
            Record(
                pk=plan_key(cycle.id)[0],
                sk=plan_key(cycle.id)[1],
                kind=RecordKind.PLAN,
                data=Plan(
                    cycle_id=cycle.id,
                    rationale="Add the sink.",
                    steps=[PlanStep(id="s-1", intent="Write it.")],
                ).model_dump(mode="json"),
            )
        )
        result = await engine.continue_act(cycle, instruction="fix the lint error")
        assert result.state.plan is not None
        assert result.state.plan.steps[0].id == "s-1"


class TestAFailedStage:
    """A plan written from a scorecard that never arrived is worse than no plan."""

    async def test_the_walk_stops_at_the_failure(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        script = Script(outcomes={Stage.IMPROVE: StageOutcome.failed("the council raised")})
        engine = make_engine(settings, registry, targets, tmp_path, runner=script)
        result = await engine.run()
        assert script.seen == [Stage.IMPROVE]
        assert result.cycle.status is CycleStatus.FAILED
        assert result.failed is True

    async def test_the_reason_lands_on_the_record(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        script = Script(outcomes={Stage.PLAN: StageOutcome.failed("the meta council raised")})
        engine = make_engine(settings, registry, targets, tmp_path, runner=script)
        result = await engine.run()
        record = result.cycle.stage_record(Stage.PLAN)
        assert record is not None
        assert record.error == "the meta council raised"

    async def test_a_stage_that_raises_ends_the_cycle_and_not_the_worker(
        self,
        settings: Settings,
        registry: ModelRegistry,
        targets: TargetRegistry,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """An unattended loop that dies on one bad target is the worse failure."""
        script = Script(raises={Stage.IMPROVE: ValueError("the rubric is short")})
        engine = make_engine(settings, registry, targets, tmp_path, runner=script)
        with caplog.at_level("ERROR"):
            result = await engine.run()
        record = result.cycle.stages[0]
        assert record.status is StageStatus.FAILED
        assert record.error is not None
        assert "ValueError: the rubric is short" in record.error
        assert "raised" in caplog.text

    async def test_a_failed_cycle_changes_no_streak(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A cycle that scored nothing proves nothing."""
        script = Script(outcomes={Stage.IMPROVE: StageOutcome.failed("the council raised")})
        engine = make_engine(settings, registry, targets, tmp_path, runner=script)
        result = await engine.run()
        assert result.project.passing_streak == 0
        assert result.project.last_cycle_id is None

    async def test_a_failed_cycle_carries_a_finish_time(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        script = Script(outcomes={Stage.IMPROVE: StageOutcome.failed("the council raised")})
        engine = make_engine(settings, registry, targets, tmp_path, runner=script)
        result = await engine.run()
        assert result.cycle.finished_at is not None
        assert result.cycle.is_finished() is True


class TestABlockedStage:
    """A blocked cycle waits on a person, and then it resumes where it stopped."""

    def script(self) -> Script:
        """Build a script whose Act stage blocks.

        :returns: The script.
        """
        return Script(
            outcomes={
                Stage.ACT: StageOutcome(
                    status=StageStatus.RUNNING,
                    summary="1 question waits on a person",
                    blocked=True,
                )
            }
        )

    async def test_the_walk_stops_and_the_cycle_parks(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        script = self.script()
        engine = make_engine(settings, registry, targets, tmp_path, runner=script)
        result = await engine.run()
        assert script.seen == [Stage.IMPROVE, Stage.PLAN, Stage.ACT]
        assert result.cycle.status is CycleStatus.BLOCKED
        assert result.blocked is True

    async def test_a_parked_cycle_carries_no_finish_time(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The cycle is not finished, so the dashboard must not read it as done."""
        engine = make_engine(settings, registry, targets, tmp_path, runner=self.script())
        result = await engine.run()
        assert result.cycle.finished_at is None
        assert result.cycle.is_finished() is False

    async def test_the_act_record_stays_running_so_the_cycle_resumes(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """Only a RUNNING record makes ``next_stage`` return Act again."""
        engine = make_engine(settings, registry, targets, tmp_path, runner=self.script())
        result = await engine.run()
        assert result.cycle.next_stage() is Stage.ACT

    async def test_the_resumed_cycle_starts_at_act(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """This is the whole point of the block. Improve and Plan must not run twice."""
        records = MemoryRecordStore()
        engine = make_engine(
            settings, registry, targets, tmp_path, records=records, runner=self.script()
        )
        blocked = await engine.run()
        resumed = Script()
        engine.runner = resumed
        again = await engine.run(cycle=engine.load_cycle(blocked.cycle.id))
        assert resumed.seen == [Stage.ACT, Stage.OBSERVE]
        assert again.cycle.status is CycleStatus.DONE

    async def test_the_resumed_cycle_keeps_the_earlier_spend(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A restart that reset the ceiling would make the budget meaningless."""
        records = MemoryRecordStore()
        script = self.script()
        script.outcomes[Stage.IMPROVE] = StageOutcome(
            status=StageStatus.DONE, usage=Usage(requests=1, usd=2.0)
        )
        engine = make_engine(settings, registry, targets, tmp_path, records=records, runner=script)
        blocked = await engine.run()
        stored = engine.load_cycle(blocked.cycle.id)
        assert stored is not None
        budget = CycleBudget.from_cycle(stored, settings.budget)
        assert budget.spent.usd == pytest.approx(2.0)
        assert budget.act_runs == 1

    async def test_a_retried_act_stage_appends_a_second_record(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A replaced record would reset the Act count, so a cycle could retry forever."""
        records = MemoryRecordStore()
        engine = make_engine(
            settings, registry, targets, tmp_path, records=records, runner=self.script()
        )
        blocked = await engine.run()
        engine.runner = Script()
        await engine.run(cycle=engine.load_cycle(blocked.cycle.id))
        stored = engine.load_cycle(blocked.cycle.id)
        assert stored is not None
        assert [record.stage for record in stored.stages].count(Stage.ACT) == 2


class TestTheBudgetStop:
    """A ceiling the cycle reached stops the next stage before it costs anything."""

    def spent(self, settings: Settings) -> Script:
        """Build a script whose Improve stage spends the whole cycle budget.

        :param settings: The resolved settings, for the ceiling.
        :returns: The script.
        """
        return Script(
            outcomes={
                Stage.IMPROVE: StageOutcome(
                    status=StageStatus.DONE,
                    usage=Usage(requests=1, usd=settings.budget.max_cycle_usd + 1.0),
                )
            }
        )

    async def test_the_next_stage_fails_with_the_ceiling_named(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A dashboard reader learns why a cycle stopped without opening a transcript."""
        script = self.spent(settings)
        engine = make_engine(settings, registry, targets, tmp_path, runner=script)
        result = await engine.run()
        assert script.seen == [Stage.IMPROVE]
        record = result.cycle.stage_record(Stage.PLAN)
        assert record is not None
        assert record.status is StageStatus.FAILED
        assert record.error is not None
        assert "max_cycle_usd" in record.error

    async def test_the_cycle_fails(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        engine = make_engine(settings, registry, targets, tmp_path, runner=self.spent(settings))
        result = await engine.run()
        assert result.cycle.status is CycleStatus.FAILED

    async def test_the_token_ceiling_stops_a_cycle_too(
        self, no_config_file: Path, registry: ModelRegistry, targets: TargetRegistry
    ) -> None:
        tight = load_settings(None, budget={"max_cycle_tokens": 10})
        script = Script(
            outcomes={
                Stage.IMPROVE: StageOutcome(
                    status=StageStatus.DONE, usage=Usage(input_tokens=100, output_tokens=50)
                )
            }
        )
        engine = make_engine(tight, registry, targets, no_config_file, runner=script)
        result = await engine.run()
        record = result.cycle.stage_record(Stage.PLAN)
        assert record is not None
        assert record.error is not None
        assert "max_cycle_tokens" in record.error


class TestTheRecordedTokenAllowance:
    """Nothing else records that a ceiling stopped a stage, so the record has to.

    ``WrapUpAtLimits`` makes a limited Act run return normally. No ``stopped`` event lands,
    the stop reason reads ``finished``, and the stage reads ``failed`` because plan steps
    failed. The allowance plus the usage is the only evidence a reader gets.
    """

    async def test_the_first_stage_gets_the_whole_ceiling(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        engine = make_engine(settings, registry, targets, tmp_path)
        result = await engine.run()
        record = result.cycle.stage_record(Stage.IMPROVE)
        assert record is not None
        assert record.token_limit == settings.budget.max_cycle_tokens

    async def test_a_later_stage_gets_what_the_earlier_ones_left(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """Act runs under the cycle remainder, which is why Plan's spend shrinks it."""
        script = Script(
            outcomes={
                Stage.IMPROVE: StageOutcome(
                    status=StageStatus.DONE, usage=Usage(input_tokens=600, output_tokens=400)
                )
            }
        )
        engine = make_engine(settings, registry, targets, tmp_path, runner=script)
        result = await engine.run()
        record = result.cycle.stage_record(Stage.PLAN)
        assert record is not None
        assert record.token_limit == settings.budget.max_cycle_tokens - 1_000

    async def test_the_allowance_is_what_the_stage_had_before_it_ran(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """Charging first would record the allowance the stage already spent out of."""
        script = Script(
            outcomes={
                Stage.IMPROVE: StageOutcome(status=StageStatus.DONE, usage=Usage(input_tokens=500))
            }
        )
        engine = make_engine(settings, registry, targets, tmp_path, runner=script)
        result = await engine.run()
        record = result.cycle.stage_record(Stage.IMPROVE)
        assert record is not None
        assert record.token_limit == settings.budget.max_cycle_tokens


class TestTheTokenMultiplier:
    """A requeue may ask for a bigger ceiling, and the work item carries the request."""

    async def test_no_work_item_runs_under_the_configured_ceiling(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        engine = make_engine(settings, registry, targets, tmp_path)
        assert engine.budget_for(None) is settings.budget

    async def test_an_item_with_no_multiplier_changes_nothing(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        engine = make_engine(settings, registry, targets, tmp_path)
        assert engine.budget_for(WorkItem(key="SOD-412")) is settings.budget

    async def test_a_multiplier_of_one_changes_nothing(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The API may send 1.0, and a copy with the same value would waste a model build."""
        engine = make_engine(settings, registry, targets, tmp_path)
        item = WorkItem(key="SOD-412", token_multiplier=1.0)
        assert engine.budget_for(item) is settings.budget

    async def test_a_multiplier_scales_the_token_ceiling(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        engine = make_engine(settings, registry, targets, tmp_path)
        item = WorkItem(key="SOD-412", token_multiplier=2.0)
        scaled = engine.budget_for(item)
        assert scaled.max_cycle_tokens == settings.budget.max_cycle_tokens * 2

    async def test_a_fractional_multiplier_rounds_down_to_a_whole_token(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        engine = make_engine(settings, registry, targets, tmp_path)
        item = WorkItem(key="SOD-412", token_multiplier=1.5)
        scaled = engine.budget_for(item)
        assert scaled.max_cycle_tokens == int(settings.budget.max_cycle_tokens * 1.5)

    async def test_it_leaves_every_other_ceiling_alone(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A token ceiling stopped the last attempt. The dollar ceiling did not."""
        engine = make_engine(settings, registry, targets, tmp_path)
        scaled = engine.budget_for(WorkItem(key="SOD-412", token_multiplier=3.0))
        assert scaled.max_cycle_usd == settings.budget.max_cycle_usd
        assert scaled.act_run_usd == settings.budget.act_run_usd
        assert scaled.act_tool_calls_limit == settings.budget.act_tool_calls_limit

    async def test_a_cycle_records_the_raised_allowance(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The whole point is that the next run gets further, so the record must show it."""
        engine = make_engine(settings, registry, targets, tmp_path)
        item = WorkItem(key="SOD-412", summary="Add the sink", token_multiplier=2.0)
        result = await engine.run(work_item=item)
        record = result.cycle.stage_record(Stage.IMPROVE)
        assert record is not None
        assert record.token_limit == settings.budget.max_cycle_tokens * 2


class TestTheCacheFlag:
    """The engine decides the cache, because only it knows the promotion streak."""

    async def test_observe_scores_fresh_on_a_deciding_cycle(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        records = MemoryRecordStore()
        script = Script()
        engine = make_engine(settings, registry, targets, tmp_path, records=records, runner=script)
        engine.save_project(ProjectState(project_id="sodbreak", maturity=3, passing_streak=1))
        await engine.run()
        assert script.cache_flags[Stage.OBSERVE] is False
        assert script.cache_flags[Stage.IMPROVE] is True

    async def test_every_other_cycle_keeps_the_cache(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        script = Script()
        engine = make_engine(settings, registry, targets, tmp_path, runner=script)
        await engine.run()
        assert script.cache_flags[Stage.OBSERVE] is True

    async def test_the_no_cache_flag_beats_the_streak(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """``--no-cache`` means no cache, and the sweep always passes it."""
        script = Script()
        engine = make_engine(settings, registry, targets, tmp_path, runner=script, use_cache=False)
        await engine.run()
        assert set(script.cache_flags.values()) == {False}


class TestSettlingTheProject:
    """Only the Observe scorecard moves the streaks."""

    async def test_the_observe_scorecard_moves_the_project(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        records = MemoryRecordStore()
        script = Script(observed=card_at(4, 5))
        engine = make_engine(settings, registry, targets, tmp_path, records=records, runner=script)
        result = await engine.run()
        assert result.project.passing_streak == 1
        assert result.project.last_cycle_id == result.cycle.id

    async def test_the_moved_state_reaches_the_record(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The next cycle reads the streak from the record, so the record has to hold it."""
        records = MemoryRecordStore()
        script = Script(observed=card_at(4, 5))
        engine = make_engine(settings, registry, targets, tmp_path, records=records, runner=script)
        await engine.run()
        assert engine.project_state().passing_streak == 1

    async def test_a_cycle_that_scored_nothing_holds_the_streaks(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        script = Script()
        engine = make_engine(settings, registry, targets, tmp_path, runner=script)
        result = await engine.run()
        assert result.project.passing_streak == 0
        assert result.project.last_cycle_id is None

    async def test_a_skipped_observe_stage_holds_the_streaks(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A skipped stage produced no judgment, even when a card is in the state."""
        script = Script(observed=card_at(4, 5))
        script.outcomes[Stage.OBSERVE] = StageOutcome.skipped("maturity activates no target")
        engine = make_engine(settings, registry, targets, tmp_path, runner=script)
        result = await engine.run()
        assert result.project.passing_streak == 0

    async def test_a_second_passing_cycle_raises_the_proposal(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        records = MemoryRecordStore()
        engine = make_engine(
            settings,
            registry,
            targets,
            tmp_path,
            records=records,
            runner=Script(observed=card_at(4, 5)),
        )
        await engine.run()
        result = await engine.run()
        assert result.project.proposal is not None
        assert result.project.proposal.move is MaturityMove.PROMOTE
        assert result.project.maturity == settings.project.maturity


class TestTheWorkspace:
    """A failed cycle's working tree is the only evidence of what the agent did."""

    async def test_no_manager_means_no_workspace(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        engine = make_engine(settings, registry, targets, tmp_path, runner=Script())
        cycle = engine.new_cycle(cycle_id="cy-1")
        assert engine.workspace_for(cycle, None) is None

    async def test_a_cycle_with_no_issue_names_the_worktree_after_itself(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        git = FakeGit(tmp_path)
        engine = make_engine(settings, registry, targets, tmp_path, git=git, runner=Script())
        cycle = engine.new_cycle(cycle_id="cy-1")
        engine.workspace_for(cycle, None)
        assert git.added == [("cy-1", f"{settings.forge.branch_prefix}cy-1")]

    async def test_an_issue_names_the_worktree_after_the_key(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """One issue keeps one worktree, so a restart finds its own work."""
        git = FakeGit(tmp_path)
        engine = make_engine(settings, registry, targets, tmp_path, git=git, runner=Script())
        item = WorkItem(key="SOD-412", summary="Add the sink", branch="sodbreak/sod-412")
        cycle = engine.new_cycle(work_item=item)
        engine.workspace_for(cycle, item)
        assert git.added == [("SOD-412", "sodbreak/sod-412")]

    async def test_a_fresh_issue_gets_the_default_leaf(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        git = FakeGit(tmp_path)
        engine = make_engine(settings, registry, targets, tmp_path, git=git, runner=Script())
        item = WorkItem(key="SOD-412", summary="Add the sink")
        cycle = engine.new_cycle(work_item=item)
        assert cycle.branch == "sodbreak/sod-412/default"
        engine.workspace_for(cycle, item)
        assert git.added == [("SOD-412", "sodbreak/sod-412/default")]

    async def test_the_branch_the_workspace_chose_is_written_back(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """Origin held the bare legacy branch, so the workspace took it and the item must say so."""
        from sodbreak.jira.queue import work_record
        from sodbreak.storage.keys import work_key
        from sodbreak.storage.memory import MemoryRecordStore

        class StemGit(FakeGit):
            def add(self, name: str, branch: str) -> Workspace:
                found = super().add(name, branch)
                return Workspace(path=found.path, branch=branch.removesuffix("/default"), name=name)

        git = StemGit(tmp_path)
        records = MemoryRecordStore()
        item = WorkItem(key="SOD-412", summary="Add the sink")
        records.put(work_record(item, version=0))
        engine = make_engine(
            settings, registry, targets, tmp_path, git=git, runner=Script(), records=records
        )
        cycle = engine.new_cycle(work_item=item)
        workspace = engine.workspace_for(cycle, item)
        assert workspace is not None
        assert workspace.branch == "sodbreak/sod-412"
        assert cycle.branch == "sodbreak/sod-412"
        stored = records.get(*work_key("SOD-412"))
        assert stored is not None
        assert WorkItem.model_validate(stored.data).branch == "sodbreak/sod-412"

    async def test_a_plain_cycle_refreshes_nothing(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The reset discards work, so nothing but an explicit request may trigger it."""
        git = FakeGit(tmp_path)
        engine = make_engine(settings, registry, targets, tmp_path, git=git, runner=Script())
        item = WorkItem(key="SOD-412", branch="sodbreak/sod-412")
        engine.workspace_for(engine.new_cycle(work_item=item), item)
        assert git.refreshed == []

    async def test_a_cycle_with_no_issue_refreshes_nothing(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """No issue means no flag to read, and the flag lives on the issue."""
        git = FakeGit(tmp_path)
        engine = make_engine(settings, registry, targets, tmp_path, git=git, runner=Script())
        engine.workspace_for(engine.new_cycle(cycle_id="cy-1"), None)
        assert git.refreshed == []

    async def test_an_item_that_asked_gets_its_branch_reset(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        git = FakeGit(tmp_path)
        engine = make_engine(settings, registry, targets, tmp_path, git=git, runner=Script())
        item = WorkItem(key="SOD-412", branch="sodbreak/sod-412", refresh_from_origin=True)
        workspace = engine.workspace_for(engine.new_cycle(work_item=item), item)
        assert git.refreshed == [workspace]

    async def test_the_worktree_comes_first(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """``git reset --hard`` runs inside a worktree, so one must exist before it."""
        git = FakeGit(tmp_path)
        engine = make_engine(settings, registry, targets, tmp_path, git=git, runner=Script())
        item = WorkItem(key="SOD-412", branch="sodbreak/sod-412", refresh_from_origin=True)
        engine.workspace_for(engine.new_cycle(work_item=item), item)
        assert git.added == [("SOD-412", "sodbreak/sod-412")]
        assert git.refreshed[0].branch == "sodbreak/sod-412"

    async def test_a_plain_cycle_discards_nothing(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The discard throws every commit away, so it waits for an explicit request."""
        git = FakeGit(tmp_path)
        engine = make_engine(settings, registry, targets, tmp_path, git=git, runner=Script())
        item = WorkItem(key="SOD-412", branch="sodbreak/sod-412")
        cycle = engine.new_cycle(work_item=item)
        engine.workspace_for(cycle, item)
        assert git.discarded == []
        assert cycle.discarded_commits is False

    async def test_an_item_that_asked_gets_its_branch_discarded(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        git = FakeGit(tmp_path)
        engine = make_engine(settings, registry, targets, tmp_path, git=git, runner=Script())
        item = WorkItem(key="SOD-412", branch="sodbreak/sod-412", discard_commits=True)
        cycle = engine.new_cycle(work_item=item)
        workspace = engine.workspace_for(cycle, item)
        assert git.discarded == [workspace]
        assert git.refreshed == []

    async def test_the_cycle_records_the_discard(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The push needs a lease, and the cycle is what carries that fact to the Act stage."""
        git = FakeGit(tmp_path)
        engine = make_engine(settings, registry, targets, tmp_path, git=git, runner=Script())
        item = WorkItem(key="SOD-412", branch="sodbreak/sod-412", discard_commits=True)
        cycle = engine.new_cycle(work_item=item)
        engine.workspace_for(cycle, item)
        assert cycle.discarded_commits is True

    async def test_the_reset_clears_the_request(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A request that outlived its cycle would reset the branch again mid cycle."""
        git = FakeGit(tmp_path)
        records = MemoryRecordStore()
        item = WorkItem(key="SOD-412", branch="sodbreak/sod-412", discard_commits=True)
        records.put(work_record(item, version=0))
        engine = make_engine(
            settings, registry, targets, tmp_path, git=git, records=records, runner=Script()
        )
        engine.workspace_for(engine.new_cycle(work_item=item), item)
        found = records.get(*work_key("SOD-412"))
        assert found is not None
        assert found.data["discard_commits"] is False

    async def test_a_cycle_with_no_record_store_still_resets(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """``sodbreak cycle run`` builds an engine with no store, and the reset still has to run."""
        git = FakeGit(tmp_path)
        engine = make_engine(settings, registry, targets, tmp_path, git=git, runner=Script())
        item = WorkItem(key="SOD-412", branch="sodbreak/sod-412", discard_commits=True)
        engine.workspace_for(engine.new_cycle(work_item=item), item)
        assert len(git.discarded) == 1

    async def test_a_resumed_turn_does_not_reset_again(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The regression test for the double reset. It covers the origin refresh too.

        A blocked item keeps its lease, so the same cycle resumes and re-enters
        :meth:`CycleEngine.workspace_for`. A second discard there would throw away the work
        the cycle just did.
        """
        git = FakeGit(tmp_path)
        records = MemoryRecordStore()
        item = WorkItem(key="SOD-412", branch="sodbreak/sod-412", discard_commits=True)
        records.put(work_record(item, version=0))
        engine = make_engine(
            settings, registry, targets, tmp_path, git=git, records=records, runner=Script()
        )
        cycle = (await engine.run(work_item=item)).cycle
        assert len(git.discarded) == 1
        found = records.get(*work_key("SOD-412"))
        assert found is not None
        fresh = WorkItem.model_validate(found.data)
        await engine.continue_act(cycle, instruction="fix the lint error", work_item=fresh)
        assert len(git.discarded) == 1

    async def test_the_stages_read_the_worktree_rather_than_the_root(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        worktree = tmp_path / "worktree"
        worktree.mkdir()
        git = FakeGit(worktree)
        engine = make_engine(settings, registry, targets, tmp_path, git=git, runner=Script())
        cycle = engine.new_cycle(cycle_id="cy-1")
        workspace = engine.workspace_for(cycle, None)
        ctx = engine.context(cycle, CycleBudget(settings=settings.budget), workspace=workspace)
        assert ctx.root == worktree

    async def test_the_branch_reaches_the_cycle_record(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        git = FakeGit(tmp_path)
        engine = make_engine(settings, registry, targets, tmp_path, git=git, runner=Script())
        result = await engine.run()
        assert result.cycle.branch == f"{settings.forge.branch_prefix}{result.cycle.id}"

    async def test_the_worktree_stays_by_default(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        git = FakeGit(tmp_path)
        engine = make_engine(settings, registry, targets, tmp_path, git=git, runner=Script())
        await engine.run()
        assert git.removed == []

    async def test_a_finished_cycle_removes_the_worktree_when_asked(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        git = FakeGit(tmp_path)
        engine = make_engine(
            settings,
            registry,
            targets,
            tmp_path,
            git=git,
            runner=Script(),
            remove_workspace=True,
        )
        await engine.run()
        assert len(git.removed) == 1

    async def test_a_failed_cycle_keeps_the_worktree_for_a_person(
        self,
        settings: Settings,
        registry: ModelRegistry,
        targets: TargetRegistry,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The tree is the only evidence of what the agent did, so it survives."""
        git = FakeGit(tmp_path)
        script = Script(outcomes={Stage.ACT: StageOutcome.failed("git refused the commit")})
        engine = make_engine(
            settings,
            registry,
            targets,
            tmp_path,
            git=git,
            runner=script,
            remove_workspace=True,
        )
        with caplog.at_level("INFO"):
            await engine.run()
        assert git.removed == []
        assert "the worktree stays for a person to read" in caplog.text

    async def test_no_workspace_removes_nothing(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        engine = make_engine(
            settings, registry, targets, tmp_path, runner=Script(), remove_workspace=True
        )
        result = await engine.run()
        assert result.cycle.status is CycleStatus.DONE


class TestTheCycleResult:
    """What the CLI and the worker read after a cycle."""

    async def test_the_result_carries_the_cycle_the_state_and_the_project(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        engine = make_engine(
            settings, registry, targets, tmp_path, runner=Script(observed=card_at(4))
        )
        result = await engine.run()
        assert isinstance(result, CycleResult)
        assert result.state.observed is not None
        assert result.project.project_id == "sodbreak"
        assert len(result.outcomes) == 4

    async def test_the_stage_summary_reads_in_run_order(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        script = Script(outcomes={Stage.ACT: StageOutcome.skipped("no executor")})
        engine = make_engine(settings, registry, targets, tmp_path, runner=script)
        result = await engine.run()
        assert result.stage_summary() == ("improve=done, plan=done, act=skipped, observe=done")

    async def test_a_finished_cycle_is_neither_blocked_nor_failed(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        engine = make_engine(settings, registry, targets, tmp_path, runner=Script())
        result = await engine.run()
        assert result.blocked is False
        assert result.failed is False


class TestOneWholeCycle:
    """One cycle, end to end, under ``TestModel``. No git, no forge, and no executor."""

    def engine(
        self,
        settings: Settings,
        registry: ModelRegistry,
        targets: TargetRegistry,
        tree: Path,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> CycleEngine:
        """Build the engine for the end to end run.

        :param settings: The resolved settings.
        :param registry: The role to model mapping.
        :param targets: The target library.
        :param tree: The tree to score.
        :param records: The record store.
        :param blobs: The blob store.
        :returns: The engine.
        """
        return make_engine(settings, registry, targets, tree, records=records, blobs=blobs)

    async def test_the_cycle_finishes_with_four_stage_records(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tree: Path
    ) -> None:
        records = MemoryRecordStore()
        engine = self.engine(settings, registry, targets, tree, records, MemoryBlobStore())
        result = await engine.run(dry_run=True)
        assert result.cycle.status is CycleStatus.DONE
        assert [record.stage for record in result.cycle.stages] == list(STAGE_ORDER)

    async def test_the_act_stage_skips_with_no_executor(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tree: Path
    ) -> None:
        """A scoring only cycle is a legitimate cycle, and it must not fail."""
        engine = self.engine(
            settings, registry, targets, tree, MemoryRecordStore(), MemoryBlobStore()
        )
        result = await engine.run(dry_run=True)
        record = result.cycle.stage_record(Stage.ACT)
        assert record is not None
        assert record.status is StageStatus.SKIPPED

    async def test_both_scorecards_land_in_the_state(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tree: Path
    ) -> None:
        engine = self.engine(
            settings, registry, targets, tree, MemoryRecordStore(), MemoryBlobStore()
        )
        result = await engine.run(dry_run=True)
        assert result.state.scorecard is not None
        assert result.state.observed is not None
        assert result.state.plan is not None

    async def test_every_stage_record_reaches_the_store(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tree: Path
    ) -> None:
        records = MemoryRecordStore()
        engine = self.engine(settings, registry, targets, tree, records, MemoryBlobStore())
        result = await engine.run(dry_run=True)
        pk, _ = cycle_key(result.cycle.id)
        assert len(records.query(pk, sk_prefix=stage_prefix())) == 4

    async def test_the_observe_verdicts_sit_in_their_own_partition(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tree: Path
    ) -> None:
        """A shared partition would let Observe write over the Improve ballots."""
        records = MemoryRecordStore()
        engine = self.engine(settings, registry, targets, tree, records, MemoryBlobStore())
        result = await engine.run(dry_run=True)
        improve_pk, improve_sk = verdict_key(result.cycle.id, "demo-one")
        observe_pk, observe_sk = verdict_key(f"{result.cycle.id}-observe", "demo-one")
        assert records.get(improve_pk, improve_sk) is not None
        assert records.get(observe_pk, observe_sk) is not None

    async def test_every_transcript_reaches_the_blob_store(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tree: Path
    ) -> None:
        blobs = MemoryBlobStore()
        engine = self.engine(settings, registry, targets, tree, MemoryRecordStore(), blobs)
        result = await engine.run(dry_run=True)
        keys = {key for record in result.cycle.stages for key in record.blob_keys.values()}
        assert any(key.startswith("transcripts/") for key in keys)
        assert any(key.startswith("scorecards/") for key in keys)
        assert any(key.startswith("plans/") for key in keys)

    async def test_the_cycle_reports_what_it_spent(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tree: Path
    ) -> None:
        """A test model costs nothing, so the dollars stay at zero and the requests do not."""
        engine = self.engine(
            settings, registry, targets, tree, MemoryRecordStore(), MemoryBlobStore()
        )
        result = await engine.run(dry_run=True)
        spent = result.cycle.usage()
        assert spent.requests > 0
        assert spent.usd == 0.0
