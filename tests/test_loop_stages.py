"""Cover the four stage implementations.

Four properties carry more weight than the rest, and each one has a test that fails loudly
if the behavior moves.

1. **Observe records under its own cycle id.** Improve and Observe score the same targets.
   A shared id would make the second run write over the first council's ballots and its
   transcript, so the audit trail would lose half of itself.
2. **A blocked Act stage records ``RUNNING``.** An approval request is neither a success
   nor a failure. Only a ``RUNNING`` record makes a resumed cycle return to Act.
3. **The Act stage commits in platform code.** The subject and the three trailers come from
   :func:`~sodbreak.loop.stages.commit_subject` and
   :func:`~sodbreak.forges.workspace.commit_message`, so the audit trail is guaranteed
   rather than requested.
4. **A stage charges nothing.** The engine charges the budget from the reported usage. A
   stage that charged as well would count every cycle twice.

Every test here runs ``TestModel`` or a fake, so nothing reaches a provider, a forge, or
git.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai import ToolApproved, ToolDenied
from pydantic_ai.models.test import TestModel

from sodbreak.act.protocol import (
    ActError,
    ActEvent,
    ActQuestion,
    ActRequest,
    ActResult,
    ActStepOutcome,
    ActStepStatus,
    StopReason,
)
from sodbreak.config import Aggregator, CouncilShape, ElectionStrategy, Settings, load_settings
from sodbreak.forges.base import ForgeError, PullRequest, PullRequestRequest
from sodbreak.forges.workspace import Commit, GitError, Workspace
from sodbreak.llm.registry import ModelRegistry
from sodbreak.loop.budget import CycleBudget
from sodbreak.loop.stages import (
    APPROVE_ANSWER,
    COMMIT_TYPE,
    DENY_ANSWER,
    OBSERVE_SUFFIX,
    SUBJECT_WIDTH,
    ActStage,
    CycleState,
    ImproveStage,
    ObserveStage,
    PlanStage,
    ScoringStage,
    StageContext,
    StageOutcome,
    commit_subject,
    guidance_for,
    next_turn,
    runner_for,
    scoring_cycle_id,
)
from sodbreak.models.council import Verdict
from sodbreak.models.cycle import CONTINUE_LABEL, Cycle, Stage, StageRecord, StageStatus
from sodbreak.models.plan import Plan, PlanStep
from sodbreak.models.score import ComplianceStatus, Direction, Exemption, Scorecard, TargetScore
from sodbreak.models.target import EvidenceSpec, Target
from sodbreak.models.usage import Usage
from sodbreak.models.work import Question, QuestionKind, QuestionStatus, WorkItem
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import plan_key, target_state_key
from sodbreak.storage.memory import MemoryBlobStore, MemoryRecordStore
from sodbreak.targets.registry import TargetRegistry

FAST = "councilor.fast"
PLANNER = "planner.deep"

#: Two small shapes. A test council of two members over one round still runs the protocol.
SHAPES = {
    "default": CouncilShape(
        members=2,
        rounds=1,
        election=ElectionStrategy.MEDIAN_BALLOT,
        control_member=False,
        model_mix=[FAST],
    ),
    "meta": CouncilShape(
        members=2,
        rounds=1,
        election=ElectionStrategy.MEDIAN_BALLOT,
        aggregator=Aggregator.PRESIDENT,
        control_member=False,
        model_mix=[PLANNER],
    ),
}


def make_target(target_id: str, *, maturity: int = 1) -> Target:
    """Build a target that reads the Python files under ``src``.

    :param target_id: The target id.
    :param maturity: The maturity that activates it.
    :returns: The target.
    """
    return Target(
        id=target_id,
        title=f"The {target_id} target",
        description="Scores a demo tree.",
        maturity=maturity,
        evidence=EvidenceSpec(globs=["src/*.py"]),
        rubric={1: "nothing", 2: "a little", 3: "some", 4: "most", 5: "all"},
        body="Look for a configured logger.",
    )


def make_verdict(
    target_id: str,
    *,
    level: int = 2,
    cached: bool = False,
    status: ComplianceStatus = ComplianceStatus.FAIL,
    exemption: Exemption | None = None,
) -> Verdict:
    """Build one verdict by hand.

    :param target_id: The target it judged.
    :param level: The rubric level.
    :param cached: The verdict came from the cache.
    :param status: The compliance status.
    :param exemption: The live exemption, when one applies.
    :returns: The verdict.
    """
    return Verdict(
        target_id=target_id,
        council_id=f"cy-1-{target_id}",
        cycle_id="cy-1",
        level=level,
        status=status,
        direction=Direction.SAME,
        cached=cached,
        exemption=exemption,
        usage=Usage(requests=1, input_tokens=10, output_tokens=5),
    )


def make_plan(*, steps: int = 1, targets: list[str] | None = None) -> Plan:
    """Build a plan the Act stage can carry out.

    :param steps: How many steps to write.
    :param targets: The target ids every step advances.
    :returns: The plan.
    """
    named = ["demo-one"] if targets is None else targets
    return Plan(
        cycle_id="cy-1",
        steps=[
            PlanStep(id=f"step-{number}", intent=f"Do the {number} thing", targets=named)
            for number in range(1, steps + 1)
        ],
        rationale="The logger is missing, so the log sink target cannot pass.",
        president_id="m-1",
    )


def make_result(
    *,
    questions: list[ActQuestion] | None = None,
    error: str | None = None,
    status: ActStepStatus = ActStepStatus.DONE,
    repair_model: str = "",
) -> ActResult:
    """Build what a fake executor returns.

    :param questions: The approvals the run waits on.
    :param error: The failure message, when the run failed.
    :param status: How the one step ended.
    :param repair_model: The model a repair pass ran on. An empty string means no pass ran.
    :returns: The result.
    """
    return ActResult(
        cycle_id="cy-1",
        executor="fake",
        output="done",
        usage=Usage(requests=2, input_tokens=100, output_tokens=20, usd=0.01),
        steps=[ActStepOutcome(step_id="step-1", status=status, summary="wrote a logger")],
        events=[ActEvent(type="output", at=dt.datetime(2026, 1, 1, tzinfo=dt.UTC))],
        tool_calls=["write_file"],
        questions=questions or [],
        stopped=StopReason.BLOCKED if questions else StopReason.FINISHED,
        error=error,
        repair_model=repair_model,
    )


def make_question(
    *,
    question_id: str = "q-1",
    kind: QuestionKind = QuestionKind.APPROVAL,
    cycle_id: str | None = "cy-1",
    tool_call_id: str | None = "call-1",
    status: QuestionStatus = QuestionStatus.ANSWERED,
    answer: str | None = APPROVE_ANSWER,
) -> Question:
    """Build one stored question on the demo issue.

    :param question_id: The question id.
    :param kind: What kind of question it is.
    :param cycle_id: The cycle that asked it.
    :param tool_call_id: The harness tool call it answers.
    :param status: Whether a person has answered it.
    :param answer: What the person said.
    :returns: The question.
    """
    return Question(
        id=question_id,
        issue_key="SOD-412",
        kind=kind,
        text="run git push?",
        options=[APPROVE_ANSWER, DENY_ANSWER],
        cycle_id=cycle_id,
        tool_call_id=tool_call_id,
        status=status,
        answer=answer,
    )


class FakeExecutor:
    """Stand in for the harness, and record what it was asked to do."""

    name = "fake"

    def __init__(self, result: ActResult | None = None, raises: Exception | None = None) -> None:
        """Hold the canned answer.

        :param result: What :meth:`run` returns.
        :param raises: What :meth:`run` raises instead.
        """
        self.result = result if result is not None else make_result()
        self.raises = raises
        self.requests: list[ActRequest] = []

    async def run(self, request: ActRequest) -> ActResult:
        """Record the request and answer.

        :param request: What the stage asked for.
        :raises Exception: Whatever ``raises`` holds.
        :returns: The canned result.
        """
        self.requests.append(request)
        if self.raises is not None:
            raise self.raises
        return self.result


class FakeGit:
    """Stand in for the workspace manager. No git process runs."""

    def __init__(self, commit: Commit | None = None, raises: Exception | None = None) -> None:
        """Hold the canned answers.

        :param commit: What :meth:`commit` returns. ``None`` means nothing changed.
        :param raises: What :meth:`commit` raises instead.
        """
        self.canned = commit
        self.raises = raises
        self.messages: list[str] = []
        self.pushed: list[str] = []
        self.forced: list[bool] = []
        self.removed: list[Workspace] = []

    def commit(self, workspace: Workspace, message: str) -> Commit | None:
        """Record the message and answer.

        :param workspace: The workspace to commit.
        :param message: The message the stage built.
        :raises Exception: Whatever ``raises`` holds.
        :returns: The canned commit.
        """
        self.messages.append(message)
        if self.raises is not None:
            raise self.raises
        return self.canned

    def diff(self, workspace: Workspace) -> str:
        """Return a one line patch.

        :param workspace: The workspace to read.
        :returns: The patch text.
        """
        return "diff --git a/src/app.py b/src/app.py\n"

    def push(self, workspace: Workspace, *, force: bool = False) -> str:
        """Record the push and whether it forced.

        :param workspace: The workspace holding the branch.
        :param force: Send a lease, because the cycle discarded the branch.
        :returns: The branch that was pushed.
        """
        self.pushed.append(workspace.branch)
        self.forced.append(force)
        return workspace.branch

    def remove(self, workspace: Workspace) -> None:
        """Record the removal.

        :param workspace: The workspace to remove.
        """
        self.removed.append(workspace)


class FakeForge:
    """Stand in for GitHub and Bitbucket. No HTTP call happens."""

    def __init__(self, raises: Exception | None = None) -> None:
        """Hold the canned answer.

        :param raises: What :meth:`open_pull_request` raises instead.
        """
        self.raises = raises
        self.requests: list[PullRequestRequest] = []

    async def open_pull_request(self, request: PullRequestRequest) -> PullRequest:
        """Record the request and answer.

        :param request: What the stage asked for.
        :raises Exception: Whatever ``raises`` holds.
        :returns: The canned pull request.
        """
        self.requests.append(request)
        if self.raises is not None:
            raise self.raises
        return PullRequest(
            number=7,
            url="https://forge.invalid/pull/7",
            title=request.title,
            source_branch=request.source_branch,
            target_branch=request.target_branch,
        )


class FakeFeedback:
    """Stand in for the question channel."""

    def __init__(self, answered: list[Question] | None = None) -> None:
        """Start with no question, and with the answers a test supplies.

        :param answered: The questions the store already holds, which the Act stage reads
            to build its deferred results.
        """
        self.asked: list[dict[str, Any]] = []
        self.held: list[Question] = list(answered or [])

    def ask(self, issue_key: str, text: str, **options: Any) -> None:
        """Record one question.

        :param issue_key: The Jira issue key.
        :param text: What the loop needs to know.
        :param options: Everything else the stage passed.
        """
        self.asked.append({"issue_key": issue_key, "text": text, **options})

    def questions(self, issue_key: str) -> list[Question]:
        """Return every question raised on one issue.

        :param issue_key: The Jira issue key.
        :returns: The held questions.
        """
        return [question for question in self.held if question.issue_key == issue_key]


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
    """Build a two target library, one active at maturity 1 and one at maturity 5.

    :returns: The registry.
    """
    return TargetRegistry([make_target("demo-one"), make_target("demo-two", maturity=5)])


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


def make_context(
    settings: Settings,
    registry: ModelRegistry,
    targets: TargetRegistry,
    root: Path,
    **overrides: Any,
) -> StageContext:
    """Build a stage context with every collaborator absent unless a test adds it.

    :param settings: The resolved settings.
    :param registry: The role to model mapping.
    :param targets: The target library.
    :param root: The tree the stage reads.
    :param overrides: Anything a test replaces.
    :returns: The context.
    """
    options: dict[str, Any] = {
        "settings": settings,
        "registry": registry,
        "targets": targets,
        "cycle": Cycle(id="cy-1", project_id="sodbreak", maturity=1),
        "budget": CycleBudget(settings=settings.budget),
        "root": root,
        "test_models": True,
    }
    options.update(overrides)
    return StageContext(**options)


class TestTheScoringCycleId:
    """Improve and Observe must not write over each other."""

    def test_improve_keeps_the_plain_cycle_id(self) -> None:
        assert scoring_cycle_id("cy-1", Stage.IMPROVE) == "cy-1"

    def test_observe_appends_its_own_suffix(self) -> None:
        """A council id carries the cycle id, so the two stages need two ids."""
        assert scoring_cycle_id("cy-1", Stage.OBSERVE) == f"cy-1{OBSERVE_SUFFIX}"

    @pytest.mark.parametrize("stage", [Stage.PLAN, Stage.ACT])
    def test_every_other_stage_keeps_the_plain_id(self, stage: Stage) -> None:
        assert scoring_cycle_id("cy-1", stage) == "cy-1"


class TestTheActGuidance:
    """The Act prompt carries the policy, so the model reads it rather than guessing."""

    def test_no_target_renders_nothing(self) -> None:
        assert guidance_for([], 4) == ""

    def test_the_block_names_the_target_and_its_anchor(self) -> None:
        text = guidance_for([make_target("demo-one")], 4)
        assert "demo-one" in text
        assert "The demo-one target" in text
        assert "Level 4 needs this: most" in text

    def test_only_the_pass_level_anchor_reaches_the_prompt(self) -> None:
        """The whole rubric for ten targets would crowd out the plan."""
        text = guidance_for([make_target("demo-one")], 4)
        assert "a little" not in text

    def test_a_level_the_rubric_does_not_anchor_leaves_the_line_out(self) -> None:
        """A pass level outside 1 to 5 still renders the policy, with no anchor line."""
        text = guidance_for([make_target("demo-one")], 9)
        assert "demo-one" in text
        assert "needs this" not in text

    def test_each_target_gets_its_own_block(self) -> None:
        text = guidance_for([make_target("demo-one"), make_target("demo-two")], 4)
        assert text.count("Level 4 needs this") == 2


class TestTheCommitSubject:
    """A reviewer reads the policy a change serves from the subject line."""

    def test_one_advanced_target_becomes_the_scope(self) -> None:
        subject = commit_subject(make_plan(targets=["demo-one"]))
        assert subject.startswith(f"{COMMIT_TYPE}(demo-one): ")

    def test_several_advanced_targets_use_one_scope(self) -> None:
        """A list of scopes is not a scope."""
        subject = commit_subject(make_plan(targets=["demo-one", "demo-two"]))
        assert subject.startswith(f"{COMMIT_TYPE}(cycle): ")

    def test_no_advanced_target_uses_one_scope(self) -> None:
        subject = commit_subject(make_plan(targets=[]))
        assert subject.startswith(f"{COMMIT_TYPE}(cycle): ")

    def test_the_work_item_summary_wins(self) -> None:
        """A person wrote the issue summary, so it beats a generated intent."""
        item = WorkItem(key="SOD-412", summary="Add the central log sink")
        assert commit_subject(make_plan(), item).endswith("Add the central log sink")

    def test_an_empty_work_item_summary_falls_back_to_the_step(self) -> None:
        item = WorkItem(key="SOD-412", summary="   ")
        assert commit_subject(make_plan(), item).endswith("Do the 1 thing")

    def test_a_plan_with_no_step_falls_back_to_the_rationale(self) -> None:
        plan = Plan(cycle_id="cy-1", rationale="Nothing failed, so this tidies the docs")
        assert commit_subject(plan).endswith("Nothing failed, so this tidies the docs")

    def test_a_plan_with_nothing_at_all_still_builds_a_subject(self) -> None:
        assert commit_subject(Plan(cycle_id="cy-1")) == f"{COMMIT_TYPE}(cycle): carry out the plan"

    def test_a_long_summary_is_cut_at_a_word_boundary(self) -> None:
        """Git tooling wraps past 72 characters, so the subject stays inside it."""
        item = WorkItem(key="SOD-412", summary=" ".join(["logging"] * 20))
        subject = commit_subject(make_plan(), item)
        assert len(subject) <= SUBJECT_WIDTH
        assert not subject.endswith(" ")

    def test_one_long_word_is_cut_anyway(self) -> None:
        """No word boundary exists, so the subject cuts mid word rather than overflowing."""
        item = WorkItem(key="SOD-412", summary="l" * 200)
        subject = commit_subject(make_plan(), item)
        assert len(subject) == SUBJECT_WIDTH

    def test_newlines_in_a_summary_collapse(self) -> None:
        item = WorkItem(key="SOD-412", summary="Add the\nlog  sink")
        assert commit_subject(make_plan(), item).endswith("Add the log sink")


class TestTheStageOutcome:
    """Two constructors, because a skip and a failure read differently."""

    def test_a_skipped_stage_carries_no_error(self) -> None:
        """A skipped stage is not a failure, and the cycle still finishes."""
        outcome = StageOutcome.skipped("nothing to do")
        assert outcome.status is StageStatus.SKIPPED
        assert outcome.error is None
        assert outcome.summary == "nothing to do"

    def test_a_failed_stage_carries_the_reason_twice(self) -> None:
        """The dashboard reads the summary and the engine reads the error."""
        outcome = StageOutcome.failed("the council raised")
        assert outcome.status is StageStatus.FAILED
        assert outcome.error == "the council raised"
        assert outcome.summary == "the council raised"

    def test_a_fresh_outcome_reports_no_spend(self) -> None:
        assert StageOutcome(status=StageStatus.DONE).usage.total_tokens == 0


class TestTheStageContext:
    """Every collaborator arrives built, which is what lets one stage run alone."""

    def test_the_dry_run_flag_comes_from_the_cycle(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        cycle = Cycle(id="cy-1", project_id="sodbreak", maturity=1, dry_run=True)
        ctx = make_context(settings, registry, targets, tmp_path, cycle=cycle)
        assert ctx.dry_run is True

    def test_the_workspace_branch_wins_over_the_cycle_branch(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The worktree is where the commit lands, so its branch is the real one."""
        cycle = Cycle(id="cy-1", project_id="sodbreak", maturity=1, branch="sodbreak/cy-1")
        workspace = Workspace(path=tmp_path, branch="sodbreak/sod-412", name="SOD-412")
        ctx = make_context(settings, registry, targets, tmp_path, cycle=cycle, workspace=workspace)
        assert ctx.branch == "sodbreak/sod-412"

    def test_the_cycle_branch_applies_with_no_workspace(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        cycle = Cycle(id="cy-1", project_id="sodbreak", maturity=1, branch="sodbreak/cy-1")
        ctx = make_context(settings, registry, targets, tmp_path, cycle=cycle)
        assert ctx.branch == "sodbreak/cy-1"

    def test_a_cycle_with_no_branch_reports_an_empty_string(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        ctx = make_context(settings, registry, targets, tmp_path)
        assert ctx.branch == ""

    def test_the_maturity_decides_the_active_targets(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A project at maturity 1 scores a handful of targets, which keeps it cheap."""
        ctx = make_context(settings, registry, targets, tmp_path)
        assert [target.id for target in ctx.active_targets()] == ["demo-one"]

    def test_a_higher_maturity_activates_more(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        cycle = Cycle(id="cy-1", project_id="sodbreak", maturity=5)
        ctx = make_context(settings, registry, targets, tmp_path, cycle=cycle)
        assert len(ctx.active_targets()) == 2

    def test_a_blob_write_reaches_the_store(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        blobs = MemoryBlobStore()
        ctx = make_context(settings, registry, targets, tmp_path, blobs=blobs)
        key = ctx.put_text("a/b.json", "{}", content_type="application/json")
        assert key == "a/b.json"
        assert blobs.get_text("a/b.json") == "{}"

    def test_a_blob_write_with_no_store_reports_no_key(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A test and a dry run both run with no blob store, and neither may raise."""
        ctx = make_context(settings, registry, targets, tmp_path)
        assert ctx.put_text("a/b.json", "{}", content_type="application/json") == ""


class TestTheImproveStage:
    """Score the project, and hand the verdicts to the meta council."""

    async def test_the_scorecard_and_the_verdicts_reach_the_state(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tree: Path
    ) -> None:
        """The Plan stage reads both, and nothing else holds them."""
        ctx = make_context(settings, registry, targets, tree)
        outcome = await ImproveStage().run(ctx)
        assert outcome.status is StageStatus.DONE
        assert ctx.state.scorecard is not None
        assert [score.target_id for score in ctx.state.scorecard.scores] == ["demo-one"]
        assert [verdict.target_id for verdict in ctx.state.verdicts] == ["demo-one"]

    async def test_the_stage_reports_what_it_spent(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tree: Path
    ) -> None:
        """The engine charges the budget from this, so an empty usage would hide a cycle."""
        ctx = make_context(settings, registry, targets, tree)
        outcome = await ImproveStage().run(ctx)
        assert outcome.usage.requests > 0

    async def test_the_stage_charges_nothing_itself(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tree: Path
    ) -> None:
        """One place charges the budget. Two would count every cycle twice."""
        ctx = make_context(settings, registry, targets, tree)
        await ImproveStage().run(ctx)
        assert ctx.budget.spent.requests == 0

    async def test_the_summary_names_the_quorum_and_the_cache(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tree: Path
    ) -> None:
        ctx = make_context(settings, registry, targets, tree)
        outcome = await ImproveStage().run(ctx)
        assert "targets pass" in outcome.summary
        assert "quorum" in outcome.summary
        assert "0 cached" in outcome.summary

    async def test_the_scorecard_reaches_the_blob_store(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tree: Path
    ) -> None:
        blobs = MemoryBlobStore()
        ctx = make_context(settings, registry, targets, tree, blobs=blobs)
        outcome = await ImproveStage().run(ctx)
        key = outcome.blob_keys["scorecard"]
        assert key == "scorecards/cy-1/improve.json"
        assert json.loads(blobs.get_text(key))["cycle_id"] == "cy-1"

    async def test_every_transcript_key_reaches_the_stage_record(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tree: Path
    ) -> None:
        """The web UI opens a transcript from the stage record, so the key has to be there."""
        blobs = MemoryBlobStore()
        ctx = make_context(settings, registry, targets, tree, blobs=blobs)
        outcome = await ImproveStage().run(ctx)
        assert "transcript:demo-one" in outcome.blob_keys

    async def test_no_blob_store_leaves_no_empty_key_behind(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tree: Path
    ) -> None:
        ctx = make_context(settings, registry, targets, tree)
        outcome = await ImproveStage().run(ctx)
        assert outcome.blob_keys == {}

    async def test_a_maturity_that_activates_nothing_skips(
        self, settings: Settings, registry: ModelRegistry, tree: Path
    ) -> None:
        """A council costs money, so a stage with no target asks for none."""
        empty = TargetRegistry([make_target("demo-two", maturity=5)])
        ctx = make_context(settings, registry, empty, tree)
        outcome = await ImproveStage().run(ctx)
        assert outcome.status is StageStatus.SKIPPED
        assert "activates no target" in outcome.summary

    async def test_the_verdicts_reach_the_record_store(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tree: Path
    ) -> None:
        """A resumed cycle rebuilds its scorecard from these records."""
        records = MemoryRecordStore()
        ctx = make_context(settings, registry, targets, tree, records=records)
        await ImproveStage().run(ctx)
        assert records.get(*target_state_key("sodbreak", "demo-one")) is not None


class TestTheExemptions:
    """An exemption is approved once, then it has to survive a fresh council run."""

    def test_a_recorded_exemption_comes_back(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        records = MemoryRecordStore()
        exemption = Exemption(reason="the sink lands next quarter", approved_by="a-person")
        verdict = make_verdict("demo-one", status=ComplianceStatus.EXEMPT, exemption=exemption)
        pk, sk = target_state_key("sodbreak", "demo-one")
        records.put(
            Record(pk=pk, sk=sk, kind=RecordKind.TARGET_STATE, data=verdict.model_dump(mode="json"))
        )
        ctx = make_context(settings, registry, targets, tmp_path, records=records)
        stage = ImproveStage()
        found = stage.exemptions(stage.assessor(ctx), ctx.active_targets())
        assert found["demo-one"].approved_by == "a-person"

    def test_no_record_means_no_exemption(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        ctx = make_context(settings, registry, targets, tmp_path, records=MemoryRecordStore())
        stage = ImproveStage()
        assert stage.exemptions(stage.assessor(ctx), ctx.active_targets()) == {}

    def test_the_assessor_carries_the_stage_cycle_id(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """This is what keeps the Observe councils off the Improve records."""
        ctx = make_context(settings, registry, targets, tmp_path)
        assert ImproveStage().assessor(ctx).cycle_id == "cy-1"
        assert ObserveStage().assessor(ctx).cycle_id == f"cy-1{OBSERVE_SUFFIX}"

    def test_the_assessor_inherits_the_cache_flag(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The engine turns the cache off for a deciding cycle, through this flag."""
        ctx = make_context(settings, registry, targets, tmp_path, use_cache=False)
        assert ImproveStage().assessor(ctx).use_cache is False

    def test_a_test_run_carries_no_cost_ceiling(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """pydantic-ai holds no price for TestModel, so a cost limit warns on every call."""
        ctx = make_context(settings, registry, targets, tmp_path)
        limits = ImproveStage().assessor(ctx).usage_limits
        assert limits is not None
        assert limits.cost_limit is None


class TestTheObserveStage:
    """Score the project again, and compare. The comparison is the point."""

    async def test_the_result_lands_on_the_observed_fields(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tree: Path
    ) -> None:
        """The engine reads these to settle the promotion streak."""
        ctx = make_context(settings, registry, targets, tree)
        outcome = await ObserveStage().run(ctx)
        assert outcome.status is StageStatus.DONE
        assert ctx.state.observed is not None
        assert ctx.state.scorecard is None
        assert [verdict.target_id for verdict in ctx.state.observed_verdicts] == ["demo-one"]

    async def test_the_scorecard_blob_names_the_stage(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tree: Path
    ) -> None:
        """One cycle writes two scorecards, so the stage name has to be in the key."""
        blobs = MemoryBlobStore()
        ctx = make_context(settings, registry, targets, tree, blobs=blobs)
        outcome = await ObserveStage().run(ctx)
        assert outcome.blob_keys["scorecard"] == "scorecards/cy-1/observe.json"

    async def test_the_summary_counts_what_moved(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tree: Path
    ) -> None:
        before = Scorecard(
            cycle_id="cy-1",
            project_id="sodbreak",
            maturity=1,
            scores=[TargetScore(target_id="demo-one", level=1)],
        )
        state = CycleState(scorecard=before)
        ctx = make_context(settings, registry, targets, tree, state=state)
        outcome = await ObserveStage().run(ctx)
        assert " up, " in outcome.summary
        assert " down" in outcome.summary

    async def test_no_earlier_scorecard_leaves_the_comparison_out(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tree: Path
    ) -> None:
        """A cycle whose Improve stage skipped has nothing to compare against."""
        ctx = make_context(settings, registry, targets, tree)
        outcome = await ObserveStage().run(ctx)
        assert " up, " not in outcome.summary

    def test_the_movement_reports_the_level_change(self) -> None:
        before = Scorecard(
            cycle_id="cy-1",
            project_id="sodbreak",
            maturity=1,
            scores=[TargetScore(target_id="a", level=1), TargetScore(target_id="b", level=4)],
        )
        after = Scorecard(
            cycle_id="cy-1",
            project_id="sodbreak",
            maturity=1,
            scores=[TargetScore(target_id="a", level=3), TargetScore(target_id="b", level=2)],
        )
        assert ObserveStage.movement(before, after) == {"a": 2, "b": -2}

    def test_a_target_the_first_card_misses_is_absent(self) -> None:
        """That only happens when the maturity changed mid cycle, which the engine never does."""
        before = Scorecard(cycle_id="cy-1", project_id="sodbreak", maturity=1)
        after = Scorecard(
            cycle_id="cy-1",
            project_id="sodbreak",
            maturity=1,
            scores=[TargetScore(target_id="a", level=3)],
        )
        assert ObserveStage.movement(before, after) == {}


class TestThePlanStage:
    """Run the meta council, and record the plan it merged."""

    async def test_a_passing_cycle_with_no_issue_plans_nothing(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """Asking a council to invent work is how a loop writes churn."""
        ctx = make_context(settings, registry, targets, tmp_path)
        outcome = await PlanStage().run(ctx)
        assert outcome.status is StageStatus.SKIPPED
        assert "nothing to plan" in outcome.summary

    async def test_a_failing_target_gets_a_plan(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        state = CycleState(verdicts=[make_verdict("demo-one", level=1)])
        ctx = make_context(settings, registry, targets, tmp_path, state=state)
        outcome = await PlanStage().run(ctx)
        assert outcome.status is StageStatus.DONE
        assert ctx.state.plan is not None
        assert ctx.state.plan.cycle_id == "cy-1"

    async def test_a_work_item_alone_gets_a_plan(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A person asked for this work, so a passing scorecard does not cancel it."""
        item = WorkItem(key="SOD-412", summary="Add the central log sink")
        ctx = make_context(settings, registry, targets, tmp_path, work_item=item)
        outcome = await PlanStage().run(ctx)
        assert outcome.status is StageStatus.DONE

    async def test_the_summary_names_the_steps_and_the_president(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        state = CycleState(verdicts=[make_verdict("demo-one", level=1)])
        ctx = make_context(settings, registry, targets, tmp_path, state=state)
        outcome = await PlanStage().run(ctx)
        assert "steps advancing" in outcome.summary
        assert "president" in outcome.summary

    async def test_the_plan_and_the_transcript_reach_the_blob_store(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        blobs = MemoryBlobStore()
        state = CycleState(verdicts=[make_verdict("demo-one", level=1)])
        ctx = make_context(settings, registry, targets, tmp_path, state=state, blobs=blobs)
        outcome = await PlanStage().run(ctx)
        assert outcome.blob_keys["plan"] == "plans/cy-1/plan.json"
        assert outcome.blob_keys["transcript"] == "transcripts/cy-1/cy-1-meta.jsonl"
        assert blobs.get_text(outcome.blob_keys["transcript"]).endswith("\n")

    async def test_the_plan_reaches_the_record_store(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A resumed cycle reads the plan back from here, because the Act stage needs it."""
        records = MemoryRecordStore()
        state = CycleState(verdicts=[make_verdict("demo-one", level=1)])
        ctx = make_context(settings, registry, targets, tmp_path, state=state, records=records)
        await PlanStage().run(ctx)
        found = records.get(*plan_key("cy-1"))
        assert found is not None
        assert found.data["cycle_id"] == "cy-1"

    async def test_no_record_store_still_plans(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        state = CycleState(verdicts=[make_verdict("demo-one", level=1)])
        ctx = make_context(settings, registry, targets, tmp_path, state=state)
        assert (await PlanStage().run(ctx)).status is StageStatus.DONE

    def test_the_inputs_carry_the_active_targets(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        state = CycleState(verdicts=[make_verdict("demo-one", level=1)])
        ctx = make_context(settings, registry, targets, tmp_path, state=state)
        inputs = PlanStage().inputs(ctx)
        assert list(inputs.targets) == ["demo-one"]
        assert inputs.pass_level == settings.project.pass_level
        assert [verdict.target_id for verdict in inputs.failing()] == ["demo-one"]

    async def test_a_ticket_cycle_runs_on_a_fully_passing_scorecard(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A ticket is work by definition, so only a framework cycle may skip."""
        state = CycleState(verdicts=[make_verdict("demo-one", level=5)])
        item = WorkItem(key="SOD-412", summary="Add the central log sink")
        ctx = make_context(settings, registry, targets, tmp_path, state=state, work_item=item)
        outcome = await PlanStage().run(ctx)
        assert outcome.status is StageStatus.DONE

    async def test_an_untagged_ticket_cycle_allows_no_target(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The stage builds the gate, so the gate has to arrive with the inputs."""
        state = CycleState(verdicts=[make_verdict("demo-one", level=1)])
        item = WorkItem(key="SOD-412", summary="Add the central log sink")
        ctx = make_context(settings, registry, targets, tmp_path, state=state, work_item=item)
        assert PlanStage().inputs(ctx).allowed() == set()

    async def test_a_label_for_an_unknown_target_logs_one_line(
        self,
        settings: Settings,
        registry: ModelRegistry,
        targets: TargetRegistry,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A person who misspells a label gets a ticket cycle, and a line saying why."""
        state = CycleState(verdicts=[make_verdict("demo-one", level=1)])
        item = WorkItem(key="SOD-412", summary="Fix it", labels=["sbstandard:demo-absent"])
        ctx = make_context(settings, registry, targets, tmp_path, state=state, work_item=item)
        with caplog.at_level(logging.WARNING):
            outcome = await PlanStage().run(ctx)
        assert outcome.status is StageStatus.DONE
        assert "sbstandard label" in caplog.text


class TestTheActRequest:
    """The request names the work, and no capability and no model."""

    def test_the_request_carries_the_plan_and_the_tree(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        plan = make_plan()
        ctx = make_context(settings, registry, targets, tmp_path)
        request = ActStage().request(ctx, plan)
        assert request.cycle_id == "cy-1"
        assert request.root == tmp_path
        assert request.plan is plan
        assert request.step_ids == []

    def test_only_the_advanced_targets_reach_the_guidance(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A plan that advances one target does not need the whole library in its prompt."""
        ctx = make_context(settings, registry, targets, tmp_path)
        request = ActStage().request(ctx, make_plan(targets=["demo-one"]))
        assert "demo-one" in request.guidance

    def test_a_target_outside_the_library_leaves_the_guidance_empty(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        ctx = make_context(settings, registry, targets, tmp_path)
        request = ActStage().request(ctx, make_plan(targets=["invented"]))
        assert request.guidance == ""

    def test_the_work_item_key_and_the_branch_reach_the_request(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        item = WorkItem(key="SOD-412", summary="Add the sink")
        workspace = Workspace(path=tmp_path, branch="sodbreak/sod-412", name="SOD-412")
        ctx = make_context(
            settings, registry, targets, tmp_path, work_item=item, workspace=workspace
        )
        request = ActStage().request(ctx, make_plan())
        assert request.work_item_key == "SOD-412"
        assert request.branch == "sodbreak/sod-412"

    def test_the_run_id_changes_on_a_retry(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A retry writes its own transcript rather than over the first one."""
        budget = CycleBudget(settings=settings.budget, act_runs=1)
        ctx = make_context(settings, registry, targets, tmp_path, budget=budget)
        assert ActStage().request(ctx, make_plan()).run_id() == "cy-1-act-r1"


class TestTheActStage:
    """Carry out the plan, then commit, push, and open the pull request."""

    async def test_a_plan_with_no_step_skips(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        state = CycleState(plan=Plan(cycle_id="cy-1"))
        ctx = make_context(settings, registry, targets, tmp_path, state=state)
        outcome = await ActStage().run(ctx)
        assert outcome.status is StageStatus.SKIPPED
        assert "nothing to do" in outcome.summary

    async def test_no_plan_at_all_skips(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        ctx = make_context(settings, registry, targets, tmp_path)
        assert (await ActStage().run(ctx)).status is StageStatus.SKIPPED

    async def test_no_executor_skips(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A scoring only run is a legitimate cycle, so this is a skip and not a failure."""
        state = CycleState(plan=make_plan())
        ctx = make_context(settings, registry, targets, tmp_path, state=state)
        outcome = await ActStage().run(ctx)
        assert outcome.status is StageStatus.SKIPPED
        assert "no executor" in outcome.summary

    async def test_a_run_with_no_git_still_records_its_work(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        executor = FakeExecutor()
        state = CycleState(plan=make_plan())
        ctx = make_context(settings, registry, targets, tmp_path, state=state, executor=executor)
        outcome = await ActStage().run(ctx)
        assert outcome.status is StageStatus.DONE
        assert ctx.state.act is not None
        assert len(executor.requests) == 1

    async def test_the_act_run_counts_against_the_retry_ceiling(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """``max_act_runs`` bounds the retries, so the stage counts the run itself."""
        state = CycleState(plan=make_plan())
        ctx = make_context(
            settings, registry, targets, tmp_path, state=state, executor=FakeExecutor()
        )
        await ActStage().run(ctx)
        assert ctx.budget.act_runs == 1

    async def test_the_retry_ceiling_fails_the_stage(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        budget = CycleBudget(settings=settings.budget, act_runs=settings.budget.max_act_runs)
        state = CycleState(plan=make_plan())
        ctx = make_context(
            settings,
            registry,
            targets,
            tmp_path,
            state=state,
            budget=budget,
            executor=FakeExecutor(),
        )
        outcome = await ActStage().run(ctx)
        assert outcome.status is StageStatus.FAILED
        assert "max_act_runs" in outcome.summary

    async def test_a_spent_cycle_fails_the_stage(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A stopped cycle is a budget working, so the reason lands on the record."""
        budget = CycleBudget(
            settings=settings.budget,
            spent=Usage(usd=settings.budget.max_cycle_usd + 1.0),
        )
        state = CycleState(plan=make_plan())
        ctx = make_context(
            settings,
            registry,
            targets,
            tmp_path,
            state=state,
            budget=budget,
            executor=FakeExecutor(),
        )
        outcome = await ActStage().run(ctx)
        assert outcome.status is StageStatus.FAILED
        assert "max_cycle_usd" in outcome.summary

    async def test_an_executor_that_raises_fails_the_stage(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        executor = FakeExecutor(raises=ActError("the sandbox is not running"))
        state = CycleState(plan=make_plan())
        ctx = make_context(settings, registry, targets, tmp_path, state=state, executor=executor)
        outcome = await ActStage().run(ctx)
        assert outcome.status is StageStatus.FAILED
        assert "the sandbox is not running" in outcome.summary

    async def test_an_executor_error_fails_the_stage(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        executor = FakeExecutor(make_result(error="the model stopped on a tool error"))
        state = CycleState(plan=make_plan())
        ctx = make_context(settings, registry, targets, tmp_path, state=state, executor=executor)
        outcome = await ActStage().run(ctx)
        assert outcome.status is StageStatus.FAILED
        assert outcome.error == "the model stopped on a tool error"

    async def test_a_failed_step_fails_the_stage(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        executor = FakeExecutor(make_result(status=ActStepStatus.FAILED))
        state = CycleState(plan=make_plan())
        ctx = make_context(settings, registry, targets, tmp_path, state=state, executor=executor)
        outcome = await ActStage().run(ctx)
        assert outcome.status is StageStatus.FAILED
        assert outcome.error == "a plan step failed"

    async def test_the_transcript_reaches_the_blob_store(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        blobs = MemoryBlobStore()
        state = CycleState(plan=make_plan())
        ctx = make_context(
            settings,
            registry,
            targets,
            tmp_path,
            state=state,
            blobs=blobs,
            executor=FakeExecutor(),
        )
        outcome = await ActStage().run(ctx)
        assert outcome.blob_keys["transcript"] == "transcripts/cy-1/cy-1-act-r1.jsonl"
        assert blobs.get_text(outcome.blob_keys["transcript"]).endswith("\n")


class TestABlockedActStage:
    """An approval request waits on a person, so it is neither a success nor a failure."""

    def question(self) -> ActQuestion:
        """Build one approval request.

        :returns: The question.
        """
        return ActQuestion(
            tool_call_id="call-1",
            tool_name="shell",
            text="run git push?",
            arguments={"command": "git push"},
        )

    async def test_the_record_says_running(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """Only a RUNNING record makes a resumed cycle return to Act."""
        executor = FakeExecutor(make_result(questions=[self.question()]))
        state = CycleState(plan=make_plan())
        ctx = make_context(settings, registry, targets, tmp_path, state=state, executor=executor)
        outcome = await ActStage().run(ctx)
        assert outcome.status is StageStatus.RUNNING
        assert outcome.blocked is True
        assert outcome.error is None

    async def test_each_request_becomes_a_question(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        feedback = FakeFeedback()
        item = WorkItem(key="SOD-412", summary="Add the sink")
        executor = FakeExecutor(make_result(questions=[self.question()]))
        state = CycleState(plan=make_plan())
        ctx = make_context(
            settings,
            registry,
            targets,
            tmp_path,
            state=state,
            executor=executor,
            feedback=feedback,
            work_item=item,
        )
        await ActStage().run(ctx)
        assert len(feedback.asked) == 1
        assert feedback.asked[0]["issue_key"] == "SOD-412"
        assert feedback.asked[0]["kind"] is QuestionKind.APPROVAL
        assert feedback.asked[0]["options"] == ["approve", "deny"]
        assert feedback.asked[0]["cycle_id"] == "cy-1"

    async def test_the_question_carries_the_tool_call_id(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """Without the id an answer cannot resume the run it came from."""
        feedback = FakeFeedback()
        item = WorkItem(key="SOD-412", summary="Add the sink")
        executor = FakeExecutor(make_result(questions=[self.question()]))
        state = CycleState(plan=make_plan())
        ctx = make_context(
            settings,
            registry,
            targets,
            tmp_path,
            state=state,
            executor=executor,
            feedback=feedback,
            work_item=item,
        )
        await ActStage().run(ctx)
        assert feedback.asked[0]["tool_call_id"] == "call-1"

    async def test_no_channel_still_blocks_the_cycle(
        self,
        settings: Settings,
        registry: ModelRegistry,
        targets: TargetRegistry,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A scheduled cycle has no issue to comment on, and it must not raise."""
        executor = FakeExecutor(make_result(questions=[self.question()]))
        state = CycleState(plan=make_plan())
        ctx = make_context(settings, registry, targets, tmp_path, state=state, executor=executor)
        with caplog.at_level("WARNING"):
            outcome = await ActStage().run(ctx)
        assert outcome.blocked is True
        assert "no question channel" in caplog.text

    async def test_a_blocked_run_commits_nothing(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The work is half done, so a commit would hide that from a reviewer."""
        git = FakeGit(Commit(sha="a" * 40, subject="feat(demo-one): work"))
        executor = FakeExecutor(make_result(questions=[self.question()]))
        workspace = Workspace(path=tmp_path, branch="sodbreak/cy-1", name="cy-1")
        state = CycleState(plan=make_plan())
        ctx = make_context(
            settings,
            registry,
            targets,
            tmp_path,
            state=state,
            executor=executor,
            git=git,
            workspace=workspace,
        )
        await ActStage().run(ctx)
        assert git.messages == []


class TestTheApprovalResume:
    """An answered approval resumes the run it came from, rather than starting a new one.

    Without this the agent runs from zero, repeats its own work, and asks the same approval
    again. Only ``max_act_runs`` then stops the loop.
    """

    def context(
        self,
        settings: Settings,
        registry: ModelRegistry,
        targets: TargetRegistry,
        root: Path,
        questions: list[Question],
        **overrides: Any,
    ) -> StageContext:
        """Build a context whose question channel already holds answers.

        :param settings: The resolved settings.
        :param registry: The role to model mapping.
        :param targets: The target library.
        :param root: The tree the stage reads.
        :param questions: The questions the channel holds.
        :param overrides: Anything a test replaces.
        :returns: The context.
        """
        options: dict[str, Any] = {
            "feedback": FakeFeedback(questions),
            "work_item": WorkItem(key="SOD-412", summary="Add the sink"),
            "state": CycleState(plan=make_plan()),
        }
        options.update(overrides)
        return make_context(settings, registry, targets, root, **options)

    def test_an_answered_approval_becomes_an_approval(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        ctx = self.context(settings, registry, targets, tmp_path, [make_question()])
        results = ActStage().approvals(ctx)
        assert results is not None
        assert isinstance(results.approvals["call-1"], ToolApproved)

    def test_a_refusal_becomes_a_denial_carrying_the_reason(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The agent reads the message, so the reason has to reach it."""
        question = make_question(answer=DENY_ANSWER)
        ctx = self.context(settings, registry, targets, tmp_path, [question])
        results = ActStage().approvals(ctx)
        assert results is not None
        denial = results.approvals["call-1"]
        assert isinstance(denial, ToolDenied)
        assert DENY_ANSWER in denial.message

    def test_an_answer_the_options_do_not_offer_denies(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """Only the approve answer approves. Everything else is a refusal."""
        question = make_question(answer="not now")
        ctx = self.context(settings, registry, targets, tmp_path, [question])
        results = ActStage().approvals(ctx)
        assert results is not None
        assert isinstance(results.approvals["call-1"], ToolDenied)

    def test_a_mixed_case_answer_still_approves(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A Jira comment arrives as a person typed it."""
        question = make_question(answer=" Approve ")
        ctx = self.context(settings, registry, targets, tmp_path, [question])
        results = ActStage().approvals(ctx)
        assert results is not None
        assert isinstance(results.approvals["call-1"], ToolApproved)

    @pytest.mark.parametrize(
        "question",
        [
            pytest.param(make_question(tool_call_id=None), id="no tool call id"),
            pytest.param(make_question(status=QuestionStatus.OPEN, answer=None), id="still open"),
            pytest.param(make_question(cycle_id="cy-9"), id="another cycle"),
            pytest.param(make_question(kind=QuestionKind.CLARIFICATION), id="not an approval"),
        ],
    )
    def test_a_question_that_cannot_resume_is_skipped(
        self,
        settings: Settings,
        registry: ModelRegistry,
        targets: TargetRegistry,
        tmp_path: Path,
        question: Question,
    ) -> None:
        """An old cycle holds a question with no id, and a sibling cycle holds its own."""
        ctx = self.context(settings, registry, targets, tmp_path, [question])
        assert ActStage().approvals(ctx) is None

    def test_one_usable_answer_survives_three_unusable_ones(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        held = [
            make_question(question_id="q-1", tool_call_id=None),
            make_question(question_id="q-2", status=QuestionStatus.OPEN, answer=None),
            make_question(question_id="q-3", cycle_id="cy-9", tool_call_id="call-9"),
            make_question(question_id="q-4", tool_call_id="call-4"),
        ]
        ctx = self.context(settings, registry, targets, tmp_path, held)
        results = ActStage().approvals(ctx)
        assert results is not None
        assert list(results.approvals) == ["call-4"]

    def test_no_question_channel_resumes_from_nothing(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A scheduled cycle has no issue, so it has no stored answer either."""
        ctx = self.context(settings, registry, targets, tmp_path, [], feedback=None)
        assert ActStage().approvals(ctx) is None

    def test_no_work_item_resumes_from_nothing(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        ctx = self.context(settings, registry, targets, tmp_path, [make_question()], work_item=None)
        assert ActStage().approvals(ctx) is None

    async def test_the_request_carries_the_answers(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The whole point is that the executor sees them."""
        executor = FakeExecutor()
        ctx = self.context(
            settings, registry, targets, tmp_path, [make_question()], executor=executor
        )
        await ActStage().run(ctx)
        results = executor.requests[0].deferred_tool_results
        assert results is not None
        assert isinstance(results.approvals["call-1"], ToolApproved)


class TestAConversationalActRun:
    """A turn a person asked for is not a retry, so two rules read it apart from one."""

    def context(
        self,
        settings: Settings,
        registry: ModelRegistry,
        targets: TargetRegistry,
        root: Path,
        **overrides: Any,
    ) -> StageContext:
        """Build a context for one turn, with a blob store to write a transcript to.

        :param settings: The resolved settings.
        :param registry: The role to model mapping.
        :param targets: The target library.
        :param root: The tree the stage reads.
        :param overrides: Anything a test replaces.
        :returns: The context.
        """
        options: dict[str, Any] = {
            "state": CycleState(plan=make_plan()),
            "executor": FakeExecutor(),
            "blobs": MemoryBlobStore(),
            "turn": 1,
            "instruction": "fix the lint error",
        }
        options.update(overrides)
        return make_context(settings, registry, targets, root, **options)

    async def test_the_turn_labels_its_own_transcript(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A shared label would replace the Act transcript with the turn's one."""
        ctx = self.context(settings, registry, targets, tmp_path)
        outcome = await ActStage().run(ctx)
        assert list(outcome.blob_keys) == [f"{CONTINUE_LABEL}1"]

    async def test_an_ordinary_run_keeps_the_plain_label(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        ctx = self.context(settings, registry, targets, tmp_path, turn=0, instruction="")
        outcome = await ActStage().run(ctx)
        assert list(outcome.blob_keys) == ["transcript"]

    async def test_the_instruction_reaches_the_request(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The history carries the plan, so the instruction replaces the built prompt."""
        executor = FakeExecutor()
        ctx = self.context(settings, registry, targets, tmp_path, executor=executor)
        await ActStage().run(ctx)
        assert executor.requests[0].instruction == "fix the lint error"
        assert executor.requests[0].turn == 1

    async def test_the_turn_spends_no_retry(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """``max_act_runs`` bounds an autonomous loop, and a person is not a loop."""
        budget = CycleBudget(settings=settings.budget, act_runs=settings.budget.max_act_runs)
        ctx = self.context(settings, registry, targets, tmp_path, budget=budget)
        outcome = await ActStage().run(ctx)
        assert outcome.status is StageStatus.DONE
        assert budget.act_runs == settings.budget.max_act_runs

    async def test_an_ordinary_run_still_spends_one(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        budget = CycleBudget(settings=settings.budget, act_runs=settings.budget.max_act_runs)
        ctx = self.context(
            settings, registry, targets, tmp_path, turn=0, instruction="", budget=budget
        )
        outcome = await ActStage().run(ctx)
        assert outcome.status is StageStatus.FAILED
        assert "max_act_runs" in (outcome.error or "")

    async def test_a_spent_cycle_still_refuses_a_turn(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The dollar ceiling holds whoever asked for the run."""
        budget = CycleBudget(settings=settings.budget)
        budget.record(Usage(usd=settings.budget.max_cycle_usd))
        ctx = self.context(settings, registry, targets, tmp_path, budget=budget)
        outcome = await ActStage().run(ctx)
        assert outcome.status is StageStatus.FAILED
        assert "max_cycle_usd" in (outcome.error or "")

    async def test_the_saved_conversation_reaches_the_request(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The turn continues what the last Act run saved, or it starts from zero."""
        executor = FakeExecutor()
        cycle = Cycle(id="cy-1", project_id="sodbreak", maturity=1)
        cycle.stages.append(
            StageRecord(cycle_id="cy-1", index=0, stage=Stage.ACT, conversation_id="conv-1")
        )
        ctx = self.context(settings, registry, targets, tmp_path, executor=executor, cycle=cycle)
        await ActStage().run(ctx)
        assert executor.requests[0].conversation_id == "conv-1"

    async def test_the_outcome_carries_the_saved_conversation(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A further turn reads the record, so the record has to hold the id."""
        result = make_result()
        result.conversation_id = "conv-2"
        ctx = self.context(settings, registry, targets, tmp_path, executor=FakeExecutor(result))
        outcome = await ActStage().run(ctx)
        assert outcome.conversation_id == "conv-2"


class TestTheTurnNumber:
    """A turn counts the records rather than a counter, so a restart cannot lose count."""

    def record(self, index: int, *, label: str) -> StageRecord:
        """Build one Act record under one transcript label.

        :param index: Its position in the cycle.
        :param label: What the transcript is labeled with.
        :returns: The record.
        """
        return StageRecord(
            cycle_id="cy-1",
            index=index,
            stage=Stage.ACT,
            blob_keys={label: f"transcripts/cy-1/{index}.jsonl"},
        )

    def test_a_cycle_with_no_turn_starts_at_one(self) -> None:
        cycle = Cycle(id="cy-1", project_id="sodbreak", maturity=1)
        assert next_turn(cycle) == 1

    def test_an_ordinary_act_run_is_not_a_turn(self) -> None:
        cycle = Cycle(id="cy-1", project_id="sodbreak", maturity=1)
        cycle.stages.append(self.record(0, label="transcript"))
        assert next_turn(cycle) == 1

    def test_each_turn_raises_the_number(self) -> None:
        cycle = Cycle(id="cy-1", project_id="sodbreak", maturity=1)
        cycle.stages.append(self.record(0, label="transcript"))
        cycle.stages.append(self.record(1, label=f"{CONTINUE_LABEL}1"))
        assert next_turn(cycle) == 2
        cycle.stages.append(self.record(2, label=f"{CONTINUE_LABEL}2"))
        assert next_turn(cycle) == 3


class TestTheActDelivery:
    """The agent writes files and stops. Everything after that happens in platform code."""

    def workspace(self, path: Path) -> Workspace:
        """Build a workspace on a work branch.

        :param path: The working tree root.
        :returns: The workspace.
        """
        return Workspace(path=path, branch="sodbreak/cy-1", name="cy-1")

    def commit(self) -> Commit:
        """Build the commit the fake manager returns.

        :returns: The commit.
        """
        return Commit(sha="abc1234def5678", subject="feat(demo-one): do the 1 thing")

    async def run(
        self,
        settings: Settings,
        registry: ModelRegistry,
        targets: TargetRegistry,
        path: Path,
        **overrides: Any,
    ) -> tuple[StageOutcome, StageContext]:
        """Run the Act stage over the fakes.

        :param settings: The resolved settings.
        :param registry: The role to model mapping.
        :param targets: The target library.
        :param path: The working tree root.
        :param overrides: Anything a test replaces.
        :returns: The outcome and the context.
        """
        options: dict[str, Any] = {
            "state": CycleState(plan=make_plan()),
            "executor": FakeExecutor(),
            "workspace": self.workspace(path),
        }
        options.update(overrides)
        ctx = make_context(settings, registry, targets, path, **options)
        return await ActStage().run(ctx), ctx

    async def test_the_commit_message_carries_the_three_trailers(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The trailers are guaranteed rather than requested. That is the whole point."""
        git = FakeGit(self.commit())
        item = WorkItem(key="SOD-412", summary="Add the central log sink")
        await self.run(settings, registry, targets, tmp_path, git=git, work_item=item)
        message = git.messages[0]
        assert message.startswith("feat(demo-one): Add the central log sink")
        assert "Advances: demo-one" in message
        assert "Plan-Step: step-1" in message
        assert "Jira: SOD-412" in message

    async def test_the_commit_credits_both_models(
        self, settings: Settings, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A plan and a run from two models credit both, in the order the stages ran."""
        git = FakeGit(self.commit())
        registry = ModelRegistry(models={"actor": "fireworks:deepseek-v3"})
        plan = make_plan()
        plan.president_model = "anthropic:claude-opus-5-5"
        await self.run(settings, registry, targets, tmp_path, git=git, state=CycleState(plan=plan))
        assert git.messages[0].endswith(
            "Co-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\n"
            "Co-authored-by: deepseek-v3 <noreply@fireworks.ai>"
        )

    async def test_one_model_in_both_stages_is_credited_once(
        self, settings: Settings, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The request asked for a separate line only when the models differ."""
        git = FakeGit(self.commit())
        registry = ModelRegistry(models={"actor": "anthropic:claude-opus-5-5"})
        plan = make_plan()
        plan.president_model = "anthropic:claude-opus-5-5"
        await self.run(settings, registry, targets, tmp_path, git=git, state=CycleState(plan=plan))
        assert git.messages[0].count("Co-authored-by:") == 1

    async def test_a_repair_pass_earns_its_own_credit(
        self, settings: Settings, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A repair pass that cleared the gate wrote part of what commits."""
        git = FakeGit(self.commit())
        registry = ModelRegistry(models={"actor": "fireworks:deepseek-v3"})
        plan = make_plan()
        plan.president_model = "anthropic:claude-opus-5-5"
        await self.run(
            settings,
            registry,
            targets,
            tmp_path,
            git=git,
            state=CycleState(plan=plan),
            executor=FakeExecutor(make_result(repair_model="anthropic:claude-sonnet-5")),
        )
        assert git.messages[0].endswith(
            "Co-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\n"
            "Co-authored-by: deepseek-v3 <noreply@fireworks.ai>\n"
            "Co-authored-by: Claude Sonnet 5 <noreply@anthropic.com>"
        )

    async def test_no_repair_pass_credits_no_repairer(
        self, settings: Settings, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """An empty model string credits nobody, so no commit claims work nobody did."""
        git = FakeGit(self.commit())
        registry = ModelRegistry(models={"actor": "fireworks:deepseek-v3"})
        plan = make_plan()
        plan.president_model = "anthropic:claude-opus-5-5"
        await self.run(settings, registry, targets, tmp_path, git=git, state=CycleState(plan=plan))
        assert git.messages[0].count("Co-authored-by:") == 2

    async def test_a_repairer_that_also_acted_is_credited_once(
        self, settings: Settings, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The fallback runs the pass on the actor model, which is the common case."""
        git = FakeGit(self.commit())
        registry = ModelRegistry(models={"actor": "fireworks:deepseek-v3"})
        plan = make_plan()
        plan.president_model = "anthropic:claude-opus-5-5"
        await self.run(
            settings,
            registry,
            targets,
            tmp_path,
            git=git,
            state=CycleState(plan=plan),
            executor=FakeExecutor(make_result(repair_model="fireworks:deepseek-v3")),
        )
        assert git.messages[0].count("Co-authored-by:") == 2

    async def test_a_test_run_credits_nobody(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """``TestModel`` writes no code, so a credit would be a false claim."""
        git = FakeGit(self.commit())
        await self.run(settings, registry, targets, tmp_path, git=git)
        assert "Co-authored-by:" not in git.messages[0]

    async def test_an_unreachable_actor_role_still_commits(
        self, settings: Settings, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A credit line must never be the reason a finished run loses its commit."""
        git = FakeGit(self.commit())
        plan = make_plan()
        plan.president_model = "anthropic:claude-opus-5-5"
        await self.run(
            settings,
            ModelRegistry(),
            targets,
            tmp_path,
            git=git,
            state=CycleState(plan=plan),
        )
        assert git.messages[0].count("Co-authored-by:") == 1

    async def test_only_a_succeeded_step_reaches_the_trailer(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A trailer naming a step nobody finished would make the audit trail lie."""
        git = FakeGit(self.commit())
        executor = FakeExecutor(make_result(status=ActStepStatus.SKIPPED))
        await self.run(settings, registry, targets, tmp_path, git=git, executor=executor)
        assert "Plan-Step:" not in git.messages[0]

    async def test_the_commit_sha_reaches_the_state_and_the_summary(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        outcome, ctx = await self.run(
            settings, registry, targets, tmp_path, git=FakeGit(self.commit())
        )
        assert ctx.state.commit_sha == "abc1234def5678"
        assert "commit abc1234" in outcome.summary

    async def test_the_diff_reaches_the_blob_store(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        blobs = MemoryBlobStore()
        outcome, _ = await self.run(
            settings, registry, targets, tmp_path, git=FakeGit(self.commit()), blobs=blobs
        )
        assert outcome.blob_keys["diff"] == "diffs/cy-1/act.patch"
        assert blobs.get_text(outcome.blob_keys["diff"]).startswith("diff --git")

    async def test_a_run_that_changed_nothing_commits_nothing(
        self,
        settings: Settings,
        registry: ModelRegistry,
        targets: TargetRegistry,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """An Act run that changed nothing is a result the Observe stage judges."""
        git = FakeGit(None)
        with caplog.at_level("INFO"):
            outcome, ctx = await self.run(settings, registry, targets, tmp_path, git=git)
        assert outcome.status is StageStatus.DONE
        assert "diff" not in outcome.blob_keys
        assert ctx.state.commit_sha == ""
        assert git.pushed == []
        assert "changed no file" in caplog.text

    async def test_a_dry_run_pushes_nothing_and_opens_nothing(
        self,
        settings: Settings,
        registry: ModelRegistry,
        targets: TargetRegistry,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        git = FakeGit(self.commit())
        forge = FakeForge()
        cycle = Cycle(id="cy-1", project_id="sodbreak", maturity=1, dry_run=True)
        with caplog.at_level("INFO"):
            _, ctx = await self.run(
                settings, registry, targets, tmp_path, git=git, forge=forge, cycle=cycle
            )
        assert git.pushed == []
        assert forge.requests == []
        assert ctx.state.pull_request_url == ""
        assert "the branch stays local" in caplog.text

    async def test_a_real_run_pushes_and_opens_a_pull_request(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The push runs here rather than in the agent's shell, so the gate is real."""
        git = FakeGit(self.commit())
        forge = FakeForge()
        outcome, ctx = await self.run(settings, registry, targets, tmp_path, git=git, forge=forge)
        assert git.pushed == ["sodbreak/cy-1"]
        assert ctx.state.pull_request_url == "https://forge.invalid/pull/7"
        assert "https://forge.invalid/pull/7" in outcome.summary

    async def test_an_ordinary_cycle_pushes_with_no_force(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """A force rewrites what origin holds, so a cycle has to earn it."""
        git = FakeGit(self.commit())
        await self.run(settings, registry, targets, tmp_path, git=git, forge=FakeForge())
        assert git.forced == [False]

    async def test_a_discarded_branch_pushes_with_a_lease(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The branch now sits behind origin, so an ordinary push would be refused."""
        git = FakeGit(self.commit())
        await self.run(
            settings, registry, targets, tmp_path, git=git, forge=FakeForge(), force_push=True
        )
        assert git.forced == [True]

    async def test_the_pull_request_targets_the_default_branch(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        forge = FakeForge()
        await self.run(
            settings, registry, targets, tmp_path, git=FakeGit(self.commit()), forge=forge
        )
        request = forge.requests[0]
        assert request.source_branch == "sodbreak/cy-1"
        assert request.target_branch == settings.forge.default_branch
        assert request.draft is settings.forge.draft_pull_requests

    async def test_a_draft_setting_reaches_the_forge(
        self, registry: ModelRegistry, targets: TargetRegistry, no_config_file: Path
    ) -> None:
        """A draft keeps a reviewer from reading work the agent has not finished."""
        drafting = load_settings(None, council=SHAPES, forge={"draft_pull_requests": True})
        forge = FakeForge()
        await self.run(
            drafting, registry, targets, no_config_file, git=FakeGit(self.commit()), forge=forge
        )
        assert forge.requests[0].draft is True

    async def test_no_forge_pushes_but_opens_nothing(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        git = FakeGit(self.commit())
        _, ctx = await self.run(settings, registry, targets, tmp_path, git=git)
        assert git.pushed == ["sodbreak/cy-1"]
        assert ctx.state.pull_request_url == ""

    async def test_a_git_failure_fails_the_stage(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        git = FakeGit(raises=GitError("git refused the commit"))
        outcome, _ = await self.run(settings, registry, targets, tmp_path, git=git)
        assert outcome.status is StageStatus.FAILED
        assert "git refused the commit" in outcome.summary
        assert "did not reach the forge" in outcome.summary

    async def test_a_forge_failure_fails_the_stage(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """The change is committed and pushed, so the record has to say what is missing."""
        forge = FakeForge(raises=ForgeError("the forge returned 403"))
        outcome, _ = await self.run(
            settings, registry, targets, tmp_path, git=FakeGit(self.commit()), forge=forge
        )
        assert outcome.status is StageStatus.FAILED
        assert outcome.error == "the forge returned 403"

    async def test_a_workspace_with_no_manager_delivers_nothing(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        outcome, ctx = await self.run(settings, registry, targets, tmp_path, workspace=None)
        assert outcome.status is StageStatus.DONE
        assert ctx.state.commit_sha == ""


class TestThePullRequestBody:
    """A reviewer judges the change against the policy that asked for it."""

    def body(
        self,
        settings: Settings,
        registry: ModelRegistry,
        targets: TargetRegistry,
        path: Path,
        state: CycleState,
    ) -> str:
        """Render the description.

        :param settings: The resolved settings.
        :param registry: The role to model mapping.
        :param targets: The target library.
        :param path: The working tree root.
        :param state: What the stages handed each other.
        :returns: The markdown body.
        """
        ctx = make_context(settings, registry, targets, path, state=state)
        plan = state.plan if state.plan is not None else make_plan()
        return ActStage().pull_request_body(ctx, plan)

    def test_the_body_names_the_cycle_and_every_step(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        plan = make_plan(steps=2)
        text = self.body(settings, registry, targets, tmp_path, CycleState(plan=plan))
        assert "cycle `cy-1`" in text
        assert "`step-1` Do the 1 thing (advances demo-one)" in text
        assert "`step-2`" in text

    def test_a_step_with_no_target_names_none(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        plan = make_plan(targets=[])
        text = self.body(settings, registry, targets, tmp_path, CycleState(plan=plan))
        assert "(advances" not in text

    def test_the_improve_scorecard_reaches_the_body(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        card = Scorecard(
            cycle_id="cy-1",
            project_id="sodbreak",
            maturity=1,
            scores=[TargetScore(target_id="demo-one", level=2)],
        )
        state = CycleState(plan=make_plan(), scorecard=card)
        text = self.body(settings, registry, targets, tmp_path, state)
        assert "## Before this change" in text
        assert "0 of 1 active targets passed at level 4" in text

    def test_no_scorecard_leaves_the_section_out(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        text = self.body(settings, registry, targets, tmp_path, CycleState(plan=make_plan()))
        assert "## Before this change" not in text

    def test_the_body_says_a_person_reviews_it(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        """Sodbreak merges nothing, and the description says so where a reviewer reads it."""
        text = self.body(settings, registry, targets, tmp_path, CycleState(plan=make_plan()))
        assert text.rstrip().endswith("A person reviews this. sodbreak merges nothing.")

    def test_a_plan_with_no_rationale_still_renders(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        plan = Plan(cycle_id="cy-1", steps=[PlanStep(id="step-1", intent="Tidy the docs")])
        text = self.body(settings, registry, targets, tmp_path, CycleState(plan=plan))
        assert "## The plan" in text

    async def test_no_forge_returns_no_url(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        ctx = make_context(settings, registry, targets, tmp_path)
        assert await ActStage().pull_request_url(ctx, make_plan(), "feat: a change") == ""


class TestTheRunnerTable:
    """The engine reads a table rather than a chain of ifs."""

    @pytest.mark.parametrize(
        ("stage", "expected"),
        [
            (Stage.IMPROVE, ImproveStage),
            (Stage.PLAN, PlanStage),
            (Stage.ACT, ActStage),
            (Stage.OBSERVE, ObserveStage),
        ],
    )
    def test_every_stage_has_a_runner(self, stage: Stage, expected: type) -> None:
        runner = runner_for(stage)
        assert isinstance(runner, expected)
        assert runner.stage is stage

    def test_a_runner_holds_no_state(self) -> None:
        """A fresh runner per stage costs nothing, so the engine never reuses one."""
        assert runner_for(Stage.ACT) is not runner_for(Stage.ACT)

    def test_the_base_scoring_stage_defaults_to_improve(self) -> None:
        assert ScoringStage.stage is Stage.IMPROVE


class TestTheRejectionHistory:
    """Both stages read what a person rejected, from the store the cycle runs over."""

    @staticmethod
    def seeded() -> tuple[MemoryRecordStore, WorkItem]:
        import datetime as dt

        from sodbreak.loop.rejections import rejection_record
        from sodbreak.models.project import Rejection

        records = MemoryRecordStore()
        records.put(
            rejection_record(
                Rejection(
                    issue_key="SOD-412",
                    cycle_id="cy-0",
                    note="the parser was rewritten for nothing",
                    by="you@example.com",
                    at=dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.UTC),
                )
            )
        )
        return records, WorkItem(key="SOD-412", summary="Add the central log sink")

    def test_the_plan_inputs_carry_the_rejections(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        records, item = self.seeded()
        ctx = make_context(settings, registry, targets, tmp_path, records=records, work_item=item)
        found = PlanStage().inputs(ctx).rejections
        assert [one.cycle_id for one in found] == ["cy-0"]

    def test_the_act_request_carries_the_history(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        records, item = self.seeded()
        ctx = make_context(settings, registry, targets, tmp_path, records=records, work_item=item)
        request = ActStage().request(ctx, make_plan())
        assert "the parser was rewritten for nothing" in request.history

    def test_no_store_and_no_issue_carry_nothing(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        ctx = make_context(settings, registry, targets, tmp_path)
        assert PlanStage().inputs(ctx).rejections == []
        assert ActStage().request(ctx, make_plan()).history == ""


class TestTheBranchBrief:
    """Every plan reads what the branch already holds, when it holds anything."""

    def test_a_first_cycle_carries_no_brief(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        item = WorkItem(key="SOD-412", summary="Add the central log sink")
        ctx = make_context(
            settings, registry, targets, tmp_path, records=MemoryRecordStore(), work_item=item
        )
        assert PlanStage().inputs(ctx).brief is None

    def test_an_earlier_act_run_reaches_the_plan_inputs(
        self, settings: Settings, registry: ModelRegistry, targets: TargetRegistry, tmp_path: Path
    ) -> None:
        from sodbreak.storage.keys import stage_key

        records = MemoryRecordStore()
        record = StageRecord(
            cycle_id="cy-0",
            index=2,
            stage=Stage.ACT,
            status=StageStatus.FAILED,
            summary="1/7 steps",
            error="a plan step failed",
        )
        pk, sk = stage_key("cy-0", 2, "act")
        records.put(
            Record(pk=pk, sk=sk, kind=RecordKind.STAGE, data=record.model_dump(mode="json"))
        )
        item = WorkItem(key="SOD-412", summary="Add the central log sink", cycle_ids=["cy-0"])
        ctx = make_context(settings, registry, targets, tmp_path, records=records, work_item=item)
        brief = PlanStage().inputs(ctx).brief
        assert brief is not None
        assert [run.cycle_id for run in brief.runs] == ["cy-0"]
        assert brief.runs[0].error == "a plan step failed"
