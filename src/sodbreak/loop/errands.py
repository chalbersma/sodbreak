"""The work kinds that are not a cycle.

A cycle is Improve, Plan, Act, Observe, and it ends in a pull request. Three Jira labels ask
for something else, and this module runs all three. See
:class:`~sodbreak.models.work.WorkKind`.

``sb:ops``
    Use the application rather than change it. :class:`OpsRun` answers. The errand reads a
    read only checkout, runs allowlisted commands, and posts what it found as a Jira comment.

``sb:ticket``
    Decide or research a topic, then file one Jira issue per piece of work it needs.
    :class:`PlanningRun` answers. Each child hangs under the same epic and carries a
    ``causes`` link back to the source, so each becomes ordinary cycle work.

``sb:report``
    Decide or research a topic, then write a markdown report. :class:`PlanningRun` answers
    that one too. The report goes to the blob store and onto the issue page.

**One phase, not four.** An errand runs one agent and then delivers. There is no scoring, no
plan, no commit and no pull request, so there is no cycle record either. That is the whole
reason this module exists rather than a fifth stage: a stage would need a cycle to hang off,
and a cycle that ran one stage out of four would sit on the cycles page misreporting itself
for as long as anybody kept the record.

**Everything that bounds the Act stage bounds an errand.** The capability list comes from
:func:`~sodbreak.act.harness.build_capabilities` with ``read_only`` set, so the command
allowlist, the operator denylist, ``PromptInjectionDefender``, ``ToolBudgets`` and
``DetectLoops`` are the same objects with the same configuration. Two things change. The
working tree mounts ``:ro`` and the write tools go away. An errand has nothing to write, and
a model offered a tool it cannot use spends its allowance finding that out.

**:class:`~sodbreak.act.harness.HarnessExecutor` is not reused, and the capability list is.**
That executor takes an :class:`~sodbreak.act.protocol.ActRequest`, which requires a plan, and
it reports one outcome per plan step and runs a repair pass when the verification gate is
unsatisfied. An errand has no plan, no step, and nothing for the gate to judge. Satisfying
that interface would mean inventing a one step plan per errand, so these runners build their
own agent and share the part that is worth sharing.

**A deferred approval blocks the issue and the errand does not resume.** The harness may ask
to run a command outside the allowlist, and that question goes to the same
:class:`~sodbreak.jira.feedback.FeedbackChannel` a cycle uses. The work item then goes
``BLOCKED`` and keeps its lease, exactly as a blocked cycle does. What does not happen is a
resume. The next claim runs the errand again from the start, because an errand is one phase
and re-reading a repository costs far less than the resume path a four stage cycle needs.
A person answering an approval is answering for the next run.

**A failure to deliver is reported, not raised.** A planning run that files three issues and
then cannot link the third keeps all three. The issues are the work and the links are the
trail, and throwing away filed work to keep a record tidy is the wrong trade. Each partial
failure lands in :attr:`ErrandResult.notes`, and the worker logs them.

:var ERRAND_PREFIX: What an errand run id starts with, so a blob listing reads at a glance.
"""

from __future__ import annotations

import datetime as dt
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field
from pydantic_ai import Agent, DeferredToolRequests, capture_run_messages
from pydantic_ai.exceptions import AgentRunError, UsageLimitExceeded

from sodbreak.act.harness import (
    ACTOR_ROLE,
    OPS_INSTRUCTIONS,
    PLANNING_INSTRUCTIONS,
    build_capabilities,
    ops_prompt,
    planning_prompt,
    shell_rules,
    tool_calls_in,
)
from sodbreak.act.protocol import ActError
from sodbreak.jira.client import JiraError
from sodbreak.jira.links import causes_link, child_draft
from sodbreak.llm.usage import usage_from_run
from sodbreak.logging import get_logger
from sodbreak.loop.budget import act_limits
from sodbreak.models.usage import Usage
from sodbreak.models.work import QuestionKind, WorkKind
from sodbreak.storage.base import StorageError
from sodbreak.storage.keys import report_blob_key

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Sequence

    from pydantic_ai.usage import UsageLimits

    from sodbreak.config import Settings
    from sodbreak.forges.workspace import Workspace, WorkspaceManager
    from sodbreak.jira.client import JiraClient
    from sodbreak.jira.feedback import FeedbackChannel
    from sodbreak.llm.registry import ModelRegistry
    from sodbreak.models.work import WorkItem
    from sodbreak.storage.base import BlobStore

__all__ = [
    "ERRAND_PREFIX",
    "ErrandContext",
    "ErrandResult",
    "OpsReport",
    "OpsRun",
    "PlannedIssue",
    "PlanningRun",
    "ReportPlan",
    "TicketPlan",
    "errand_for",
    "new_errand_id",
    "ops_comment",
    "report_comment",
    "ticket_comment",
]

LOGGER = get_logger(__name__)

#: What an errand run id starts with.
ERRAND_PREFIX = "errand-"


def _now() -> dt.datetime:
    """Return the current time, with a zone attached.

    :returns: The current UTC time.
    """
    return dt.datetime.now(tz=dt.UTC)


def new_errand_id(now: dt.datetime | None = None, suffix: str = "") -> str:
    """Build an id for one errand run.

    The shape matches :func:`~sodbreak.loop.engine.new_cycle_id`, for the same two reasons.
    The timestamp leads so that a listing reads in time order, and the random tail keeps two
    runs started in one second apart.

    :param now: The time to stamp. ``None`` reads the clock.
    :param suffix: An explicit tail. Empty generates one.
    :returns: The run id.
    """
    moment = now or _now()
    tail = suffix or uuid.uuid4().hex[:6]
    return f"{ERRAND_PREFIX}{moment:%Y%m%dT%H%M%S}-{tail}"


# --- what the model answers with -----------------------------------------------------------


class OpsReport(BaseModel):
    """What one ``sb:ops`` errand says it did."""

    summary: str = Field(default="", description="What you did, in one sentence.")
    detail: str = Field(
        default="",
        description="What you found, in as much detail as a person needs to act on it.",
    )
    done: bool = Field(
        default=False,
        description="True only when the task is finished. False is a legitimate answer.",
    )


class PlannedIssue(BaseModel):
    """One Jira issue a ``sb:ticket`` errand asks for."""

    summary: str = Field(default="", description="The change in one line, as an issue summary.")
    description: str = Field(
        default="",
        description="What to change, which files it touches, and how a reviewer knows it worked.",
    )


class TicketPlan(BaseModel):
    """What one ``sb:ticket`` errand decided."""

    summary: str = Field(default="", description="What you decided, in one sentence.")
    issues: list[PlannedIssue] = Field(
        default_factory=list,
        description="One entry per issue to file. An empty list is a legitimate answer.",
    )


class ReportPlan(BaseModel):
    """What one ``sb:report`` errand wrote."""

    summary: str = Field(default="", description="What you concluded, in one sentence.")
    report: str = Field(default="", description="The whole report, as markdown.")


# --- what one errand leaves behind ---------------------------------------------------------


@dataclass(slots=True)
class ErrandResult:
    """What one errand produced.

    This is not a :class:`~sodbreak.loop.engine.CycleResult` and it deliberately shares no
    field with one. An errand ran no stage, scored no target and wrote no cycle record, so a
    reader that was handed a cycle shaped object would look for all three.

    :ivar kind: Which errand ran.
    :ivar issue_key: The Jira issue it ran for.
    :ivar run_id: The id this run recorded under, from :func:`new_errand_id`.
    :ivar summary: What the model said it did, in one sentence.
    :ivar detail: What an ops errand found. Empty for a planning errand.
    :ivar done: The model reports the task as finished. An ops errand sets this, and nothing
        else reads it as a success flag, because the model's own account is not evidence.
    :ivar report_key: The blob key of the markdown a ``sb:report`` run wrote.
    :ivar filed: The Jira issues a ``sb:ticket`` run filed, in file order.
    :ivar linked: The subset of :attr:`filed` that also got its ``causes`` link.
    :ivar questions: The ids of the questions this run raised for a person.
    :ivar notes: One line per partial failure. The run delivered despite each one.
    :ivar error: Why the run delivered nothing. Empty means it delivered.
    :ivar usage: What the run spent.
    :ivar tool_calls: The tools the run called, in order, with repeats.
    """

    kind: WorkKind
    issue_key: str
    run_id: str
    summary: str = ""
    detail: str = ""
    done: bool = False
    report_key: str = ""
    filed: list[str] = field(default_factory=list)
    linked: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    error: str = ""
    usage: Usage = field(default_factory=Usage)
    tool_calls: list[str] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        """Report whether this errand waits on a person.

        :returns: True when the run raised at least one question.
        """
        return bool(self.questions)

    @property
    def failed(self) -> bool:
        """Report whether this errand delivered nothing.

        A blocked run has not failed. It waits, and the work item keeps its lease.

        :returns: True when the run carries a reason it could not deliver.
        """
        return bool(self.error)

    def summarize(self) -> str:
        """Render the run as one line, for a log entry.

        :returns: The summary.
        """
        parts = [f"{self.kind} errand for {self.issue_key}"]
        if self.error:
            parts.append(f"failed: {self.error}")
        elif self.questions:
            parts.append(f"waits on {len(self.questions)} question(s)")
        elif self.filed:
            parts.append(f"filed {len(self.filed)}, linked {len(self.linked)}")
        elif self.report_key:
            parts.append(f"wrote {self.report_key}")
        else:
            parts.append("done" if self.done else "reported")
        parts.append(f"{self.usage.usd:.4f} usd")
        return ", ".join(parts)


# --- the comments an errand posts ------------------------------------------------------------


def ops_comment(result: ErrandResult) -> str:
    """Render the Jira comment one ops errand posts.

    The comment says the run changed nothing, every time. A reader arriving at an issue that
    an agent touched wants that answered before anything else, and an issue under ``sb:ops``
    looks exactly like an issue under no label at all.

    :param result: What the run produced.
    :returns: The comment text.
    """
    lines = [
        "sodbreak ran an operations errand on this issue. It changed no file and opened no "
        "pull request.",
        "",
        f"**{result.summary}**" if result.summary else "The run reported no summary.",
    ]
    if result.detail:
        lines += ["", result.detail]
    if not result.done:
        lines += ["", "The run reports the task as unfinished. Read the detail above for why."]
    if result.notes:
        lines += ["", "Notes:", ""]
        lines += [f"- {note}" for note in result.notes]
    lines += ["", f"Run {result.run_id}, {result.usage.usd:.4f} usd."]
    return "\n".join(lines)


def report_comment(result: ErrandResult) -> str:
    """Render the Jira comment one ``sb:report`` errand posts.

    The comment carries no report. The report is markdown of unbounded length written by a
    model, and a Jira comment is the one place sodbreak cannot render it as text. So the
    comment points at the issue page, which renders it inside a block. See
    :mod:`sodbreak.web.views.work`.

    :param result: What the run produced.
    :returns: The comment text.
    """
    lines = [
        "sodbreak ran a planning errand on this issue and wrote a report. It changed no file "
        "and opened no pull request.",
        "",
        f"**{result.summary}**" if result.summary else "The run reported no summary.",
        "",
        "Read the whole report on this issue's page in sodbreak.",
    ]
    if result.notes:
        lines += ["", "Notes:", ""]
        lines += [f"- {note}" for note in result.notes]
    lines += ["", f"Run {result.run_id}, {result.usage.usd:.4f} usd."]
    return "\n".join(lines)


def ticket_comment(result: ErrandResult) -> str:
    """Render the Jira comment one ``sb:ticket`` errand posts.

    It names every issue the run filed, including the ones whose link failed. The link is the
    trail and the list is the backup trail, so a site whose ``jira.causes_link_type`` is wrong
    still leaves a person able to find the children.

    :param result: What the run produced.
    :returns: The comment text.
    """
    lines = [
        "sodbreak ran a planning errand on this issue. It changed no file and opened no pull "
        "request.",
        "",
        f"**{result.summary}**" if result.summary else "The run reported no summary.",
    ]
    if result.filed:
        lines += ["", f"It filed {len(result.filed)} issue(s):", ""]
        unlinked = set(result.filed) - set(result.linked)
        for key in result.filed:
            mark = " (no link, see the notes)" if key in unlinked else ""
            lines.append(f"- {key}{mark}")
    else:
        lines += ["", "It filed no issue. The summary above says why."]
    if result.notes:
        lines += ["", "Notes:", ""]
        lines += [f"- {note}" for note in result.notes]
    lines += ["", f"Run {result.run_id}, {result.usage.usd:.4f} usd."]
    return "\n".join(lines)


# --- the collaborators every errand needs ------------------------------------------------


@dataclass(slots=True)
class ErrandContext:
    """Everything an errand needs, built once per worker.

    The field list is the engine's own list minus the parts an errand has no use for. There
    is no target registry, because an errand scores nothing. There is no forge, because an
    errand opens no pull request. There is no executor, because this module is the executor.

    :ivar settings: The resolved settings.
    :ivar registry: The role to model mapping.
    :ivar root: The tree to read when there is no workspace manager.
    :ivar role: The ``[models]`` key to run as. An errand reads code and reasons about it,
        which is what the ``actor`` role is already configured for.
    :ivar git: The workspace manager. ``None`` reads :attr:`root` in place, which suits a
        test and a single checkout deployment.
    :ivar blobs: The blob store the report goes to. ``None`` stores no report, and a
        ``sb:report`` run then says so rather than failing.
    :ivar client: The Jira client. ``None`` posts no comment and files no issue.
    :ivar feedback: The question channel. ``None`` drops an approval request, and the run
        then reports what it could not do.
    :ivar test_models: Every model is a test model, so no cost ceiling applies.
    :ivar dry_run: Write nothing outside the working tree. No comment, no issue, no blob.
    :ivar capabilities: An explicit capability list. ``None`` composes one per run. A test
        passes an empty list, which gives the model no tool and so reaches no sandbox.
    :ivar retries: How many refused tool calls one run survives. See
        :meth:`~sodbreak.act.harness.HarnessExecutor.__init__`, which carries the argument.
    """

    settings: Settings
    registry: ModelRegistry
    root: Path
    role: str = ACTOR_ROLE
    git: WorkspaceManager | None = None
    blobs: BlobStore | None = None
    client: JiraClient | None = None
    feedback: FeedbackChannel | None = None
    test_models: bool = False
    dry_run: bool = False
    capabilities: Sequence[Any] | None = None
    retries: int = 3

    def workspace_for(self, item: WorkItem) -> Workspace | None:
        """Create or adopt the working tree one errand reads.

        The call reaches :meth:`~sodbreak.forges.workspace.WorkspaceManager.add`, which is
        the same method a cycle uses, so an errand gets the same idempotent adopt. What it
        does not do is reset the branch. Neither ``refresh_from_origin`` nor
        ``discard_commits`` runs here, because both move a branch an errand never writes to,
        and a person who ticked either box was asking about a cycle.

        The branch exists because git needs a checkout to be on one, and for no other reason.
        Nothing commits to it and nothing pushes it.

        :param item: The claimed work item.
        :raises GitError: git refused, or a directory is in the way.
        :raises ProtectedBranchError: The branch is the default branch.
        :returns: The workspace, or ``None`` when no workspace manager is configured.
        """
        if self.git is None:
            return None
        branch = item.branch or item.branch_name(self.settings.forge.branch_prefix)
        return self.git.add(item.key, branch)

    def release(self, workspace: Workspace | None) -> None:
        """Remove the working tree, when the configuration asks for it.

        Nothing in here may raise. The errand already delivered, and a worktree left on disk
        costs disk, so a failure logs and the result still reaches the caller.

        :param workspace: What :meth:`workspace_for` returned.
        """
        if workspace is None or self.git is None:
            return
        if not self.settings.worker.remove_workspace:
            return
        try:
            self.git.remove(workspace)
        except Exception:  # a cleanup failure must never lose a delivered result
            LOGGER.exception("the errand worktree %s could not be removed", workspace.path)

    def limits(self) -> UsageLimits:
        """Build the ceiling one errand run carries.

        It is the Act ceiling. An errand reads a repository and reasons about it, which is
        the same shape of work the Act budget was sized for, and a second ``[budget]`` table
        would be one more number nobody tunes.

        A role the registry answers with a model instance drops the cost ceiling, whatever
        :attr:`test_models` says. pydantic-ai warns on a cost limit it cannot price, and a
        test model has no price, so asking the registry keeps that warning out of the logs.

        :returns: The limits.
        """
        testing = self.test_models or self.registry.is_test_role(self.role)
        return act_limits(self.settings, test_models=testing)

    def capabilities_for(self, root: Path, *, use: str = "ops") -> list[Any]:
        """Return the capability list one errand carries.

        :param root: The working tree to read.
        :param use: The kind of run, ``ops`` or ``planning``, which decides which sandbox
            secrets the container gets. See :class:`~sodbreak.models.project.SecretUse`.
        :raises SandboxUnavailableError: The Kubernetes extra is not installed.
        :returns: The capability list.
        """
        if self.capabilities is not None:
            return list(self.capabilities)
        return build_capabilities(self.settings, root, read_only=True, use=use)

    def build_agent(
        self,
        item: WorkItem,
        root: Path,
        instructions: str,
        output_type: type[BaseModel],
        *,
        use: str = "ops",
    ) -> Agent[None, Any]:
        """Build the agent one errand runs.

        The output type pairs with ``DeferredToolRequests``, so a run that reaches an
        approval gate returns the request rather than refusing it. See the module docstring
        for what happens next.

        :param item: The claimed work item, which names the agent.
        :param root: The working tree to read.
        :param instructions: The persona, from :mod:`sodbreak.act.harness`.
        :param output_type: What the model answers with.
        :param use: The kind of run, for the sandbox secrets. See :meth:`capabilities_for`.
        :raises ActError: The role is not configured.
        :raises SandboxUnavailableError: The Kubernetes extra is not installed.
        :returns: The agent.
        """
        from sodbreak.llm.registry import UnknownRoleError

        try:
            model = self.registry.model_for(self.role)
        except UnknownRoleError as exc:
            raise ActError(str(exc)) from exc
        except ValueError as exc:
            raise ActError(f"role {self.role!r} holds a bad model string: {exc}") from exc
        return Agent(
            model,
            output_type=[output_type, DeferredToolRequests],
            instructions=instructions,
            name=f"errand-{item.key}",
            retries=self.retries,
            capabilities=self.capabilities_for(root, use=use),
        )

    def comment(self, issue_key: str, body: str, result: ErrandResult) -> None:
        """Post one comment, and note it on the result when that fails.

        A lost comment is not a lost errand. The work happened, and the record holds it, so
        a Jira failure here is a reporting loss rather than a work loss.

        :param issue_key: The Jira issue key.
        :param body: The comment text.
        :param result: What the run produced. This appends to its notes.
        """
        if self.client is None or self.dry_run:
            return
        from sodbreak.act.redaction import Redactor

        # A Jira comment is the one record a run writes that leaves the platform, so it is
        # redacted on the way out whatever the guardrail already caught.
        body = Redactor.from_settings(self.settings).text(body)
        try:
            self.client.add_comment(issue_key, body)
        except JiraError as exc:
            result.notes.append(f"the comment could not be posted: {exc}")
            LOGGER.warning("the errand comment on %s was refused: %s", issue_key, exc)

    def ask_about(self, item: WorkItem, requests: DeferredToolRequests) -> list[str]:
        """Raise one question per deferred tool call, and return their ids.

        The question carries the tool call id, exactly as a blocked cycle's does, even though
        no errand resumes from it. The id is what tells a person which command they are
        approving, and a question that named the tool alone would ask them to approve
        ``shell`` in the abstract.

        :param item: The claimed work item.
        :param requests: What the run deferred.
        :returns: The question ids, or an empty list when no channel is configured.
        """
        if self.feedback is None:
            LOGGER.warning(
                "the errand for %s deferred %d tool call(s) and no question channel is "
                "configured, so nobody was asked",
                item.key,
                len(requests.approvals) + len(requests.calls),
            )
            return []
        asked: list[str] = []
        for call in [*requests.approvals, *requests.calls]:
            arguments = requests.validated_args.get(call.tool_call_id or "", {})
            if not arguments and call.args:
                arguments = {"args": call.args_as_json_str()}
            question = self.feedback.ask(
                item.key,
                f"The {item.kind} errand wants to run {call.tool_name}. Approve it?",
                kind=QuestionKind.APPROVAL,
                context=str(arguments),
                tool_call_id=call.tool_call_id,
            )
            asked.append(question.id)
        return asked


@dataclass(slots=True)
class _Run:
    """The half of an errand that is the same for every kind.

    One agent run, one set of ceilings, one transcript of tool names, and one answer that is
    either the output type or a deferred approval. :class:`OpsRun` and :class:`PlanningRun`
    hold the halves that differ, which are the prompt and the delivery.

    :ivar output: What the model answered with, or ``None`` when the run blocked or failed.
    :ivar usage: What the run spent.
    :ivar tool_calls: The tools the run called, in order.
    :ivar questions: The ids of the questions the run raised.
    :ivar error: Why the run produced no output. Empty means it produced one.
    """

    output: BaseModel | None = None
    usage: Usage = field(default_factory=Usage)
    tool_calls: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    error: str = ""


async def _run_agent(
    context: ErrandContext,
    item: WorkItem,
    root: Path,
    *,
    instructions: str,
    prompt: str,
    output_type: type[BaseModel],
    use: str,
) -> _Run:
    """Run one errand agent, and report what came back.

        A usage ceiling and an agent error both become a reason rather than an exception, for the
        reason :meth:`~sodbreak.act.harness.HarnessExecutor.run` gives. The errand has nothing
        committed to protect, and the worker has to mark the item either way, so a sentence on the
        result beats a traceback in a log.

        ``capture_run_messages`` wraps the call so that a run which raised still reports the tools
        it called. That is the one thing a person debugging a refused command needs.

        :param context: The collaborators.
        :param item: The claimed work item.
        :param root: The working tree to read.
        :param instructions: The persona.
        :param prompt: The prompt.
        :param output_type: What the model answers with.
        :param use: The kind of run, ``ops`` or ``planning``, for the sandbox secrets.
    :raises ActError: The role is not configured.
        :raises SandboxUnavailableError: The Kubernetes extra is not installed.
        :returns: What the run produced.
    """
    agent = context.build_agent(item, root, instructions, output_type, use=use)
    model = context.registry.resolve(context.role)
    started = time.monotonic()
    with capture_run_messages() as captured:
        try:
            answer = await agent.run(prompt, usage_limits=context.limits())
        except UsageLimitExceeded as exc:
            LOGGER.warning("the errand for %s stopped on a limit: %s", item.key, exc)
            return _Run(tool_calls=tool_calls_in(captured), error=f"the run hit a ceiling: {exc}")
        except AgentRunError as exc:
            LOGGER.error("the errand for %s failed: %s", item.key, exc)
            return _Run(tool_calls=tool_calls_in(captured), error=f"the run failed: {exc}")
    elapsed = time.monotonic() - started
    usage = usage_from_run(answer, model=model, seconds=elapsed)
    calls = tool_calls_in(list(answer.all_messages()))
    output = answer.output
    if isinstance(output, DeferredToolRequests):
        return _Run(usage=usage, tool_calls=calls, questions=context.ask_about(item, output))
    return _Run(output=output, usage=usage, tool_calls=calls)


# --- the two runners -------------------------------------------------------------------


@dataclass(slots=True)
class OpsRun:
    """Use the application to accomplish one task, and report what happened.

    The deliverable is a Jira comment. There is no branch, no commit and no pull request, and
    :func:`ops_comment` says so in the comment itself.

    :ivar context: The collaborators.
    """

    context: ErrandContext

    async def run(self, item: WorkItem, *, instruction: str = "") -> ErrandResult:
        """Run the errand for one claimed issue.

        :param item: The claimed work item.
        :param instruction: What a person asked, when a cycle page rather than a Jira label
            started this errand. It narrows the task. Empty runs the issue as written.
        :raises ActError: The role is not configured, or the working tree is absent.
        :raises GitError: git refused to build the working tree.
        :returns: What the run produced.
        """
        result = ErrandResult(kind=WorkKind.OPS, issue_key=item.key, run_id=new_errand_id())
        workspace = self.context.workspace_for(item)
        root = self.context.root if workspace is None else workspace.path
        if not root.is_dir():
            raise ActError(f"the working tree {root} does not exist, so no errand can run")
        try:
            run = await _run_agent(
                self.context,
                item,
                root,
                instructions=OPS_INSTRUCTIONS,
                use="ops",
                prompt=ops_prompt(
                    item, rules=shell_rules(self.context.settings), instruction=instruction
                ),
                output_type=OpsReport,
            )
        finally:
            self.context.release(workspace)
        result.usage = run.usage
        result.tool_calls = run.tool_calls
        result.questions = run.questions
        result.error = run.error
        if not isinstance(run.output, OpsReport):
            return result
        result.summary = run.output.summary.strip()
        result.detail = run.output.detail.strip()
        result.done = run.output.done
        self.context.comment(item.key, ops_comment(result), result)
        return result


@dataclass(slots=True)
class PlanningRun:
    """Decide or research one topic, and deliver either Jira issues or a report.

    One class for both planning labels, because the research half is identical and only the
    delivery differs. :attr:`kind` picks which.

    :ivar context: The collaborators.
    :ivar kind: :attr:`~sodbreak.models.work.WorkKind.TICKET` or
        :attr:`~sodbreak.models.work.WorkKind.REPORT`.
    """

    context: ErrandContext
    kind: WorkKind = WorkKind.REPORT

    @property
    def files_issues(self) -> bool:
        """Report which of the two deliverables this run produces.

        :returns: True for ``sb:ticket``.
        """
        return self.kind is WorkKind.TICKET

    async def run(self, item: WorkItem, *, instruction: str = "") -> ErrandResult:
        """Run the errand for one claimed issue.

        :param item: The claimed work item.
        :param instruction: What a person asked, when a cycle page rather than a Jira label
            started this errand. It narrows the task. Empty runs the issue as written.
        :raises ActError: The role is not configured, or the working tree is absent.
        :raises GitError: git refused to build the working tree.
        :returns: What the run produced.
        """
        result = ErrandResult(kind=self.kind, issue_key=item.key, run_id=new_errand_id())
        workspace = self.context.workspace_for(item)
        root = self.context.root if workspace is None else workspace.path
        if not root.is_dir():
            raise ActError(f"the working tree {root} does not exist, so no errand can run")
        ceiling = self.context.settings.jira.max_planning_issues
        try:
            run = await _run_agent(
                self.context,
                item,
                root,
                instructions=PLANNING_INSTRUCTIONS,
                use="planning",
                prompt=planning_prompt(
                    item,
                    files_issues=self.files_issues,
                    max_issues=ceiling,
                    rules=shell_rules(self.context.settings),
                    instruction=instruction,
                ),
                output_type=TicketPlan if self.files_issues else ReportPlan,
            )
        finally:
            self.context.release(workspace)
        result.usage = run.usage
        result.tool_calls = run.tool_calls
        result.questions = run.questions
        result.error = run.error
        if isinstance(run.output, TicketPlan):
            result.summary = run.output.summary.strip()
            self._file_issues(item, run.output.issues, result)
            self.context.comment(item.key, ticket_comment(result), result)
        elif isinstance(run.output, ReportPlan):
            result.summary = run.output.summary.strip()
            self._store_report(item, run.output.report, result)
            self.context.comment(item.key, report_comment(result), result)
        return result

    def _file_issues(
        self, item: WorkItem, wanted: list[PlannedIssue], result: ErrandResult
    ) -> None:
        """File the issues one run asked for, and link each back to its source.

        The ceiling is enforced here as well as stated in the prompt. The prompt is advice
        and this is the gate, and the gate matters because the failure it stops is a model
        that files forty issues onto somebody's board.

        An issue with no summary is dropped. Jira accepts one and it reads as a blank row on
        the board, which is worse than a note saying the run wrote one.

        :param item: The claimed work item.
        :param wanted: What the model asked for.
        :param result: What the run produced. This appends to every list on it.
        """
        client = self.context.client
        if client is None or self.context.dry_run:
            result.notes.append(
                f"the run asked for {len(wanted)} issue(s) and this worker files none, "
                "because it is a dry run or it holds no Jira client"
            )
            return
        jira = self.context.settings.jira
        if len(wanted) > jira.max_planning_issues:
            result.notes.append(
                f"the run asked for {len(wanted)} issues and jira.max_planning_issues is "
                f"{jira.max_planning_issues}, so the rest were dropped"
            )
        for planned in wanted[: jira.max_planning_issues]:
            if not planned.summary.strip():
                result.notes.append("the run asked for an issue with no summary, so it was dropped")
                continue
            draft = child_draft(
                item.key,
                planned.summary,
                planned.description,
                project_key=jira.project_key,
                parent=jira.epic,
                issue_type=jira.framework_type,
            )
            try:
                filed = client.create_issue(draft)
            except JiraError as exc:
                result.notes.append(f"Jira refused {planned.summary.strip()[:60]!r}: {exc}")
                LOGGER.warning(
                    "the planning errand for %s could not file an issue: %s", item.key, exc
                )
                continue
            result.filed.append(filed.key)
            self._link(item.key, filed.key, result)

    def _link(self, source_key: str, child_key: str, result: ErrandResult) -> None:
        """Join one filed child back to the issue that caused it.

        A refused link keeps the child. The issue is the work and the link is the trail, and
        the commonest refusal is a ``jira.causes_link_type`` the site does not hold, which is
        a configuration fault rather than a reason to throw work away.

        :param source_key: The planning issue.
        :param child_key: The issue it caused.
        :param result: What the run produced. This appends to its notes or its links.
        """
        client = self.context.client
        if client is None:
            return
        link = causes_link(source_key, child_key, self.context.settings.jira.causes_link_type)
        try:
            client.link_issues(link)
        except JiraError as exc:
            result.notes.append(f"{child_key} was filed and could not be linked: {exc}")
            LOGGER.warning(
                "the causes link from %s to %s was refused: %s", source_key, child_key, exc
            )
            return
        result.linked.append(child_key)

    def _store_report(self, item: WorkItem, markdown: str, result: ErrandResult) -> None:
        """Write the markdown one run produced, and record where it went.

        An absent blob store is a note rather than a failure. The run did the research, the
        summary carries the conclusion, and a deployment with no object storage still gets
        that much.

        :param item: The claimed work item.
        :param markdown: What the model wrote.
        :param result: What the run produced. This sets its report key or appends a note.
        """
        from sodbreak.act.redaction import Redactor

        # The report is model text over a tree the sandbox read, so it gets the same
        # redaction every Act record gets before anything durable holds it.
        body = Redactor.from_settings(self.context.settings).text(markdown.strip())
        if not body:
            result.notes.append("the run wrote an empty report, so nothing was stored")
            return
        if self.context.blobs is None or self.context.dry_run:
            result.notes.append(
                "the report was not stored, because this worker is a dry run or it holds no "
                "blob store"
            )
            return
        key = report_blob_key(item.key, result.run_id)
        try:
            self.context.blobs.put_text(key, body, "text/markdown; charset=utf-8")
        except StorageError as exc:
            result.notes.append(f"the report could not be stored: {exc}")
            LOGGER.warning("the report for %s could not be stored: %s", item.key, exc)
            return
        result.report_key = key


def errand_for(kind: WorkKind, context: ErrandContext) -> OpsRun | PlanningRun | None:
    """Pick the runner one work kind asks for.

    :param kind: What :attr:`~sodbreak.models.work.WorkItem.kind` reported.
    :param context: The collaborators.
    :returns: The runner, or ``None`` for :attr:`~sodbreak.models.work.WorkKind.CYCLE`. A
        cycle is not an errand, and the caller runs the engine for it.
    """
    if kind is WorkKind.OPS:
        return OpsRun(context=context)
    if kind in (WorkKind.TICKET, WorkKind.REPORT):
        return PlanningRun(context=context, kind=kind)
    return None
