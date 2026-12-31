"""What each of the four stages does.

A stage reads a :class:`StageContext`, does its work, and returns a :class:`StageOutcome`.
It writes no cycle record and it decides no ordering. :mod:`sodbreak.loop.engine` owns both.
So a test can run one stage alone, and the engine holds one state machine rather than four.

Five design choices in here are worth stating, because each one answers a question a reader
will have.

Improve and Observe share one class
    Both score the project against the active targets. The only differences are the stage
    name and the comparison Observe adds at the end. So :class:`ScoringStage` holds the
    work and the two subclasses hold the difference.

Observe scores under its own cycle id
    A council id is built from the cycle id and the target id. Improve and Observe would
    collide on both, and the second run would write over the first council's ballots and
    transcript. So Observe appends :data:`OBSERVE_SUFFIX`, and the two runs keep separate
    records and separate blobs.

A blocked Act stage records ``RUNNING``, not ``DONE`` and not ``FAILED``
    An approval request is neither a success nor a failure. It waits on a person.
    :meth:`~sodbreak.models.cycle.Cycle.next_stage` counts only ``DONE`` and ``SKIPPED`` as
    finished, so a ``RUNNING`` Act record makes a resumed cycle return to Act. That is the
    behavior the question queue needs.

A stage reports its cost, and charges nothing
    :class:`~sodbreak.loop.engine.CycleEngine` charges the budget once per stage, from the
    usage on the outcome. So nothing is counted twice, and a stage that runs alone in a
    test spends nothing. The Act stage still calls
    :meth:`~sodbreak.loop.budget.CycleBudget.start_act_run`, because ``max_act_runs``
    bounds the retries rather than the spend.

The Act stage commits, and the agent does not
    The agent leaves its change uncommitted.
    :func:`~sodbreak.forges.workspace.commit_message` builds the subject and the
    trailers, and :meth:`~sodbreak.forges.workspace.WorkspaceManager.commit` writes them.
    So the ``Advances``, ``Plan-Step``, ``Jira``, and ``Co-authored-by`` trailers are
    guaranteed rather than requested. The audit trail then joins a diff to a plan step, to
    a target, and to the models that wrote it. See :mod:`sodbreak.llm.authors`.

:var OBSERVE_SUFFIX: What Observe appends to the cycle id to keep its councils apart.
:var SUBJECT_WIDTH: How long a generated commit subject may be.
:var COMMIT_TYPE: The conventional commit type platform code writes.
:var APPROVE_ANSWER: The answer that lets an approval through.
:var DENY_ANSWER: The answer that refuses one.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from pydantic_ai import DeferredToolResults, ToolApproved, ToolDenied

from sodbreak.act.protocol import ACTOR_ROLE, ActError, ActRequest
from sodbreak.councils.assessment import Assessor
from sodbreak.councils.meta import MetaCouncil, PlanningInput, WorkSource
from sodbreak.forges.base import ForgeError, PullRequestRequest
from sodbreak.forges.workspace import GitError, commit_message
from sodbreak.llm.authors import authors_for
from sodbreak.llm.registry import UnknownRoleError
from sodbreak.loop.briefing import brief_for
from sodbreak.loop.budget import BudgetExceededError, council_limits
from sodbreak.loop.rejections import rejection_history, rejections_for
from sodbreak.models.cycle import CONTINUE_LABEL, ActUnverified, Stage, StageStatus
from sodbreak.models.project import Rejection
from sodbreak.models.score import Scorecard, TargetScore
from sodbreak.models.usage import Usage
from sodbreak.models.work import QuestionKind, QuestionStatus
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import (
    diff_blob_key,
    plan_blob_key,
    plan_key,
    scorecard_blob_key,
    transcript_blob_key,
)

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Iterable
    from pathlib import Path

    from sodbreak.act.protocol import ActExecutor, ActResult
    from sodbreak.config import Settings
    from sodbreak.forges.base import Forge
    from sodbreak.forges.workspace import Workspace, WorkspaceManager
    from sodbreak.jira.feedback import FeedbackChannel
    from sodbreak.llm.registry import ModelRegistry
    from sodbreak.loop.budget import CycleBudget
    from sodbreak.models.council import Verdict
    from sodbreak.models.cycle import Cycle
    from sodbreak.models.plan import Plan
    from sodbreak.models.score import Exemption
    from sodbreak.models.target import Target
    from sodbreak.models.work import WorkItem
    from sodbreak.storage.base import BlobStore, RecordStore
    from sodbreak.targets.registry import TargetRegistry

__all__ = [
    "APPROVE_ANSWER",
    "COMMIT_TYPE",
    "DENY_ANSWER",
    "OBSERVE_SUFFIX",
    "SUBJECT_WIDTH",
    "ActStage",
    "CycleState",
    "ImproveStage",
    "ObserveStage",
    "PlanStage",
    "ScoringStage",
    "StageContext",
    "StageOutcome",
    "StageRunner",
    "commit_subject",
    "guidance_for",
    "next_turn",
    "runner_for",
    "scorecard_from",
    "scoring_cycle_id",
]

LOGGER = logging.getLogger(__name__)

#: What Observe appends to the cycle id, so its council ids do not collide with Improve's.
OBSERVE_SUFFIX = "-observe"

#: How long a generated commit subject may be. Git tooling wraps past this.
SUBJECT_WIDTH = 72

#: The conventional commit type platform code writes. Every Act commit carries it.
COMMIT_TYPE = "feat"

#: The answer that lets an approval through. Anything else denies it.
APPROVE_ANSWER = "approve"

#: The answer that refuses an approval. It is the other option the question offers.
DENY_ANSWER = "deny"


def next_turn(cycle: Cycle) -> int:
    """Return the turn number the next conversational Act run writes under.

    A turn writes its own transcript, so the turns are countable. Counting the recorded
    labels rather than holding a counter keeps a resumed cycle honest, and it survives a
    worker restart.

    :param cycle: The cycle a person is talking to.
    :returns: The next turn number, which is 1 for the first turn.
    """
    return sum(1 for record in cycle.stages if record.is_continuation()) + 1


def scoring_cycle_id(cycle_id: str, stage: Stage) -> str:
    """Return the cycle id one scoring stage records under.

    Improve keeps the plain id. Observe appends :data:`OBSERVE_SUFFIX`, because a council
    id carries the cycle id and the two stages score the same targets.

    :param cycle_id: The cycle id.
    :param stage: The stage doing the scoring.
    :returns: The id to pass to :class:`~sodbreak.councils.assessment.Assessor`.
    """
    if stage is Stage.OBSERVE:
        return f"{cycle_id}{OBSERVE_SUFFIX}"
    return cycle_id


def scorecard_from(
    verdicts: Iterable[Verdict],
    *,
    cycle_id: str,
    project_id: str,
    maturity: int,
) -> Scorecard:
    """Turn verdicts into the scorecard the promotion rule reads.

    One place maps a verdict onto a score. The CLI report reads stored verdicts rather
    than running a stage, and a second mapping could drop a field such as the exemption.

    :param verdicts: One verdict per scored target.
    :param cycle_id: The cycle the scorecard belongs to.
    :param project_id: The project id.
    :param maturity: The maturity the cycle ran at.
    :returns: The scorecard.
    """
    return Scorecard(
        cycle_id=cycle_id,
        project_id=project_id,
        maturity=maturity,
        scores=[
            TargetScore(
                target_id=verdict.target_id,
                level=verdict.level,
                status=verdict.status,
                direction=verdict.direction,
                cached=verdict.cached,
                exemption=verdict.exemption,
            )
            for verdict in verdicts
        ],
    )


def guidance_for(targets: list[Target], pass_level: int) -> str:
    """Render the target text the Act prompt carries.

    The agent reads the policy rather than guessing it. Only the anchor at the pass level
    reaches the prompt, because the whole rubric for ten targets would crowd out the plan.

    :param targets: The targets the plan advances.
    :param pass_level: The rubric level that counts as a pass.
    :returns: The markdown, or an empty string when no target was named.
    """
    if not targets:
        return ""
    blocks = []
    for target in targets:
        lines = [f"### {target.id}: {target.title}", "", target.description]
        anchor = target.rubric.get(pass_level)
        if anchor:
            lines += ["", f"Level {pass_level} needs this: {anchor}"]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _shorten(text: str, width: int) -> str:
    """Collapse whitespace and cut the text at a word boundary.

    :param text: The text to shorten.
    :param width: The longest result allowed.
    :returns: The shortened text.
    """
    collapsed = " ".join(text.split())
    if len(collapsed) <= width:
        return collapsed
    cut = collapsed[:width].rsplit(" ", 1)[0]
    return cut or collapsed[:width]


def commit_subject(plan: Plan, work_item: WorkItem | None = None) -> str:
    """Build the conventional commit subject for one Act run.

    The scope names the target when the plan advances exactly one. A reviewer then reads
    the policy the change serves from the subject line. A plan that advances several
    targets uses ``cycle``, because a list of scopes is not a scope.

    :param plan: The plan the run carried out.
    :param work_item: The Jira issue, when one supplied the work. Its summary wins, because
        a person wrote it.
    :returns: One subject line.
    """
    advanced = plan.targets()
    scope = advanced[0] if len(advanced) == 1 else "cycle"
    if work_item is not None and work_item.summary.strip():
        text = work_item.summary
    elif plan.steps:
        text = plan.steps[0].intent
    else:
        text = plan.rationale or "carry out the plan"
    prefix = f"{COMMIT_TYPE}({scope}): "
    return prefix + _shorten(text, SUBJECT_WIDTH - len(prefix))


@dataclass(slots=True)
class CycleState:
    """What the stages hand to each other inside one cycle.

    The engine owns one of these and passes it to every stage. A stage reads what the
    earlier stages produced and writes its own result here. Nothing in it is durable, so a
    resumed cycle rebuilds what it needs from the records.

    :ivar scorecard: What Improve produced.
    :ivar verdicts: The Improve verdicts, which the meta council reads.
    :ivar plan: What the meta council wrote.
    :ivar act: What the Act run produced.
    :ivar observed: What Observe produced.
    :ivar observed_verdicts: The Observe verdicts, which the SARIF report reads.
    :ivar pull_request_url: The pull request the Act stage opened.
    :ivar commit_sha: The commit the Act stage wrote.
    """

    scorecard: Scorecard | None = None
    verdicts: list[Verdict] = field(default_factory=list)
    plan: Plan | None = None
    act: ActResult | None = None
    observed: Scorecard | None = None
    observed_verdicts: list[Verdict] = field(default_factory=list)
    pull_request_url: str = ""
    commit_sha: str = ""


@dataclass(slots=True)
class StageContext:
    """Everything one stage needs, and nothing it has to build.

    Every collaborator arrives already built. That is what lets a test run one stage with a
    memory store, a ``TestModel`` registry, and no executor at all.

    :ivar settings: The resolved settings.
    :ivar registry: The role to model mapping.
    :ivar targets: The loaded target library.
    :ivar cycle: The cycle being run. A stage reads it and never writes it.
    :ivar budget: The cycle ceilings.
    :ivar root: The tree the stages read and write.
    :ivar state: What the stages hand to each other.
    :ivar records: The record store. ``None`` keeps everything in memory.
    :ivar blobs: The blob store for the transcripts, the packs, and the diffs.
    :ivar work_item: The Jira issue that supplied the work, when one did.
    :ivar executor: The Act implementation. ``None`` skips the Act stage.
    :ivar git: The workspace manager. ``None`` means the Act stage commits nothing.
    :ivar workspace: The worktree the Act stage commits in.
    :ivar forge: The forge that opens the pull request. ``None`` opens none.
    :ivar feedback: The question channel. ``None`` drops an approval request.
    :ivar use_cache: Allow a verdict cache hit in the scoring stages.
    :ivar test_models: Every model is a test model, so no cost ceiling applies.
    :ivar concurrency: How many councils run at once.
    :ivar instruction: What a person told the Act run to do. An empty value runs the plan.
    :ivar turn: Which conversational turn this is. Zero is the ordinary cycle run.
    :ivar force_push: Push the branch with a lease, because this cycle discarded what the
        branch held. Every other cycle leaves this false. See
        :meth:`~sodbreak.forges.workspace.WorkspaceManager.push`.
    """

    settings: Settings
    registry: ModelRegistry
    targets: TargetRegistry
    cycle: Cycle
    budget: CycleBudget
    root: Path
    state: CycleState = field(default_factory=CycleState)
    records: RecordStore | None = None
    blobs: BlobStore | None = None
    work_item: WorkItem | None = None
    executor: ActExecutor | None = None
    git: WorkspaceManager | None = None
    workspace: Workspace | None = None
    forge: Forge | None = None
    feedback: FeedbackChannel | None = None
    use_cache: bool = True
    test_models: bool = False
    concurrency: int = 4
    instruction: str = ""
    turn: int = 0
    force_push: bool = False

    @property
    def dry_run(self) -> bool:
        """Report whether this cycle changes anything outside the working tree.

        :returns: True when the cycle pushes no branch and opens no pull request.
        """
        return self.cycle.dry_run

    @property
    def branch(self) -> str:
        """Return the work branch, or an empty string when there is none.

        :returns: The branch name.
        """
        if self.workspace is not None:
            return self.workspace.branch
        return self.cycle.branch or ""

    def active_targets(self) -> list[Target]:
        """Return the targets this cycle's maturity activates.

        :returns: The active targets.
        """
        return self.targets.active(self.cycle.maturity)

    def put_text(self, key: str, text: str, *, content_type: str) -> str:
        """Write one blob, when a blob store exists.

        :param key: The object key.
        :param text: The body.
        :param content_type: The media type to record.
        :returns: The key that was written, or an empty string with no store.
        """
        if self.blobs is None:
            return ""
        self.blobs.put_text(key, text, content_type=content_type)
        return key


@dataclass(slots=True)
class StageOutcome:
    """What one stage reports back to the engine.

    The engine turns this into a :class:`~sodbreak.models.cycle.StageRecord`. A stage
    writes no record itself, so the record format stays in one module.

    :ivar status: How the stage ended. See the module docstring on ``RUNNING``.
    :ivar summary: One line for the dashboard.
    :ivar usage: What the stage cost.
    :ivar blob_keys: A label mapped to a blob key.
    :ivar error: Why the stage failed, when it did.
    :ivar blocked: The stage waits on a person.
    :ivar unverified: Set when the Act run edited code and got no check to pass. Nothing
        committed on that path.
    :ivar conversation_id: The Act conversation the stage saved, so a person can re-open it.
    """

    status: StageStatus
    summary: str = ""
    usage: Usage = field(default_factory=Usage)
    blob_keys: dict[str, str] = field(default_factory=dict)
    error: str | None = None
    blocked: bool = False
    unverified: ActUnverified | None = None
    conversation_id: str | None = None

    @classmethod
    def skipped(cls, summary: str) -> StageOutcome:
        """Build the outcome of a stage with nothing to do.

        A skipped stage is not a failure. The engine moves on, and the cycle still finishes.

        :param summary: Why the stage had nothing to do.
        :returns: The outcome.
        """
        return cls(status=StageStatus.SKIPPED, summary=summary)

    @classmethod
    def failed(cls, error: str) -> StageOutcome:
        """Build the outcome of a stage that could not finish.

        :param error: Why the stage failed.
        :returns: The outcome.
        """
        return cls(status=StageStatus.FAILED, summary=error, error=error)


class StageRunner(Protocol):
    """What the engine needs from a stage.

    A Protocol rather than a base class, so the engine can take a stub in a test without
    inheriting four stages worth of behavior.
    """

    stage: Stage

    async def run(self, ctx: StageContext) -> StageOutcome:
        """Do the stage's work.

        :param ctx: Everything the stage needs.
        :returns: What the engine records.
        """
        ...  # pragma: no cover - Protocol body


class ScoringStage:
    """Score the project against every active target.

    Improve and Observe both do this. :class:`ImproveStage` and :class:`ObserveStage` hold
    the difference, which is the stage name and what Observe does with the result.
    """

    stage: Stage = Stage.IMPROVE

    def assessor(self, ctx: StageContext) -> Assessor:
        """Build the assessor this stage runs.

        :param ctx: The stage context.
        :returns: The assessor, bound to this stage's cycle id.
        """
        return Assessor(
            shape=ctx.settings.council_shape("default"),
            registry=ctx.registry,
            records=ctx.records,
            blobs=ctx.blobs,
            project_id=ctx.settings.project.id,
            cycle_id=scoring_cycle_id(ctx.cycle.id, self.stage),
            shape_name="default",
            pass_level=ctx.settings.project.pass_level,
            use_cache=ctx.use_cache,
            usage_limits=council_limits(ctx.settings, test_models=ctx.test_models),
            concurrency=ctx.concurrency,
        )

    def exemptions(self, assessor: Assessor, targets: list[Target]) -> dict[str, Exemption]:
        """Collect the live exemptions from the recorded verdicts.

        An exemption is approved once and then it has to survive a fresh council run. The
        target state record is where it lives, so this reads it back rather than asking a
        council to remember it.

        :param assessor: The assessor, which reads the target state records.
        :param targets: The targets under judgment.
        :returns: The exemptions, keyed by target id.
        """
        found: dict[str, Exemption] = {}
        for target in targets:
            previous = assessor.last_verdict(target.id)
            if previous is not None and previous.exemption is not None:
                found[target.id] = previous.exemption
        return found

    def scorecard(self, ctx: StageContext, verdicts: list[Verdict]) -> Scorecard:
        """Turn the verdicts into the scorecard the promotion rule reads.

        :param ctx: The stage context.
        :param verdicts: One verdict per active target.
        :returns: The scorecard.
        """
        return scorecard_from(
            verdicts,
            cycle_id=ctx.cycle.id,
            project_id=ctx.settings.project.id,
            maturity=ctx.cycle.maturity,
        )

    def record(self, ctx: StageContext, card: Scorecard, verdicts: list[Verdict]) -> None:
        """Hand the result to the later stages.

        :class:`ImproveStage` overrides this, because the meta council reads its verdicts.

        :param ctx: The stage context.
        :param card: The scorecard this stage produced.
        :param verdicts: The verdicts behind it. The SARIF report reads these, because a
            verdict carries the citations and the recommendations a scorecard drops.
        """
        ctx.state.observed = card
        ctx.state.observed_verdicts = list(verdicts)

    def summary(self, ctx: StageContext, card: Scorecard) -> str:
        """Render the one line the stage record carries.

        :param ctx: The stage context.
        :param card: The scorecard this stage produced.
        :returns: One line for the dashboard.
        """
        pass_level = ctx.settings.project.pass_level
        cached = len(card.scores) - len(card.fresh())
        return (
            f"{len(card.passing(pass_level))}/{len(card.scores)} targets pass, "
            f"quorum {card.quorum(pass_level):.2f}, {cached} cached"
        )

    async def run(self, ctx: StageContext) -> StageOutcome:
        """Run one council per active target and record the scorecard.

        :param ctx: Everything the stage needs.
        :returns: What the engine records.
        """
        targets = ctx.active_targets()
        if not targets:
            return StageOutcome.skipped(
                f"maturity {ctx.cycle.maturity} activates no target, so nothing was scored"
            )
        assessor = self.assessor(ctx)
        results = await assessor.assess_many(
            targets, ctx.root, exemptions=self.exemptions(assessor, targets)
        )
        verdicts = [result.verdict for result in results]
        card = self.scorecard(ctx, verdicts)
        self.record(ctx, card, verdicts)

        blob_keys = {
            "scorecard": ctx.put_text(
                scorecard_blob_key(ctx.cycle.id, str(self.stage)),
                card.model_dump_json(indent=2),
                content_type="application/json",
            )
        }
        for result in results:
            if result.transcript_key:
                blob_keys[f"transcript:{result.verdict.target_id}"] = result.transcript_key
        return StageOutcome(
            status=StageStatus.DONE,
            summary=self.summary(ctx, card),
            usage=Usage.total([verdict.usage for verdict in verdicts]),
            blob_keys={label: key for label, key in blob_keys.items() if key},
        )


class ImproveStage(ScoringStage):
    """Score the project before any work happens.

    This scorecard is what the meta council plans from, so it writes the verdicts into the
    state as well as the scorecard.
    """

    stage: Stage = Stage.IMPROVE

    def record(self, ctx: StageContext, card: Scorecard, verdicts: list[Verdict]) -> None:
        """Store the scorecard and the verdicts for the Plan stage.

        :param ctx: The stage context.
        :param card: The scorecard this stage produced.
        :param verdicts: The verdicts the meta council reads.
        """
        ctx.state.scorecard = card
        ctx.state.verdicts = list(verdicts)


class ObserveStage(ScoringStage):
    """Score the project again, and compare.

    The comparison is the point of the stage. A level that moved is the signal the loop
    runs on, and the engine reads it to decide whether maturity may rise.
    """

    stage: Stage = Stage.OBSERVE

    def summary(self, ctx: StageContext, card: Scorecard) -> str:
        """Name the quorum and how many targets moved.

        :param ctx: The stage context.
        :param card: The scorecard this stage produced.
        :returns: One line for the dashboard.
        """
        before = ctx.state.scorecard
        line = super().summary(ctx, card)
        if before is None:
            return line
        moved = self.movement(before, card)
        gained = sum(1 for delta in moved.values() if delta > 0)
        lost = sum(1 for delta in moved.values() if delta < 0)
        return f"{line}, {gained} up, {lost} down"

    @staticmethod
    def movement(before: Scorecard, after: Scorecard) -> dict[str, int]:
        """Report how far each target's level moved.

        A target the second scorecard does not hold is absent from the result. That only
        happens when the maturity changed mid cycle, which the engine does not do.

        :param before: The Improve scorecard.
        :param after: The Observe scorecard.
        :returns: The level change, keyed by target id.
        """
        first = {score.target_id: score.level for score in before.scores}
        return {
            score.target_id: score.level - first[score.target_id]
            for score in after.scores
            if score.target_id in first
        }


class PlanStage:
    """Run the meta council and record the plan it merged."""

    stage: Stage = Stage.PLAN

    def inputs(self, ctx: StageContext) -> PlanningInput:
        """Build what the meta council reads.

        :param ctx: The stage context.
        :returns: The planning input.
        """
        rejections: list[Rejection] = []
        if ctx.records is not None and ctx.work_item is not None:
            # A person rejected an earlier cycle on this issue. The council reads the notes
            # beside the issue, so the next plan addresses them rather than repeating them.
            rejections = rejections_for(ctx.records, ctx.work_item.key)
        return PlanningInput(
            cycle_id=ctx.cycle.id,
            maturity=ctx.cycle.maturity,
            verdicts=list(ctx.state.verdicts),
            targets={target.id: target for target in ctx.active_targets()},
            work_item=ctx.work_item,
            pass_level=ctx.settings.project.pass_level,
            rejections=rejections,
            # What the branch already holds. A cycle that keeps its branch would otherwise
            # plan the whole feature again, and the Act agent would find a plan that does
            # not match the code. Nothing on a fresh branch, so a first cycle pays nothing.
            brief=brief_for(
                git=ctx.git,
                workspace=ctx.workspace,
                records=ctx.records,
                blobs=ctx.blobs,
                work_item=ctx.work_item,
                cycle_id=ctx.cycle.id,
            ),
        )

    async def run(self, ctx: StageContext) -> StageOutcome:
        """Plan the next piece of work.

        A framework cycle with every target passing has nothing to plan, so the stage skips
        rather than asking a council to invent work. A ticket cycle never skips, because an
        issue is work by definition.

        :param ctx: Everything the stage needs.
        :returns: What the engine records.
        """
        inputs = self.inputs(ctx)
        if inputs.source() is WorkSource.FRAMEWORK and not inputs.failing():
            return StageOutcome.skipped(
                "every active target passes and no issue supplied work, so there is nothing to plan"
            )
        unknown = inputs.unknown_slugs()
        if unknown:
            LOGGER.warning(
                "work item carries an sbstandard label for a target this project does not "
                "hold, so the label is ignored",
                extra={"work_item": ctx.work_item.key if ctx.work_item else "", "targets": unknown},
            )
        council = MetaCouncil(
            council_id=f"{ctx.cycle.id}-meta",
            inputs=inputs,
            shape=ctx.settings.council_shape("meta"),
            registry=ctx.registry,
            shape_name="meta",
            usage_limits=council_limits(ctx.settings, test_models=ctx.test_models),
        )
        outcome = await council.run()
        ctx.state.plan = outcome.plan

        blob_keys = {
            "transcript": ctx.put_text(
                transcript_blob_key(ctx.cycle.id, outcome.run.council_id),
                outcome.transcript_jsonl(),
                content_type="application/x-ndjson",
            ),
            "plan": ctx.put_text(
                plan_blob_key(ctx.cycle.id),
                outcome.plan.model_dump_json(indent=2),
                content_type="application/json",
            ),
        }
        self._store(ctx, outcome.plan)
        notes = f", {len(outcome.notes)} repairs" if outcome.notes else ""
        return StageOutcome(
            status=StageStatus.DONE,
            summary=(
                f"{len(outcome.plan.steps)} steps advancing "
                f"{len(outcome.plan.targets())} targets, president "
                f"{outcome.plan.president_id or 'none'}{notes}"
            ),
            usage=outcome.run.usage,
            blob_keys={label: key for label, key in blob_keys.items() if key},
        )

    @staticmethod
    def _store(ctx: StageContext, plan: Plan) -> None:
        """Write the plan record, when a record store exists.

        :param ctx: The stage context.
        :param plan: The merged plan.
        """
        if ctx.records is None:
            return
        pk, sk = plan_key(ctx.cycle.id)
        ctx.records.put(
            Record(pk=pk, sk=sk, kind=RecordKind.PLAN, data=plan.model_dump(mode="json"))
        )


class ActStage:
    """Carry out the plan, commit the change, and open the pull request.

    The agent writes files and stops. Everything after that happens here, in platform
    code. The module docstring says why.
    """

    stage: Stage = Stage.ACT

    def request(self, ctx: StageContext, plan: Plan) -> ActRequest:
        """Build the request the executor runs.

        A second Act run continues the conversation the first one saved. So a retry reads
        what it already tried rather than starting from zero, which is the whole point of
        keeping the history. An answered approval arrives the same way, with the approval
        on :attr:`~sodbreak.act.protocol.ActRequest.deferred_tool_results`.

        :param ctx: The stage context.
        :param plan: The plan to carry out.
        :returns: The request.
        """
        advanced = [target for target in ctx.active_targets() if target.id in set(plan.targets())]
        issue_key = None if ctx.work_item is None else ctx.work_item.key
        return ActRequest(
            cycle_id=ctx.cycle.id,
            root=ctx.root,
            plan=plan,
            work_item_key=issue_key,
            branch=ctx.branch,
            guidance=guidance_for(advanced, ctx.settings.project.pass_level),
            history=rejection_history(ctx.records, issue_key),
            dry_run=ctx.dry_run,
            limits=ctx.budget.act_limits(ctx.settings, test_models=ctx.test_models),
            attempt=ctx.budget.act_runs,
            conversation_id=ctx.cycle.conversation_id(),
            deferred_tool_results=self.approvals(ctx),
            instruction=ctx.instruction,
            turn=ctx.turn,
        )

    async def run(self, ctx: StageContext) -> StageOutcome:
        """Run the plan, then commit, push, and open the pull request.

        :param ctx: Everything the stage needs.
        :returns: What the engine records.
        """
        plan = ctx.state.plan
        if plan is None or not plan.steps:
            return StageOutcome.skipped("the plan holds no step, so there was nothing to do")
        if ctx.executor is None:
            return StageOutcome.skipped("no executor was configured, so no code was written")
        try:
            ctx.budget.require_room()
            if not ctx.turn:
                # `max_act_runs` bounds an autonomous retry loop. A person who asks for a
                # turn is not a loop, so a turn does not spend one of the runs. The token
                # and dollar ceilings above still hold.
                ctx.budget.start_act_run()
            request = self.request(ctx, plan)
        except BudgetExceededError as exc:
            return StageOutcome.failed(str(exc))

        try:
            result = await ctx.executor.run(request)
        except ActError as exc:
            return StageOutcome.failed(f"the Act stage could not run: {exc}")
        ctx.state.act = result

        # A conversational turn labels its transcript apart from the Act transcript, so the
        # cycle page lists both rather than replacing one with the other.
        label = f"{CONTINUE_LABEL}{ctx.turn}" if ctx.turn else "transcript"
        blob_keys = {
            label: ctx.put_text(
                transcript_blob_key(ctx.cycle.id, request.run_id()),
                result.transcript_jsonl(),
                content_type="application/x-ndjson",
            )
        }
        if result.questions:
            self.ask(ctx, result)
            return StageOutcome(
                status=StageStatus.RUNNING,
                summary=result.summary(),
                usage=result.usage,
                blob_keys={label: key for label, key in blob_keys.items() if key},
                conversation_id=result.conversation_id,
                blocked=True,
            )
        if result.error is not None:
            return StageOutcome(
                status=StageStatus.FAILED,
                summary=result.summary(),
                usage=result.usage,
                blob_keys={label: key for label, key in blob_keys.items() if key},
                conversation_id=result.conversation_id,
                error=result.error,
            )
        if result.unverified is not None:
            # The gate. The run edited code and got no check to pass, so nothing commits,
            # nothing pushes, and no pull request opens. A commit that breaks the linter is
            # worse than no commit, because a person then finds the break by reading CI.
            # The worktree keeps the edits, so a retry under `max_act_runs` loses no work.
            LOGGER.warning(
                "the Act stage for cycle %s commits nothing: %s",
                ctx.cycle.id,
                result.unverified.summary(),
            )
            return StageOutcome(
                status=StageStatus.FAILED,
                summary=result.summary(),
                usage=result.usage,
                blob_keys={label: key for label, key in blob_keys.items() if key},
                conversation_id=result.conversation_id,
                error=f"the change did not pass a check, so nothing committed. {
                    result.unverified.summary()
                }",
                unverified=result.unverified,
            )

        try:
            blob_keys.update(await self.deliver(ctx, plan, result))
        except (ForgeError, GitError) as exc:
            return StageOutcome(
                status=StageStatus.FAILED,
                summary=f"the change did not reach the forge: {exc}",
                usage=result.usage,
                blob_keys={label: key for label, key in blob_keys.items() if key},
                conversation_id=result.conversation_id,
                error=str(exc),
            )
        status = StageStatus.DONE if result.succeeded else StageStatus.FAILED
        return StageOutcome(
            status=status,
            summary=self.summary(ctx, result),
            usage=result.usage,
            blob_keys={label: key for label, key in blob_keys.items() if key},
            conversation_id=result.conversation_id,
            error=None if result.succeeded else "a plan step failed",
        )

    def summary(self, ctx: StageContext, result: ActResult) -> str:
        """Render the one line the stage record carries.

        :param ctx: The stage context.
        :param result: What the executor produced.
        :returns: One line for the dashboard.
        """
        line = result.summary()
        if ctx.state.commit_sha:
            line = f"{line}, commit {ctx.state.commit_sha[:7]}"
        if ctx.state.pull_request_url:
            line = f"{line}, {ctx.state.pull_request_url}"
        return line

    def ask(self, ctx: StageContext, result: ActResult) -> None:
        """Turn each approval request into a question for a person.

        A cycle with no Jira issue has nowhere to ask, so the questions stay on the result
        and the engine still marks the cycle blocked. The web UI reads the stage record.

        :param ctx: The stage context.
        :param result: The run that stopped on an approval.
        """
        if ctx.feedback is None or ctx.work_item is None:
            LOGGER.warning(
                "the Act run holds %s approval requests and there is no question channel",
                len(result.questions),
            )
            return
        for question in result.questions:
            ctx.feedback.ask(
                ctx.work_item.key,
                question.text,
                kind=QuestionKind.APPROVAL,
                context=f"The Act stage of cycle {ctx.cycle.id} asked before {question.tool_name}.",
                options=[APPROVE_ANSWER, DENY_ANSWER],
                cycle_id=ctx.cycle.id,
                step_id=question.step_id,
                tool_call_id=question.tool_call_id,
            )

    def approvals(self, ctx: StageContext) -> DeferredToolResults | None:
        """Build the answered approvals this run resumes from.

        Without this the agent restarts and asks the same approval again, and only
        ``max_act_runs`` stops the loop. The harness matches an answer to its request by
        the tool call id, so a question that carries none is skipped rather than guessed
        at. An old cycle holds such questions, because nothing recorded the id until now.

        A question that is open rather than answered is left out. The run then pauses on it
        again, which is the correct outcome while a person has not replied.

        :param ctx: The stage context.
        :returns: The answers, or ``None`` when there is nothing to resume from.
        """
        if ctx.feedback is None or ctx.work_item is None:
            return None
        approvals: dict[str, bool | ToolApproved | ToolDenied] = {}
        for question in ctx.feedback.questions(ctx.work_item.key):
            if question.kind is not QuestionKind.APPROVAL or question.cycle_id != ctx.cycle.id:
                continue
            if question.status is not QuestionStatus.ANSWERED or not question.tool_call_id:
                continue
            if (question.answer or "").strip().lower() == APPROVE_ANSWER:
                approvals[question.tool_call_id] = ToolApproved()
            else:
                approvals[question.tool_call_id] = ToolDenied(
                    message=f"a person refused this: {question.answer or 'no reason given'}"
                )
        if not approvals:
            return None
        LOGGER.info(
            "the Act stage for cycle %s resumes from %d answered approval(s)",
            ctx.cycle.id,
            len(approvals),
        )
        return DeferredToolResults(approvals=approvals)

    async def deliver(self, ctx: StageContext, plan: Plan, result: ActResult) -> dict[str, str]:
        """Commit the change, push the branch, and open the pull request.

        Each step needs the one before it. A run that changed nothing commits nothing and
        opens nothing, and that is a result rather than an error.

        The push carries a lease when this cycle discarded what the branch held, because
        the branch then sits behind the commit origin holds and an ordinary push is a non
        fast forward. A lost lease raises, so a commit a person pushed meanwhile stops the
        cycle rather than disappearing. No other cycle forces anything.

        :param ctx: The stage context.
        :param plan: The plan the run carried out.
        :param result: What the executor produced.
        :raises GitError: git refused the commit or the push.
        :raises ForgeError: The forge refused the pull request.
        :returns: The blob keys this step wrote.
        """
        if ctx.git is None or ctx.workspace is None:
            return {}
        commit = ctx.git.commit(ctx.workspace, self.message(ctx, plan, result))
        if commit is None:
            LOGGER.info("the Act run of cycle %s changed no file", ctx.cycle.id)
            return {}
        ctx.state.commit_sha = commit.sha
        keys = {
            "diff": ctx.put_text(
                diff_blob_key(ctx.cycle.id, "act"),
                ctx.git.diff(ctx.workspace),
                content_type="text/x-patch",
            )
        }
        if ctx.dry_run:
            LOGGER.info("this is a dry run, so the branch stays local and no review opens")
            return {label: key for label, key in keys.items() if key}
        ctx.git.push(ctx.workspace, force=ctx.force_push)
        if ctx.forge is not None:
            ctx.state.pull_request_url = await self.pull_request_url(ctx, plan, commit.subject)
        return {label: key for label, key in keys.items() if key}

    def message(self, ctx: StageContext, plan: Plan, result: ActResult) -> str:
        """Build the commit message, with the trace in the trailers.

        Up to three models wrote the change, so three can earn a credit. The president
        merged the plan, the actor carried it out, and a repair pass may have got it past
        the checks. One model that did two of those earns one line, because
        :func:`~sodbreak.llm.authors.authors_for` drops a repeat.

        :attr:`~sodbreak.act.protocol.ActResult.repair_model` is empty when no repair pass
        ran, and ``authors_for`` drops an empty value. So a commit credits the repairer only
        when a repairer worked on it.

        :param ctx: The stage context.
        :param plan: The plan the run carried out.
        :param result: What the executor produced.
        :returns: The message.
        """
        return commit_message(
            commit_subject(plan, ctx.work_item),
            body=plan.rationale,
            targets=plan.targets(),
            step_ids=[step.step_id for step in result.steps if step.succeeded()],
            work_item_key="" if ctx.work_item is None else ctx.work_item.key,
            co_authors=authors_for(
                [plan.president_model, self.actor_model(ctx), result.repair_model]
            ),
        )

    @staticmethod
    def actor_model(ctx: StageContext) -> str:
        """Return the model the Act stage ran on.

        A commit must not fail over a credit line, so an unreachable role answers with an
        empty string rather than a raise. The run that just finished resolved this role
        already, so an answer here is the normal case.

        :param ctx: The stage context.
        :returns: The model string, or an empty string when the role does not resolve.
        """
        try:
            return ctx.registry.resolve(ACTOR_ROLE)
        except UnknownRoleError, ValueError:
            return ""

    async def pull_request_url(self, ctx: StageContext, plan: Plan, subject: str) -> str:
        """Open the pull request and return its URL.

        :param ctx: The stage context, which holds a forge.
        :param plan: The plan the run carried out.
        :param subject: The commit subject, which becomes the title.
        :raises ForgeError: The forge refused it.
        :returns: The pull request URL, or an empty string with no forge.
        """
        if ctx.forge is None:
            return ""
        request = PullRequestRequest(
            title=subject,
            body=self.pull_request_body(ctx, plan),
            source_branch=ctx.branch,
            target_branch=ctx.settings.forge.default_branch,
            draft=ctx.settings.forge.draft_pull_requests,
        )
        pull_request = await ctx.forge.open_pull_request(request)
        return pull_request.url

    def pull_request_body(self, ctx: StageContext, plan: Plan) -> str:
        """Render the pull request description a reviewer reads.

        The description names the plan, the targets, and the councils behind them. A
        reviewer then judges the change against the policy that asked for it rather than
        against taste alone.

        :param ctx: The stage context.
        :param plan: The plan the run carried out.
        :returns: The markdown body.
        """
        lines = [f"sodbreak cycle `{ctx.cycle.id}` wrote this change.", ""]
        if plan.rationale:
            lines += [plan.rationale, ""]
        lines.append("## The plan")
        for step in plan.steps:
            advances = f" (advances {', '.join(step.targets)})" if step.targets else ""
            lines.append(f"- `{step.id}` {step.intent}{advances}")
        card = ctx.state.scorecard
        if card is not None:
            pass_level = ctx.settings.project.pass_level
            lines += [
                "",
                "## Before this change",
                "",
                f"{len(card.passing(pass_level))} of {len(card.scores)} active targets "
                f"passed at level {pass_level}.",
            ]
        lines += [
            "",
            "A person reviews this. sodbreak merges nothing.",
        ]
        return "\n".join(lines)


#: Which class runs which stage. The engine reads this rather than a chain of ifs.
_RUNNERS: dict[Stage, type[StageRunner]] = {
    Stage.IMPROVE: ImproveStage,
    Stage.PLAN: PlanStage,
    Stage.ACT: ActStage,
    Stage.OBSERVE: ObserveStage,
}


def runner_for(stage: Stage) -> StageRunner:
    """Build the runner for one stage.

    :param stage: The stage to run.
    :returns: A fresh runner. A runner holds no state, so the cost is nothing.
    """
    return _RUNNERS[stage]()
