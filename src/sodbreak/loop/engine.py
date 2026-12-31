"""The cycle state machine.

One cycle runs Improve, then Plan, then Act, then Observe.
:data:`~sodbreak.models.cycle.STAGE_ORDER` holds that order, and
:meth:`~sodbreak.models.cycle.Cycle.next_stage` reads it. So this module walks the cycle
and owns the records, and :mod:`sodbreak.loop.stages` owns the work.

Five design choices in here are worth stating.

The engine stops at the first failure and at the first block
    A plan written from a scorecard that never arrived is worse than no plan. So a failed
    stage ends the cycle, and a blocked stage parks it. A parked cycle resumes, because
    the Act record stays ``RUNNING`` and ``next_stage`` returns Act again.

A stage record appends, and never replaces
    :meth:`~sodbreak.loop.budget.CycleBudget.from_cycle` counts the Act attempts by
    counting the Act records. A replaced record would reset that count, and a cycle could
    then retry the Act stage forever.

The engine charges the budget, and the stages do not
    One place charges, so nothing is counted twice. A stage that runs alone in a test
    reports its usage and spends nothing.

The deciding cycle scores fresh
    A cached verdict rests on no fresh judgment, so it cannot support a promotion. The
    engine turns the cache off for the Observe stage of a cycle that could promote. See
    :func:`needs_fresh_scoring`.

The workspace survives the cycle
    A failed cycle's working tree is the only evidence of what the agent did. So the
    engine removes a worktree only when ``remove_workspace`` is set and the cycle
    finished.

:var CYCLE_PREFIX: What every generated cycle id starts with.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sodbreak.jira.queue import clear_reset_flags, record_branch
from sodbreak.loop.budget import CycleBudget
from sodbreak.loop.stages import (
    CycleState,
    ImproveStage,
    StageContext,
    StageOutcome,
    next_turn,
    runner_for,
)
from sodbreak.models.council import Verdict
from sodbreak.models.cycle import Cycle, CycleStatus, Stage, StageRecord, StageStatus
from sodbreak.models.plan import Plan
from sodbreak.models.score import (
    MAX_MATURITY,
    MIN_MATURITY,
    MaturityMove,
    MaturityProposal,
    ProjectState,
)
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import (
    cycle_key,
    plan_key,
    project_key,
    stage_key,
    stage_prefix,
    verdict_prefix,
)

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Callable
    from pathlib import Path

    from sodbreak.act.protocol import ActExecutor
    from sodbreak.config import BudgetSettings, ProjectSettings, Settings
    from sodbreak.forges.base import Forge
    from sodbreak.forges.workspace import Workspace, WorkspaceManager
    from sodbreak.jira.feedback import FeedbackChannel
    from sodbreak.llm.registry import ModelRegistry
    from sodbreak.loop.stages import StageRunner
    from sodbreak.models.score import Scorecard
    from sodbreak.models.work import WorkItem
    from sodbreak.storage.base import BlobStore, RecordStore
    from sodbreak.targets.registry import TargetRegistry

__all__ = [
    "CYCLE_PREFIX",
    "CycleEngine",
    "CycleResult",
    "advance_project",
    "apply_proposal",
    "needs_fresh_scoring",
    "new_cycle_id",
    "project_record",
]

LOGGER = logging.getLogger(__name__)

#: What every generated cycle id starts with, so a key is readable at a glance.
CYCLE_PREFIX = "cy-"


def _now() -> dt.datetime:
    """Return the current time, with a zone.

    :returns: The time in UTC.
    """
    return dt.datetime.now(tz=dt.UTC)


def new_cycle_id(now: dt.datetime | None = None, suffix: str = "") -> str:
    """Build an id for one cycle.

    The timestamp comes first, so a key listing reads in time order. The random tail keeps
    two cycles started in the same second apart.

    :param now: The time to stamp. ``None`` reads the clock.
    :param suffix: An explicit tail. Empty generates one.
    :returns: The cycle id.
    """
    moment = now or _now()
    tail = suffix or uuid.uuid4().hex[:6]
    return f"{CYCLE_PREFIX}{moment:%Y%m%dT%H%M%S}-{tail}"


def needs_fresh_scoring(state: ProjectState, rule: ProjectSettings) -> bool:
    """Report whether this cycle's Observe stage has to score without the cache.

    A promotion rests on a fresh judgment, so a cycle that could complete the promotion
    streak scores every active target again. Every other cycle keeps the cache, which is
    what holds the cost down.

    A rule with ``promote_cycles = 1`` makes every cycle a deciding cycle, so the cache
    never applies to Observe. That is the rule saying what it says.

    :param state: What the project record holds.
    :param rule: The ``[project]`` table.
    :returns: True when the cache has to stay off.
    """
    if state.maturity >= MAX_MATURITY:
        return False
    return state.passing_streak + 1 >= rule.promote_cycles


def _proposal_for(
    state: ProjectState,
    rule: ProjectSettings,
    *,
    cycle_id: str,
    quorum: float,
) -> MaturityProposal | None:
    """Raise the maturity proposal this cycle earned, when it earned one.

    :param state: The project state, with the streaks already advanced.
    :param rule: The ``[project]`` table.
    :param cycle_id: The cycle whose scorecard raised it.
    :param quorum: The share of targets that passed.
    :returns: The proposal, or None when the maturity holds.
    """
    if state.passing_streak >= rule.promote_cycles and state.maturity < MAX_MATURITY:
        return MaturityProposal(
            project_id=state.project_id,
            cycle_id=cycle_id,
            move=MaturityMove.PROMOTE,
            from_maturity=state.maturity,
            to_maturity=state.maturity + 1,
            reason=(
                f"{state.passing_streak} consecutive cycles passed the quorum, and this one "
                f"passed {quorum:.2f} against {rule.promote_quorum}"
            ),
        )
    if state.failing_streak >= rule.demote_cycles and state.maturity > MIN_MATURITY:
        return MaturityProposal(
            project_id=state.project_id,
            cycle_id=cycle_id,
            move=MaturityMove.DEMOTE,
            from_maturity=state.maturity,
            to_maturity=state.maturity - 1,
            reason=(
                f"{state.failing_streak} consecutive cycles fell below the quorum, and this "
                f"one reached {quorum:.2f} against {rule.promote_quorum}"
            ),
        )
    return None


def advance_project(
    state: ProjectState,
    card: Scorecard,
    rule: ProjectSettings,
    *,
    cycle_id: str,
) -> ProjectState:
    """Move the streaks on by one cycle, and propose a maturity change when one is due.

    Three outcomes are possible for one cycle. A cycle that meets the quorum on a fresh
    scorecard extends the promotion streak. A cycle that meets it on a partly cached
    scorecard holds the streak where it is, because a cache hit rests on no fresh
    judgment. A cycle that misses the quorum clears the promotion streak and extends the
    demotion streak.

    A promotion needs a person unless ``promote_confirm`` is off. A demotion always needs
    a person, because a project that quietly drops a band hides the regression that caused
    it.

    :param state: What the project record holds now.
    :param card: The Observe scorecard.
    :param rule: The ``[project]`` table.
    :param cycle_id: The cycle that produced the scorecard.
    :returns: The next project state. The argument is unchanged.
    """
    quorum = card.quorum(rule.pass_level)
    met = quorum >= rule.promote_quorum and (
        len(card.blocking_failures()) <= rule.promote_blocking_fail
    )
    passing = state.passing_streak
    failing = state.failing_streak
    if met and card.is_fresh():
        passing += 1
        failing = 0
    elif met:
        failing = 0
    else:
        passing = 0
        failing += 1

    moved = state.model_copy(
        update={
            "passing_streak": passing,
            "failing_streak": failing,
            "last_cycle_id": cycle_id,
            "last_quorum": quorum,
            "updated_at": _now(),
        }
    )
    moved = moved.model_copy(
        update={"proposal": _proposal_for(moved, rule, cycle_id=cycle_id, quorum=quorum)}
    )
    if (
        moved.proposal is not None
        and moved.proposal.move is MaturityMove.PROMOTE
        and not rule.promote_confirm
    ):
        return apply_proposal(moved)
    return moved


def apply_proposal(state: ProjectState) -> ProjectState:
    """Carry out the open proposal.

    The web UI calls this when a person confirms. The engine calls it itself only when
    ``promote_confirm`` is off. Both streaks reset, because the new band starts low by
    definition and its first cycles say nothing about the band below it.

    :param state: The project state, with an open proposal.
    :returns: The next project state. A state with no open proposal comes back unchanged.
    """
    proposal = state.proposal
    if proposal is None or proposal.applied or proposal.move is MaturityMove.HOLD:
        return state
    return state.model_copy(
        update={
            "maturity": proposal.to_maturity,
            "passing_streak": 0,
            "failing_streak": 0,
            "proposal": proposal.model_copy(update={"applied": True}),
            "updated_at": _now(),
        }
    )


def project_record(state: ProjectState) -> Record:
    """Build the record that holds the project state.

    Two writers exist. The engine writes it after a cycle, and the web UI writes it when a
    person confirms a maturity change. One builder keeps the ``status`` attribute the same
    in both, which matters because the status index is how a reader finds the record.

    :param state: The state to store.
    :returns: The record.
    """
    pk, sk = project_key(state.project_id)
    return Record(
        pk=pk,
        sk=sk,
        kind=RecordKind.PROJECT,
        data=state.model_dump(mode="json"),
        status=str(state.maturity),
    )


@dataclass(slots=True)
class CycleResult:
    """What one cycle produced.

    :ivar cycle: The cycle record, with one stage record per stage that ran.
    :ivar state: What the stages handed each other.
    :ivar project: The project state after the cycle, which holds any proposal.
    :ivar outcomes: One outcome per stage that ran, in run order.
    """

    cycle: Cycle
    state: CycleState
    project: ProjectState
    outcomes: list[StageOutcome] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        """Report whether the cycle waits on a person.

        :returns: True when a stage raised a question.
        """
        return self.cycle.status is CycleStatus.BLOCKED

    @property
    def failed(self) -> bool:
        """Report whether the cycle gave up.

        :returns: True when a stage failed.
        """
        return self.cycle.status is CycleStatus.FAILED

    def stage_summary(self) -> str:
        """Render one line per stage, joined.

        :returns: A readable account of the cycle, for a log line or the CLI.
        """
        return ", ".join(f"{record.stage}={record.status}" for record in self.cycle.stages)


@dataclass(slots=True)
class CycleEngine:
    """Runs one cycle, and records every step of it.

    Every collaborator arrives already built, and every one except the first four is
    optional. So a test runs a whole cycle with a memory store, a ``TestModel`` registry,
    and no git, no forge, and no Jira.

    :ivar settings: The resolved settings.
    :ivar registry: The role to model mapping.
    :ivar targets: The loaded target library.
    :ivar root: The tree to score when there is no workspace.
    :ivar records: The record store. ``None`` keeps the whole cycle in memory.
    :ivar blobs: The blob store for the transcripts, the packs, and the diffs.
    :ivar executor: The Act implementation. ``None`` skips the Act stage.
    :ivar git: The workspace manager. ``None`` scores and commits in :attr:`root`.
    :ivar forge: The forge that opens the pull request. ``None`` opens none.
    :ivar feedback: The question channel. ``None`` drops an approval request.
    :ivar use_cache: Allow a verdict cache hit. See :func:`needs_fresh_scoring`.
    :ivar test_models: Every model is a test model, so no cost ceiling applies.
    :ivar concurrency: How many councils run at once.
    :ivar remove_workspace: Remove the worktree once the cycle finishes.
    :ivar runner: How the engine builds a stage runner. A test replaces this with a stub.
    """

    settings: Settings
    registry: ModelRegistry
    targets: TargetRegistry
    root: Path
    records: RecordStore | None = None
    blobs: BlobStore | None = None
    executor: ActExecutor | None = None
    git: WorkspaceManager | None = None
    forge: Forge | None = None
    feedback: FeedbackChannel | None = None
    use_cache: bool = True
    test_models: bool = False
    concurrency: int = 4
    remove_workspace: bool = False
    runner: Callable[[Stage], StageRunner] = runner_for

    # --- the project record ------------------------------------------------------------

    def project_state(self) -> ProjectState:
        """Read the project record, or build the one the settings describe.

        The maturity in the record wins over the maturity in the settings. A confirmed
        promotion writes the record, and a configuration file that still says 1 must not
        undo it.

        :returns: The project state.
        """
        project_id = self.settings.project.id
        if self.records is not None:
            pk, sk = project_key(project_id)
            found = self.records.get(pk, sk)
            if found is not None:
                return ProjectState.model_validate(found.data)
        return ProjectState(project_id=project_id, maturity=self.settings.project.maturity)

    def save_project(self, state: ProjectState) -> None:
        """Write the project record.

        :param state: The state to store.
        """
        if self.records is None:
            return
        self.records.put(project_record(state))

    # --- the cycle record --------------------------------------------------------------

    def new_cycle(
        self,
        *,
        work_item: WorkItem | None = None,
        dry_run: bool = False,
        cycle_id: str = "",
        maturity: int | None = None,
    ) -> Cycle:
        """Build the cycle record for a new run.

        :param work_item: The Jira issue that supplied the work, when one did.
        :param dry_run: Push nothing and open no pull request.
        :param cycle_id: An explicit id. Empty generates one.
        :param maturity: An explicit maturity. ``None`` reads the project record.
        :returns: The cycle, with no stage record yet.
        """
        state = self.project_state()
        prefix = self.settings.forge.branch_prefix
        identifier = cycle_id or new_cycle_id()
        if work_item is not None:
            branch = work_item.branch or work_item.branch_name(prefix)
        else:
            branch = f"{prefix}{identifier}"
        return Cycle(
            id=identifier,
            project_id=state.project_id,
            maturity=state.maturity if maturity is None else maturity,
            status=CycleStatus.PENDING,
            work_item_key=None if work_item is None else work_item.key,
            dry_run=dry_run,
            branch=branch,
            created_at=_now(),
        )

    def load_cycle(self, cycle_id: str) -> Cycle | None:
        """Read one cycle back, with its stage records.

        The cycle record holds no stage list. The stage records are the queryable copy, so
        storing them twice would only grow the item toward the DynamoDB size limit.

        :param cycle_id: The cycle id.
        :returns: The cycle, or None when the store holds none.
        """
        if self.records is None:
            return None
        pk, sk = cycle_key(cycle_id)
        found = self.records.get(pk, sk)
        if found is None:
            return None
        cycle = Cycle.model_validate(found.data)
        cycle.stages = [
            StageRecord.model_validate(record.data)
            for record in self.records.query(pk, sk_prefix=stage_prefix())
        ]
        return cycle

    def _save_cycle(self, cycle: Cycle) -> None:
        """Write the cycle record.

        :param cycle: The cycle to store.
        """
        if self.records is None:
            return
        pk, sk = cycle_key(cycle.id)
        self.records.put(
            Record(
                pk=pk,
                sk=sk,
                kind=RecordKind.CYCLE,
                data=cycle.model_dump(mode="json", exclude={"stages"}),
                status=cycle.status.value,
            )
        )

    def _save_stage(self, record: StageRecord) -> None:
        """Write one stage record.

        The stage record stays out of the status index. The index answers "which cycles
        need attention", and a stage status would crowd it with rows nobody queries.

        :param record: The stage record to store.
        """
        if self.records is None:
            return
        pk, sk = stage_key(record.cycle_id, record.index, str(record.stage))
        self.records.put(
            Record(pk=pk, sk=sk, kind=RecordKind.STAGE, data=record.model_dump(mode="json"))
        )

    def record_stage(
        self,
        cycle: Cycle,
        stage: Stage,
        outcome: StageOutcome,
        started: dt.datetime,
    ) -> StageRecord:
        """Append one stage record a run outside the four stages produced, and store it.

        The rebase ask writes through here. It runs no stage of the cycle, so nothing else
        appends for it, and the cycle page still has to show what happened. The cycle's
        status and finish time stay as they are, for the reason :meth:`_finish_turn` gives:
        a step a person asked for afterwards must not rewrite the account of the cycle.

        :param cycle: The cycle to add to.
        :param stage: The stage the record names.
        :param outcome: What the run reported.
        :param started: When it started.
        :returns: The record that was added.
        """
        record = self._append(cycle, stage, outcome, started)
        self._save_stage(record)
        return record

    # --- the run -----------------------------------------------------------------------

    def context(
        self,
        cycle: Cycle,
        budget: CycleBudget,
        *,
        work_item: WorkItem | None = None,
        workspace: Workspace | None = None,
        state: CycleState | None = None,
        instruction: str = "",
        turn: int = 0,
        force_push: bool = False,
    ) -> StageContext:
        """Build the context every stage reads.

        :param cycle: The cycle being run.
        :param budget: The cycle ceilings.
        :param work_item: The Jira issue, when one supplied the work.
        :param workspace: The worktree. ``None`` works in :attr:`root`.
        :param state: What the stages hand each other. ``None`` starts empty.
        :param instruction: What a person told the Act run to do. Empty runs the plan.
        :param turn: Which conversational turn this is. Zero is an ordinary cycle run.
        :param force_push: This cycle discarded what the branch held, so its push needs a
            lease. Every other cycle leaves this false.
        :returns: The context.
        """
        return StageContext(
            settings=self.settings,
            registry=self.registry,
            targets=self.targets,
            cycle=cycle,
            budget=budget,
            root=self.root if workspace is None else workspace.path,
            state=CycleState() if state is None else state,
            records=self.records,
            blobs=self.blobs,
            work_item=work_item,
            executor=self.executor,
            git=self.git,
            workspace=workspace,
            forge=self.forge,
            feedback=self.feedback,
            use_cache=self.use_cache,
            test_models=self.test_models,
            concurrency=self.concurrency,
            instruction=instruction,
            turn=turn,
            force_push=force_push,
        )

    def budget_for(self, work_item: WorkItem | None) -> BudgetSettings:
        """Return the ceilings this cycle runs under.

        A person who requeues a failed item may ask for more tokens, and
        ``WorkItem.token_multiplier`` carries that request. The multiplier scales
        ``max_cycle_tokens`` alone. It leaves the dollar ceiling and the run ceilings as
        configured, because a token ceiling is the one that stopped the last attempt.

        The multiplier applies to one cycle. :meth:`sodbreak.jira.queue.WorkQueue.set_status`
        clears it when the lease drops, so a later cycle runs under the configured ceiling
        again.

        :param work_item: The Jira issue, when one supplied the work.
        :returns: The configured budget, scaled when the item asked for it.
        """
        budget = self.settings.budget
        multiplier = None if work_item is None else work_item.token_multiplier
        if not multiplier or multiplier == 1.0:
            return budget
        tokens = int(budget.max_cycle_tokens * multiplier)
        LOGGER.info(
            "work item %s asked for %.1fx tokens, so this cycle gets %d",
            work_item.key if work_item else "?",
            multiplier,
            tokens,
        )
        return budget.model_copy(update={"max_cycle_tokens": tokens})

    def workspace_for(self, cycle: Cycle, work_item: WorkItem | None) -> Workspace | None:
        """Create or adopt the worktree this cycle works in.

        A person may ask this cycle to move the work branch before it starts, and the work
        item carries the request. Two requests exist, and they ask for opposite moves.

        ``refresh_from_origin``
            A person fixed the branch by hand and pushed. The branch moves forward onto
            that commit.

        ``discard_commits``
            A cycle left the branch worse than it found it. The branch resets onto the
            default branch, and every commit on it goes away.

        The order here matters. The worktree comes first, then the reset runs inside it,
        because ``git reset --hard`` moves the checked out branch. One path then covers
        both a fresh worktree and an adopted one.

        Each request applies to one cycle, so this clears both flags the moment the reset
        runs. Without that, an item that blocks on a question and then gets an answer would
        re-enter this method in the middle of its own cycle and reset a second time. For a
        refresh that discards uncommitted work. For a discard it would throw the whole
        cycle away and leave the branch at the default branch.
        :meth:`sodbreak.jira.queue.WorkQueue.set_status` still clears both on release, for
        a cycle that failed before it reached a workspace.

        A discard sets ``Cycle.discarded_commits``, and that one stays set. The branch now
        sits behind the commit origin holds, so every push this cycle makes needs a lease
        until one of them lands. A cycle that blocks on a question before it ever pushed
        would otherwise have its turn refused by git.

        :param cycle: The cycle being run.
        :param work_item: The Jira issue, when one supplied the work.
        :raises GitError: git refused, or a directory is in the way.
        :raises ProtectedBranchError: The branch is the default branch.
        :returns: The workspace, or None when no workspace manager is configured.
        """
        if self.git is None:
            return None
        name = cycle.id if work_item is None else work_item.key
        branch = cycle.branch or f"{self.settings.forge.branch_prefix}{cycle.id}"
        workspace = self.git.add(name, branch)
        if workspace.branch != branch:
            # The claim asked for `{key}/default` and origin already holds the bare legacy
            # branch, which git cannot hold beside it. The workspace took the one that
            # exists, and the cycle and the item both have to say so.
            LOGGER.info("%s works on %s, because origin already holds it", name, workspace.branch)
            cycle.branch = workspace.branch
            if work_item is not None and self.records is not None:
                record_branch(self.records, work_item.key, workspace.branch)
        if work_item is None:
            return workspace
        asked = work_item.discard_commits or work_item.refresh_from_origin
        if work_item.discard_commits:
            LOGGER.info("work item %s asked to discard every commit on %s", name, branch)
            self.git.discard_branch(workspace)
            cycle.discarded_commits = True
        elif work_item.refresh_from_origin:
            LOGGER.info("work item %s asked for the commit origin holds on %s", name, branch)
            self.git.refresh_branch(workspace)
        if asked and self.records is not None:
            clear_reset_flags(self.records, work_item.key)
        return workspace

    def rehydrate(self, ctx: StageContext) -> None:
        """Fill the shared state from the records of an interrupted cycle.

        A resumed cycle starts at the stage that did not finish, and the earlier stages
        left nothing in memory. The Plan stage needs the Improve verdicts and the Act
        stage needs the plan, so both come back from the records.

        :param ctx: The context to fill.
        """
        if self.records is None or not ctx.cycle.stages:
            return
        pk, _ = cycle_key(ctx.cycle.id)
        if not ctx.state.verdicts:
            verdicts = [
                Verdict.model_validate(record.data)
                for record in self.records.query(pk, sk_prefix=verdict_prefix())
            ]
            if verdicts:
                ctx.state.verdicts = verdicts
                ctx.state.scorecard = ImproveStage().scorecard(ctx, verdicts)
        if ctx.state.plan is None:
            _, plan_sk = plan_key(ctx.cycle.id)
            found = self.records.get(pk, plan_sk)
            if found is not None:
                ctx.state.plan = Plan.model_validate(found.data)

    async def run(
        self,
        *,
        cycle: Cycle | None = None,
        work_item: WorkItem | None = None,
        dry_run: bool = False,
    ) -> CycleResult:
        """Run one cycle, from the stage it has not finished to the end.

        A fresh cycle runs all four stages. A cycle that comes in with stage records
        resumes, which is what a worker that restarts needs.

        :param cycle: The cycle to run. ``None`` starts a new one.
        :param work_item: The Jira issue that supplied the work, when one did.
        :param dry_run: Push nothing and open no pull request. A supplied cycle carries
            its own value, so this applies to a new cycle only.
        :raises GitError: The workspace could not be created.
        :returns: What the cycle produced.
        """
        project = self.project_state()
        if cycle is None:
            cycle = self.new_cycle(work_item=work_item, dry_run=dry_run)
        budget = CycleBudget.from_cycle(cycle, self.budget_for(work_item))
        workspace = self.workspace_for(cycle, work_item)
        ctx = self.context(
            cycle,
            budget,
            work_item=work_item,
            workspace=workspace,
            force_push=cycle.discarded_commits,
        )
        self.rehydrate(ctx)

        cycle.status = CycleStatus.RUNNING
        self._save_cycle(cycle)
        outcomes: list[StageOutcome] = []
        while (stage := cycle.next_stage()) is not None:
            outcome = await self._run_stage(ctx, stage, project, budget)
            outcomes.append(outcome)
            self._save_stage(cycle.stages[-1])
            if outcome.status is StageStatus.FAILED or outcome.blocked:
                break

        project = self._settle(ctx, project)
        self._finish(ctx, outcomes)
        self._save_cycle(cycle)
        self._cleanup(ctx)
        LOGGER.info(
            "cycle %s ended %s, %.4f usd, %d tokens",
            cycle.id,
            cycle.status,
            budget.spent.usd,
            budget.spent.total_tokens,
        )
        return CycleResult(cycle=cycle, state=ctx.state, project=project, outcomes=outcomes)

    async def continue_act(
        self,
        cycle: Cycle,
        *,
        instruction: str,
        work_item: WorkItem | None = None,
    ) -> CycleResult:
        """Run one more Act turn on a cycle, from what a person said.

        This is how a person converses with a run. The turn continues the conversation the
        last Act run saved, so the agent reads what it already wrote and what already
        failed. The instruction replaces the built prompt, because the history carries the
        plan already.

        Six things make a turn different from a retry.

        1. It runs Act alone. Improve, Plan, and Observe do not run again.
        2. It does not spend one of ``max_act_runs``. See
           :meth:`~sodbreak.loop.budget.CycleBudget.from_cycle`.
        3. It reads ``budget.turn_tokens`` rather than ``max_cycle_tokens``. See
           :meth:`~sodbreak.loop.budget.CycleBudget.for_turn`.
        4. It writes its own transcript, labeled by the turn number.
        5. It leaves the worktree alone. A person who talks once usually talks twice, and a
           removed worktree would end the conversation.
        6. It does not change the cycle status. See :meth:`_finish_turn`.
        7. It pushes with a lease when the cycle discarded the branch, because a cycle that
           blocked before it ever pushed still sits behind the commit origin holds.

        The dollar ceiling still holds, and so does the turn token ceiling. A turn with
        nothing left is refused, and the stage record names the ceiling that stopped it.

        :param cycle: The cycle to continue. It needs a stored plan, which
            :meth:`rehydrate` reads back.
        :param instruction: What the person told the run to do.
        :param work_item: The Jira issue, when one supplied the work.
        :raises GitError: The worktree could not be adopted.
        :returns: What the turn produced.
        """
        project = self.project_state()
        budget = CycleBudget.for_turn(cycle, self.budget_for(work_item))
        workspace = self.workspace_for(cycle, work_item)
        ctx = self.context(
            cycle,
            budget,
            work_item=work_item,
            workspace=workspace,
            instruction=instruction,
            turn=next_turn(cycle),
            force_push=cycle.discarded_commits,
        )
        self.rehydrate(ctx)

        was = cycle.status
        cycle.status = CycleStatus.RUNNING
        self._save_cycle(cycle)
        LOGGER.info("cycle %s starts turn %d: %s", cycle.id, ctx.turn, instruction)
        outcome = await self._run_stage(ctx, Stage.ACT, project, budget)
        self._save_stage(cycle.stages[-1])
        self._finish_turn(ctx, outcome, was)
        self._save_cycle(cycle)
        return CycleResult(cycle=cycle, state=ctx.state, project=project, outcomes=[outcome])

    async def _run_stage(
        self,
        ctx: StageContext,
        stage: Stage,
        project: ProjectState,
        budget: CycleBudget,
    ) -> StageOutcome:
        """Run one stage, charge the budget, and append the stage record.

        A stage that raises ends the cycle rather than the worker. An unattended loop that
        dies on one bad target stops doing every other target too, which is the worse
        failure.

        :param ctx: The context the stage reads.
        :param stage: The stage to run.
        :param project: The project state, which decides the cache flag.
        :param budget: The cycle ceilings.
        :returns: What the stage reported.
        """
        started = _now()
        allowance = budget.remaining_tokens()
        reason = budget.overspend()
        if reason is not None:
            outcome = StageOutcome.failed(reason)
        else:
            ctx.use_cache = self.use_cache and not (
                stage is Stage.OBSERVE and needs_fresh_scoring(project, self.settings.project)
            )
            try:
                outcome = await self.runner(stage).run(ctx)
            except Exception as exc:
                LOGGER.exception("the %s stage of cycle %s raised", stage, ctx.cycle.id)
                outcome = StageOutcome.failed(
                    f"the {stage} stage raised {type(exc).__name__}: {exc}"
                )
        budget.record(outcome.usage)
        self._append(ctx.cycle, stage, outcome, started, token_limit=allowance)
        return outcome

    @staticmethod
    def _append(
        cycle: Cycle,
        stage: Stage,
        outcome: StageOutcome,
        started: dt.datetime,
        *,
        token_limit: int | None = None,
    ) -> StageRecord:
        """Add one stage record to the cycle.

        The record appends. See the module docstring on why it never replaces.

        :param cycle: The cycle to add to.
        :param stage: The stage that ran.
        :param outcome: What it reported.
        :param started: When it started.
        :param token_limit: The tokens the stage was allowed, which is what the cycle had
            left when it began. ``StageRecord.hit_token_limit`` needs this, because a stage
            that reached its ceiling returns normally and records nothing else about it.
        :returns: The record that was added.
        """
        record = StageRecord(
            cycle_id=cycle.id,
            index=len(cycle.stages),
            stage=stage,
            status=outcome.status,
            started_at=started,
            finished_at=_now(),
            usage=outcome.usage,
            blob_keys=dict(outcome.blob_keys),
            summary=outcome.summary,
            error=outcome.error,
            token_limit=token_limit,
            unverified=outcome.unverified,
            conversation_id=outcome.conversation_id,
        )
        cycle.stages.append(record)
        return record

    def _settle(self, ctx: StageContext, project: ProjectState) -> ProjectState:
        """Move the project state on, when the Observe stage produced a scorecard.

        A cycle that failed before Observe changes no streak. A cycle that scored nothing
        proves nothing, so the streaks hold.

        :param ctx: The context the stages wrote to.
        :param project: The project state before the cycle.
        :returns: The project state after it.
        """
        card = ctx.state.observed
        record = ctx.cycle.stage_record(Stage.OBSERVE)
        if card is None or record is None or record.status is not StageStatus.DONE:
            return project
        moved = advance_project(project, card, self.settings.project, cycle_id=ctx.cycle.id)
        self.save_project(moved)
        return moved

    @staticmethod
    def _finish(ctx: StageContext, outcomes: list[StageOutcome]) -> None:
        """Close the cycle record out.

        :param ctx: The context the stages wrote to.
        :param outcomes: What each stage reported, in run order.
        """
        cycle = ctx.cycle
        if ctx.state.pull_request_url:
            cycle.pull_request_url = ctx.state.pull_request_url
        if ctx.workspace is not None:
            cycle.branch = ctx.workspace.branch
        if any(outcome.blocked for outcome in outcomes):
            cycle.status = CycleStatus.BLOCKED
            return
        if any(outcome.status is StageStatus.FAILED for outcome in outcomes):
            cycle.status = CycleStatus.FAILED
        elif cycle.next_stage() is None:
            cycle.status = CycleStatus.DONE
        else:  # pragma: no cover - the loop only exits on a failure, a block, or the end
            cycle.status = CycleStatus.RUNNING
            return
        cycle.finished_at = _now()

    @staticmethod
    def _finish_turn(ctx: StageContext, outcome: StageOutcome, was: CycleStatus) -> None:
        """Close one turn out without rewriting the cycle it continued.

        :meth:`_finish` reads the outcomes of a whole cycle, so handing it one turn makes
        that turn speak for every stage. A refused turn then marked a finished cycle
        ``failed`` and moved its ``finished_at``, which destroyed the record of a cycle that
        had succeeded. Asking a question must not rewrite the answer to an earlier one.

        So a turn restores the status the cycle already held. The turn's own account lives
        on its stage record and on its
        :class:`~sodbreak.models.cycle.Continuation` record, which is where the person who
        asked reads it.

        One outcome still moves the cycle. A blocked turn means the agent waits on an
        approval, and a cycle that waits on a person is genuinely blocked. Answering the
        question resumes it.

        :param ctx: The context the turn wrote to.
        :param outcome: What the turn reported.
        :param was: The status the cycle held before the turn started.
        """
        cycle = ctx.cycle
        if ctx.state.pull_request_url:
            cycle.pull_request_url = ctx.state.pull_request_url
        if ctx.workspace is not None:
            cycle.branch = ctx.workspace.branch
        cycle.status = CycleStatus.BLOCKED if outcome.blocked else was

    def _cleanup(self, ctx: StageContext) -> None:
        """Remove the worktree, when the configuration asks and the cycle finished.

        :param ctx: The context the stages wrote to.
        """
        if not self.remove_workspace or self.git is None or ctx.workspace is None:
            return
        if ctx.cycle.status is not CycleStatus.DONE:
            LOGGER.info(
                "cycle %s ended %s, so the worktree stays for a person to read",
                ctx.cycle.id,
                ctx.cycle.status,
            )
            return
        self.git.remove(ctx.workspace)
