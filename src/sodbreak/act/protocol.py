"""The seam between the cycle engine and whatever writes the code.

The Act stage is the one place sodbreak gives a model tools. It is also the part most
likely to break, because ``pydantic-ai-harness`` is Alpha and its own documentation says
the API may move between minor releases. So the engine never imports the harness. It
imports :class:`ActExecutor`, and one implementation sits behind it.

Three properties of this contract carry the design.

The request names the work, not the tools
    :class:`ActRequest` holds the cycle id, the working tree, the plan, and the ceilings. It
    names no capability and no model. An executor picks those, so a dry run needs no
    container and a future executor needs no change here.

The result reports what the executor saw, and nothing else
    An executor knows what the model said, what it spent, and which tools it called. It
    does not know what the diff looks like, because git is not its job. The engine asks
    :class:`~sodbreak.forges.workspace.WorkspaceManager` for the changed files, the diff,
    and the commits. So :mod:`sodbreak.act` imports nothing from :mod:`sodbreak.forges`.

An approval request is data, not a prompt
    The harness raises ``ApprovalRequired`` for a command on its ask list. Unhandled, that
    request lands in ``DeferredToolRequests``. The executor turns each one into an
    :class:`ActQuestion`, and the engine writes it to the question queue. A person then
    answers in the web UI or in a Jira comment. Nothing waits on a terminal.

:var ACTOR_ROLE: The ``[models]`` key the Act stage reads. The role sits here rather than in
    an executor, because the engine needs the name too. It credits that model as a commit
    co-author, and no executor reports which model ran. See :mod:`sodbreak.llm.authors`.
:var REPAIRER_ROLE: The ``[models]`` key the repair pass reads. It sits beside
    :data:`ACTOR_ROLE` for the same reason, and it falls back to it when the table holds no
    such key.
:var REBASER_ROLE: The ``[models]`` key a conflicting rebase reads, with the same fallback.
:var ALL_STEPS: What an empty :attr:`ActRequest.step_ids` means, for a reader of a log line.

:class:`~sodbreak.models.cycle.ActUnverified` is re-exported here, because an executor
builds one and the engine reads it. It is declared in :mod:`sodbreak.models.cycle` so that
:class:`~sodbreak.models.cycle.StageRecord` can carry one without importing this module.
"""

from __future__ import annotations

import datetime as dt
import enum
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field

from sodbreak.models.cycle import ActUnverified
from sodbreak.models.usage import Usage

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from pathlib import Path

    from pydantic_ai import DeferredToolResults
    from pydantic_ai.usage import UsageLimits

    from sodbreak.models.plan import Plan, PlanStep

__all__ = [
    "ACTOR_ROLE",
    "ALL_STEPS",
    "REBASER_ROLE",
    "REPAIRER_ROLE",
    "ActError",
    "ActEvent",
    "ActExecutor",
    "ActQuestion",
    "ActRequest",
    "ActResult",
    "ActStepOutcome",
    "ActStepStatus",
    "ActUnverified",
    "SandboxUnavailableError",
    "StopReason",
]

#: The ``[models]`` key the Act stage reads. The engine resolves it to credit the model in a
#: commit trailer, and an executor resolves it to build the agent.
ACTOR_ROLE = "actor"

#: The ``[models]`` key the repair pass reads. A table with no such key falls back to
#: :data:`ACTOR_ROLE`, so the pass runs for a deployment that never configured it.
REPAIRER_ROLE = "repairer"

#: The ``[models]`` key the rebase ask reads when a rebase conflicts. It falls back to
#: :data:`ACTOR_ROLE` the same way, and for the same reason.
REBASER_ROLE = "rebaser"

#: A request with no step ids runs the whole plan. The constant names that for a reader.
ALL_STEPS = "all"


class ActError(RuntimeError):
    """The Act stage could not run.

    This covers a missing working tree, a plan with no runnable step, and a capability list
    the harness refused. It does not cover a model that did poor work. A weak answer is a
    result, and the Observe stage judges it.
    """


class SandboxUnavailableError(ActError):
    """The configured sandbox is not installed, or it is not reachable.

    ``KubernetesSandbox`` needs the ``kubernetes`` extra, which pulls a gRPC stack. A
    missing extra raises an ``ImportError`` deep inside the harness, so this wraps it with
    the command that fixes it.

    :mod:`sodbreak.act.sandbox` reports the same fault for a host that holds no sandbox
    image, and ``sodbreak worker`` raises this error at startup rather than one cycle
    later. Both faults stop every Act run, and both name one command that repairs them.
    """


class ActStepStatus(enum.StrEnum):
    """How one plan step ended."""

    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"
    BLOCKED = "blocked"


class StopReason(enum.StrEnum):
    """Why one Act run stopped.

    ``LIMIT`` is not a failure. ``WrapUpAtLimits`` asks the model to finish cleanly when a
    ceiling comes close, so a run that stops on a limit still returns usable work.
    """

    FINISHED = "finished"
    LIMIT = "limit"
    BLOCKED = "blocked"
    ERROR = "error"


class ActEvent(BaseModel):
    """One line of the Act transcript.

    The engine writes these to the blob store as JSON Lines, in the same shape a council
    transcript uses. So one reader serves both.
    """

    type: str = Field(min_length=1)
    at: dt.datetime
    payload: dict[str, Any] = Field(default_factory=dict)

    def to_jsonl(self) -> str:
        """Render the event as one line of JSON.

        :returns: One line, with no trailing newline.
        """
        return self.model_dump_json()


class ActQuestion(BaseModel):
    """An approval the run needs before it can go on.

    :attr:`tool_call_id` is what makes an answer applicable. The harness matches a deferred
    result to its request by that id, so a question that loses it cannot be answered.
    """

    tool_call_id: str = Field(min_length=1)
    tool_name: str = Field(default="")
    text: str = Field(min_length=1)
    arguments: dict[str, Any] = Field(default_factory=dict)
    step_id: str | None = None

    def summary(self) -> str:
        """Render the one line a person reads in the question queue.

        :returns: The tool name and the request text.
        """
        if not self.tool_name:
            return self.text
        return f"{self.tool_name}: {self.text}"


class ActStepOutcome(BaseModel):
    """What happened to one plan step.

    The executor reports one of these per step it was asked to run. A model that silently
    skipped a step still produces a record, because the engine fills the gaps.
    """

    step_id: str = Field(min_length=1)
    status: ActStepStatus = ActStepStatus.SKIPPED
    summary: str = Field(default="")
    error: str | None = None
    changed_files: list[str] = Field(
        default_factory=list,
        description="Files the model said it changed. A hint. The engine trusts git instead.",
    )

    def succeeded(self) -> bool:
        """Report whether this step finished its work.

        :returns: True when the status is ``DONE``.
        """
        return self.status is ActStepStatus.DONE


@dataclass(slots=True)
class ActRequest:
    """One Act run, from the engine's side.

    A dataclass rather than a pydantic model, because :attr:`limits` is a pydantic-ai
    object and :attr:`root` is a live path. Neither needs to serialize, and both would need
    an arbitrary type escape hatch.

    :ivar cycle_id: The cycle this run belongs to.
    :ivar root: The working tree on the host. The sandbox mounts it at
        ``act.working_dir``.
    :ivar plan: The plan the meta council wrote.
    :ivar step_ids: The steps to run. Empty runs every step. See :data:`ALL_STEPS`.
    :ivar work_item_key: The Jira issue that supplied the work, when one did.
    :ivar branch: The work branch. The agent commits here and never pushes.
    :ivar guidance: The target text the steps advance. The prompt carries it, so the model
        reads the policy rather than guessing it.
    :ivar dry_run: Change nothing outside the working tree, and make no model call.
    :ivar limits: The per run ceiling from :mod:`sodbreak.loop.budget`.
    :ivar attempt: Which attempt this is, counting from zero. A retry gets a fresh id.
    :ivar conversation_id: The conversation this run continues. ``None`` starts one under
        :meth:`run_id`. See :class:`~sodbreak.act.conversations.BlobConversationStore`.
    :ivar instruction: What a person told the run to do. A value here replaces the built
        prompt, because the history already carries the task.
    :ivar history: What a person rejected on earlier cycles of this issue, rendered as one
        line per rejection. :func:`~sodbreak.act.harness.act_prompt` carries it between the
        issue and the plan, so the agent reads the notes the plan was written against.
    :ivar deferred_tool_results: The approvals a person answered. The executor passes them
        to ``agent.run``, so the run goes on from the tool call rather than from zero.
    :ivar turn: Which conversational turn this is, counting from zero. A turn above zero
        writes its own transcript beside the Act transcript.
    """

    cycle_id: str
    root: Path
    plan: Plan
    step_ids: list[str] = field(default_factory=list)
    work_item_key: str | None = None
    branch: str = ""
    guidance: str = ""
    dry_run: bool = False
    limits: UsageLimits | None = None
    attempt: int = 0
    conversation_id: str | None = None
    instruction: str = ""
    history: str = ""
    deferred_tool_results: DeferredToolResults | None = None
    turn: int = 0

    def steps(self) -> list[PlanStep]:
        """Return the steps this run has to carry out, in plan order.

        An unknown step id raises rather than passing quietly. A run that silently dropped
        a step would report success for work nobody did.

        :raises ActError: :attr:`step_ids` names a step the plan does not hold.
        :returns: The steps, in the order the plan lists them.
        """
        if not self.step_ids:
            return list(self.plan.steps)
        wanted = set(self.step_ids)
        known = {step.id for step in self.plan.steps}
        missing = sorted(wanted - known)
        if missing:
            raise ActError(f"the plan holds no step named {missing}. Steps: {sorted(known)}")
        return [step for step in self.plan.steps if step.id in wanted]

    def run_id(self) -> str:
        """Build the id this run records its transcript under.

        The id is deterministic, so a resumed run writes over its own transcript rather
        than adding a second one. A conversational turn gets its own id, so the turn a
        person started sits beside the Act transcript rather than over it.

        :returns: The run id.
        """
        if self.turn:
            return f"{self.cycle_id}-act-c{self.turn}"
        if self.attempt:
            return f"{self.cycle_id}-act-r{self.attempt}"
        return f"{self.cycle_id}-act"


@dataclass(slots=True)
class ActResult:
    """What one Act run produced.

    Build this through an executor. Every field reports something the executor itself
    observed, which is why the diff and the commits are absent. See the module docstring.

    :ivar cycle_id: The cycle this run belonged to.
    :ivar executor: Which implementation ran, for a log line and the dashboard.
    :ivar output: The model's closing message.
    :ivar usage: What the run cost.
    :ivar steps: One outcome per requested step.
    :ivar events: The transcript, in order.
    :ivar tool_calls: The tool names the model called, in order, with repeats.
    :ivar questions: The approvals the run still waits on.
    :ivar stopped: Why the run stopped.
    :ivar error: The failure message, when the run raised.
    :ivar dry_run: The run made no model call and changed nothing.
    :ivar unverified: Set when the run edited code and got no check to pass. The Act stage
        commits nothing on that path. ``None`` means the gate was satisfied, or that the
        run edited nothing.
    :ivar conversation_id: The conversation this run saved its messages under. A later run
        passes it back on :attr:`ActRequest.conversation_id` to continue from here.
        ``None`` means nothing was saved, which a dry run and a failed save both do.
    :ivar repair_model: The model a repair pass ran on, when one ran. The Act stage credits
        it as a commit co-author, because a repair pass that cleared the gate wrote part of
        what commits. An empty string means no pass ran, so nothing gets credited for work
        nobody did. See :mod:`sodbreak.llm.authors`.
    """

    cycle_id: str
    executor: str = ""
    output: str = ""
    usage: Usage = field(default_factory=Usage)
    steps: list[ActStepOutcome] = field(default_factory=list)
    events: list[ActEvent] = field(default_factory=list)
    tool_calls: list[str] = field(default_factory=list)
    questions: list[ActQuestion] = field(default_factory=list)
    stopped: StopReason = StopReason.FINISHED
    error: str | None = None
    dry_run: bool = False
    unverified: ActUnverified | None = None
    conversation_id: str | None = None
    repair_model: str = ""

    @property
    def blocked(self) -> bool:
        """Report whether a person has to answer before the run can go on.

        :returns: True while the run holds an unanswered approval.
        """
        return bool(self.questions)

    @property
    def succeeded(self) -> bool:
        """Report whether the run finished its work.

        A blocked run has not failed, and it has not succeeded either. It waits.

        An unverified run has failed, whatever the model reported. The model's own account
        of its work is not evidence that the work passes a check, and this gate exists
        because one observed run reported every step done and broke the linter.

        :returns: True when nothing raised, nothing blocked, every check the run ran
            passed, and no step failed.
        """
        if self.error is not None or self.blocked or self.unverified is not None:
            return False
        return all(step.status is not ActStepStatus.FAILED for step in self.steps)

    def failed_steps(self) -> list[ActStepOutcome]:
        """List the steps that did not finish.

        :returns: The failed outcomes, in the order they were reported.
        """
        return [step for step in self.steps if step.status is ActStepStatus.FAILED]

    def summary(self) -> str:
        """Render the one line the stage record carries.

        :returns: A short sentence for the dashboard.
        """
        done = sum(1 for step in self.steps if step.succeeded())
        parts = [f"{done}/{len(self.steps)} steps", f"{len(self.tool_calls)} tool calls"]
        if self.questions:
            parts.append(f"{len(self.questions)} waiting on a person")
        if self.unverified is not None:
            parts.append(f"unverified ({self.unverified.summary()})")
        if self.stopped is not StopReason.FINISHED:
            parts.append(f"stopped: {self.stopped}")
        return ", ".join(parts)

    def transcript_jsonl(self) -> str:
        """Render the transcript as JSON Lines.

        :returns: One JSON object per line, with a trailing newline.
        """
        return "".join(f"{event.to_jsonl()}\n" for event in self.events)


@runtime_checkable
class ActExecutor(Protocol):
    """Whatever carries out one plan inside one working tree.

    One method and one name. The narrow surface is the point: this Protocol is the blast
    wall around an Alpha dependency, and a wide interface would leak the harness API into
    the engine.
    """

    #: Which implementation this is, recorded on the result.
    name: str

    async def run(self, request: ActRequest) -> ActResult:
        """Carry out the requested steps.

        An implementation returns a result for a model that worked badly. It raises only
        when the run could not start.

        :param request: The work, the working tree, and the ceilings.
        :raises ActError: The run could not start.
        :returns: What the run produced.
        """
        ...
