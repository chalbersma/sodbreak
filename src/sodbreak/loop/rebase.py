"""The rebase ask: move a finished work branch onto the default branch.

A pull request that sat for a week falls behind the default branch, and a reviewer asks for
a rebase before merging. Nobody wants to do that by hand for an agent's branch, so a person
asks the cycle for one from its page, and :class:`RebaseRun` does it in the worker.

The run is platform code around one narrow agent. git fetches, fast forwards, rebases, and
pushes. The agent is asked one question per conflicting commit: what should these files
say. :mod:`sodbreak.act.rebase` holds that agent. Keeping the rebase itself out of the
agent's hands is the point, because a model with ``git rebase`` in its shell can rewrite
history, and the push that follows carries a lease rather than a bare force for the same
reason every discard push does.

Six decisions in here are worth stating.

The worktree is adopted, not rebuilt
    A rebase works on the branch the cycle left, so the run adopts the cycle's worktree the
    way a turn does. A removed worktree comes back from the mirror at the branch tip.

A person's own commits ride along
    The run fetches first and fast forwards onto what origin holds, so a commit a person
    pushed by hand is part of what gets rebased rather than something the forced push would
    delete. The run records each one as a foreign commit, and the weekly summary names them.

A worktree that diverged from origin refuses
    A local commit origin lacks has no safe fate in a rebase. The fast forward refuses it,
    the run reports why, and the branch is as it was.

Each conflicting commit gets one round
    git stops on the first conflicting commit, the agent resolves those files, the platform
    stages and continues, and git may stop again on the next. :data:`MAX_ROUNDS` bounds the
    loop, and every round carries its own ceiling.

A rebase that cannot finish is abandoned whole
    An unresolvable conflict, an exhausted budget, a marker the agent left in a file, or a
    round that raised all end the same way. ``git rebase --abort`` puts the branch back,
    and the record says why. A half rebased branch is worse than an unrebased one.

A finished rebase pushes with a lease
    The rebased branch sits behind no commit, but its history differs from what origin
    holds, so the push is a non fast forward. It carries ``--force-with-lease`` on the sha
    origin held at the fetch, exactly as a discard push does, so a commit pushed in the
    meantime stops it rather than disappearing.

:var MAX_ROUNDS: How many conflicting commits one rebase resolves before giving up.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from sodbreak.act.protocol import ActEvent
from sodbreak.forges.workspace import GitError
from sodbreak.logging import get_logger
from sodbreak.loop.budget import rebase_limits
from sodbreak.loop.stages import StageOutcome
from sodbreak.models.cycle import CycleStatus, Stage, StageStatus
from sodbreak.models.usage import Usage
from sodbreak.storage.keys import transcript_blob_key

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from pathlib import Path

    from pydantic_ai.usage import UsageLimits

    from sodbreak.act.rebase import ResolverOutcome
    from sodbreak.forges.workspace import Commit, Workspace
    from sodbreak.loop.engine import CycleEngine
    from sodbreak.models.cycle import Cycle, StageRecord
    from sodbreak.models.work import WorkItem

__all__ = ["MAX_ROUNDS", "RebaseResult", "RebaseRun", "Resolver"]

LOGGER = get_logger(__name__)

#: How many conflicting commits one rebase resolves before giving up. A branch with more
#: conflicting commits than this is a branch a person should rebase by hand.
MAX_ROUNDS = 5


class Resolver(Protocol):
    """What the run asks when git stops on a conflict.

    :class:`sodbreak.act.rebase.ConflictResolver` is the implementation. A test passes
    something that edits the files itself, so the git flow is covered with no model.
    """

    async def resolve(
        self,
        root: Path,
        conflicted: list[str],
        *,
        branch: str,
        run_id: str,
        limits: UsageLimits | None,
        foreign: list[Commit] | None = None,
        now: dt.datetime,
    ) -> ResolverOutcome:
        """Resolve the files git left in conflict, and report what happened."""
        ...

    def is_test(self) -> bool:
        """Report whether the resolver answers with a test model."""
        ...


@dataclass(slots=True)
class RebaseResult:
    """What one rebase ask produced.

    :ivar run_id: The id the transcript and the scratch paths carry.
    :ivar foreign: The commits a person pushed by hand, which rode along.
    :ivar conflicted: Every file any round found in conflict, in name order.
    :ivar rounds: How many conflict resolving rounds ran.
    :ivar rebased: Whether the branch now sits on the default branch.
    :ivar pushed: Whether origin holds the rebased branch.
    :ivar error: Why the rebase was abandoned, when it was.
    :ivar usage: What the rounds spent together.
    :ivar model: The model that resolved conflicts, or empty when none was asked.
    :ivar events: The transcript.
    :ivar record: The stage record the run wrote, when it wrote one.
    """

    run_id: str
    foreign: list[Commit] = field(default_factory=list)
    conflicted: list[str] = field(default_factory=list)
    rounds: int = 0
    rebased: bool = False
    pushed: bool = False
    error: str | None = None
    usage: Usage = field(default_factory=Usage)
    model: str = ""
    events: list[ActEvent] = field(default_factory=list)
    record: StageRecord | None = None

    @property
    def failed(self) -> bool:
        """Report whether the rebase was abandoned.

        :returns: True when an error is recorded.
        """
        return self.error is not None

    def summarize(self) -> str:
        """Render the one line the ask record and the log carry.

        :returns: The summary.
        """
        if self.error is not None:
            return f"the rebase was abandoned: {self.error}"
        foreign = (
            f", {len(self.foreign)} commit(s) a person pushed rode along" if self.foreign else ""
        )
        if self.rounds:
            return (
                f"rebased after resolving {len(self.conflicted)} file(s) in {self.rounds} "
                f"round(s){foreign}, and pushed"
            )
        return f"rebased with no conflict{foreign}, and pushed"


@dataclass(slots=True)
class RebaseRun:
    """Rebase one cycle's branch onto the default branch, resolving what conflicts.

    :ivar engine: The cycle engine, for the worktree, the stores, and the settings.
    :ivar resolver: What answers a conflict. ``None`` abandons the first conflict.
    :ivar dry_run: Push nothing. The rebase still runs and the record still says so.
    """

    engine: CycleEngine
    resolver: Resolver | None = None
    dry_run: bool = False

    async def run(self, cycle: Cycle, item: WorkItem | None) -> RebaseResult:
        """Rebase the branch, record the outcome on the cycle, and say what happened.

        :param cycle: The cycle whose branch moves. It has to be finished.
        :param item: The stored issue, which names the worktree.
        :returns: What the run produced. A refusal is a result with an error, never a raise.
        """
        now = _now()
        result = RebaseResult(run_id=f"rebase-{now:%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:6]}")
        git = self.engine.git
        if git is None:
            result.error = "this worker runs no git, so it cannot rebase"
            return result
        if cycle.status is not CycleStatus.DONE:
            result.error = f"cycle {cycle.id} reads {cycle.status.value}. A rebase needs done"
            return result
        try:
            workspace = self.engine.workspace_for(cycle, item)
        except GitError as exc:
            result.error = f"the worktree could not be adopted: {exc}"
            return result
        if workspace is None:  # pragma: no cover - git is not None, so a workspace exists
            result.error = "no worktree exists for this cycle"
            return result
        try:
            await self._rebase(workspace, result, now)
        except GitError as exc:
            result.error = str(exc)
            self._abort(git, workspace)
        self._record(cycle, result, now)
        return result

    async def _rebase(self, workspace: Workspace, result: RebaseResult, now: dt.datetime) -> None:
        """Carry out the rebase, filling the result as it goes.

        :param workspace: The adopted worktree.
        :param result: The result to fill.
        :param now: The time the transcript events carry.
        :raises GitError: git refused a step, and the caller abandons the rebase.
        """
        git = self.engine.git
        assert git is not None
        git.refresh()
        result.foreign = git.foreign_commits(workspace)
        for commit in result.foreign:
            LOGGER.info(
                "the branch %s carries a commit %s pushed by hand: %s",
                workspace.branch,
                commit.author,
                commit.subject,
            )
        git.fast_forward(workspace)
        result.events.append(
            ActEvent(
                type="rebase_start",
                at=now,
                payload={
                    "branch": workspace.branch,
                    "onto": self.engine.settings.forge.default_branch,
                    "foreign": [
                        {"sha": commit.sha, "author": commit.author, "subject": commit.subject}
                        for commit in result.foreign
                    ],
                },
            )
        )
        conflicted = git.rebase_onto_base(workspace)
        while conflicted:
            if self.resolver is None:
                result.error = f"{len(conflicted)} file(s) conflict and no resolver is configured"
                self._abort(git, workspace)
                return
            limits = rebase_limits(self.engine.settings, test_models=self.resolver.is_test())
            if limits is None:
                result.error = (
                    f"{len(conflicted)} file(s) conflict and budget.rebase_run_usd is zero"
                )
                self._abort(git, workspace)
                return
            if result.rounds >= MAX_ROUNDS:
                result.error = (
                    f"the rebase conflicted on more than {MAX_ROUNDS} commits, which is a "
                    "branch a person should rebase by hand"
                )
                self._abort(git, workspace)
                return
            result.rounds += 1
            result.conflicted = sorted(set(result.conflicted) | set(conflicted))
            outcome = await self.resolver.resolve(
                workspace.path,
                conflicted,
                branch=workspace.branch,
                run_id=f"{result.run_id}-{result.rounds}",
                limits=limits,
                foreign=result.foreign,
                now=now,
            )
            result.events.extend(outcome.events)
            result.usage = result.usage + outcome.usage
            result.model = outcome.model or result.model
            if outcome.error is not None:
                result.error = outcome.error
                self._abort(git, workspace)
                return
            try:
                conflicted = git.rebase_continue(workspace)
            except GitError as exc:
                # A marker left in a file, or a resolution git could not take. The agent
                # cannot talk its way past this check, which is why the platform runs it.
                result.error = f"the resolution could not be continued: {exc}"
                self._abort(git, workspace)
                return
        result.rebased = True
        if self.dry_run:
            LOGGER.info("the rebase of %s is a dry run, so nothing is pushed", workspace.branch)
            return
        git.push(workspace, force=True)
        result.pushed = True
        result.events.append(
            ActEvent(
                type="rebase_pushed",
                at=now,
                payload={"branch": workspace.branch, "rounds": result.rounds},
            )
        )

    @staticmethod
    def _abort(git: object, workspace: Workspace) -> None:
        """Put the branch back, and never raise doing it.

        :param git: The workspace manager.
        :param workspace: The worktree.
        """
        from sodbreak.forges.workspace import WorkspaceManager

        assert isinstance(git, WorkspaceManager)
        if not git.rebase_in_progress(workspace):
            return
        try:
            git.rebase_abort(workspace)
        except GitError as exc:
            LOGGER.warning("the rebase of %s could not be aborted: %s", workspace.branch, exc)

    def _record(self, cycle: Cycle, result: RebaseResult, started: dt.datetime) -> None:
        """Write the stage record and the transcript, so the cycle page shows the rebase.

        :param cycle: The cycle.
        :param result: What the run produced.
        :param started: When it started.
        """
        if result.error is not None:
            result.events.append(
                ActEvent(type="rebase_abandoned", at=_now(), payload={"reason": result.error})
            )
        blob_keys: dict[str, str] = {}
        if self.engine.blobs is not None and result.events:
            key = transcript_blob_key(cycle.id, result.run_id)
            self.engine.blobs.put_text(
                key,
                "\n".join(event.to_jsonl() for event in result.events) + "\n",
                "application/x-ndjson",
            )
            blob_keys["rebase"] = key
        outcome = StageOutcome(
            status=StageStatus.FAILED if result.failed else StageStatus.DONE,
            summary=result.summarize(),
            usage=result.usage,
            blob_keys=blob_keys,
            error=result.error,
        )
        result.record = self.engine.record_stage(cycle, Stage.REBASE, outcome, started)


def _now() -> dt.datetime:
    """Return the current time, with a zone attached.

    :returns: The current UTC time.
    """
    return dt.datetime.now(tz=dt.UTC)
