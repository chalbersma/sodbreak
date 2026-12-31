"""Tests for the work kinds that are not a cycle.

No test here starts a container and none reaches a model. Every context holds an explicit
empty capability list, so the agent gets no tool and so touches no sandbox, and
``FunctionModel`` scripts what the model answers with. That is the same split
``tests/test_act_harness.py`` uses, and for the same reason.

Four properties carry the weight.

1. **An errand changes nothing.** The capability list it carries mounts the tree read only
   and holds neither ``write_file`` nor ``edit_file``.
2. **A partial failure still delivers.** A planning run that files three issues and cannot
   link the third keeps all three, and says so.
3. **The ceiling is enforced in the code and not only in the prompt.** The prompt is advice.
4. **A deferred approval becomes a question and blocks.** The run stops, and the question
   carries the tool call id that names the command a person is approving.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import BaseModel, SecretStr
from pydantic_ai import Agent
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, DeltaToolCalls, FunctionModel

from sodbreak.act.harness import ACTOR_ROLE, FILE_TOOLS, READ_TOOLS, build_capabilities
from sodbreak.act.protocol import ActError
from sodbreak.config import Settings
from sodbreak.jira.client import JiraClient, JiraError
from sodbreak.jira.feedback import FeedbackChannel
from sodbreak.llm.registry import ModelRegistry
from sodbreak.loop.errands import (
    ERRAND_PREFIX,
    ErrandContext,
    ErrandResult,
    OpsReport,
    OpsRun,
    PlannedIssue,
    PlanningRun,
    ReportPlan,
    TicketPlan,
    errand_for,
    new_errand_id,
    ops_comment,
    report_comment,
    ticket_comment,
)
from sodbreak.models.work import QuestionKind, WorkItem, WorkKind
from sodbreak.storage.memory import MemoryBlobStore, MemoryRecordStore
from test_jira_client import FakeApi

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from pydantic_ai.messages import ModelMessage

ISSUE_KEY = "SOD-412"


def make_item(*, labels: list[str] | None = None, key: str = ISSUE_KEY) -> WorkItem:
    """Build one claimed work item.

    :param labels: The Jira labels. ``None`` carries the ops label.
    :param key: The issue key.
    :returns: The work item.
    """
    return WorkItem(
        key=key,
        summary="Report which endpoints answer without a login",
        description="A reviewer asked which routes are open.",
        issue_type="Task",
        labels=["sb:ops"] if labels is None else labels,
    )


def scripted(
    answer: Callable[[list[ModelMessage], AgentInfo], ModelResponse],
) -> FunctionModel:
    """Build a model that answers the same way, whether the run streams or not.

    :param answer: The scripted response.
    :returns: The model, for both the plain path and the streamed one.
    """

    async def stream(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        """Render the scripted response as a stream of deltas.

        :param messages: The history so far.
        :param info: What the agent declared.
        :returns: One delta per part.
        """
        response = answer(messages, info)
        for index, part in enumerate(response.parts):
            if isinstance(part, ToolCallPart):
                yield {index: DeltaToolCall(name=part.tool_name, json_args=part.args_as_json_str())}
            elif isinstance(part, TextPart):
                yield part.content

    return FunctionModel(answer, stream_function=stream)


def answering(payload: Any) -> FunctionModel:
    """Build a model that answers once with one output object.

    The first output tool is the errand's own report type. ``DeferredToolRequests`` is the
    second, and no model calls that one.

    :param payload: The output model to answer with.
    :returns: The model.
    """

    def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, payload.model_dump())])

    return scripted(answer)


def calling(tool: str, args: dict[str, Any]) -> FunctionModel:
    """Build a model that calls one tool over and over and never reports.

    The context holds no capability, so no such tool exists and every call comes back
    refused.

    :param tool: The tool name to call.
    :param args: The arguments to call it with.
    :returns: The model.
    """

    def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart(tool, args)])

    return scripted(answer)


def raising(error: Exception) -> FunctionModel:
    """Build a model that raises instead of answering.

    :param error: What to raise.
    :returns: The model.
    """

    def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise error

    return scripted(answer)


def make_client(api: FakeApi) -> JiraClient:
    """Build a Jira client wired to a fake API.

    :param api: The fake API.
    :returns: The client.
    """
    return JiraClient(
        url="https://jira.example.invalid",
        token=SecretStr("not-a-real-token"),
        cloud=False,
        api=api,
        _epic="SOD-1",
    )


def make_context(
    model: FunctionModel,
    root: Path,
    *,
    client: JiraClient | None = None,
    blobs: MemoryBlobStore | None = None,
    feedback: FeedbackChannel | None = None,
    settings: Settings | None = None,
) -> ErrandContext:
    """Build a context that holds no capability and so reaches no sandbox.

    No workspace manager reaches it either, so the errand reads ``root`` in place. A test
    that needed a worktree would need a git binary, and what these tests check is what the
    errand does with what it read.

    :param model: The scripted model.
    :param root: The tree to read.
    :param client: The Jira client. ``None`` posts no comment and files no issue.
    :param blobs: The blob store. ``None`` stores no report.
    :param feedback: The question channel.
    :param settings: The resolved settings. ``None`` builds the defaults.
    :returns: The context.
    """
    return ErrandContext(
        settings=settings or Settings(),
        registry=ModelRegistry.for_testing([ACTOR_ROLE], model=model),
        root=root,
        client=client,
        blobs=blobs,
        feedback=feedback,
        capabilities=[],
    )


def jira_settings(**changes: Any) -> Settings:
    """Build settings whose Jira table can file an issue.

    :param changes: Values that replace the defaults on the Jira table.
    :returns: The settings.
    """
    values = {
        "project_key": "SOD",
        "epic": "SOD-1",
        "framework_type": "Task",
        "url": "https://jira.example.invalid",
    }
    values.update(changes)
    return Settings(jira=values)


class TestTheRunId:
    def test_an_id_says_it_is_an_errand(self) -> None:
        """A blob listing holds cycle ids and errand ids, so the prefix has to tell."""
        assert new_errand_id().startswith(ERRAND_PREFIX)

    def test_an_id_leads_with_the_time(self) -> None:
        when = dt.datetime(2026, 12, 8, 12, 0, tzinfo=dt.UTC)
        assert new_errand_id(when, suffix="abc123") == "errand-20261208T120000-abc123"

    def test_two_ids_in_one_second_differ(self) -> None:
        when = dt.datetime(2026, 12, 8, 12, 0, tzinfo=dt.UTC)
        assert new_errand_id(when) != new_errand_id(when)


class TestTheFactory:
    @pytest.mark.parametrize(
        ("kind", "expected"),
        [
            (WorkKind.OPS, OpsRun),
            (WorkKind.TICKET, PlanningRun),
            (WorkKind.REPORT, PlanningRun),
        ],
    )
    def test_a_kind_picks_its_runner(self, kind: WorkKind, expected: type, tmp_path: Path) -> None:
        context = make_context(answering(OpsReport()), tmp_path)
        assert isinstance(errand_for(kind, context), expected)

    def test_a_cycle_gets_no_runner(self, tmp_path: Path) -> None:
        """A cycle is not an errand, and the worker runs the engine for it."""
        context = make_context(answering(OpsReport()), tmp_path)
        assert errand_for(WorkKind.CYCLE, context) is None

    def test_the_two_planning_kinds_differ_in_their_delivery(self, tmp_path: Path) -> None:
        context = make_context(answering(OpsReport()), tmp_path)
        tickets = errand_for(WorkKind.TICKET, context)
        reports = errand_for(WorkKind.REPORT, context)
        assert isinstance(tickets, PlanningRun)
        assert isinstance(reports, PlanningRun)
        assert tickets.files_issues is True
        assert reports.files_issues is False


class TestTheCapabilities:
    """An errand carries the Act bounds, minus the two tools that write."""

    def test_an_errand_holds_no_write_tool(self, tmp_path: Path) -> None:
        found = build_capabilities(Settings(), tmp_path, read_only=True)
        filesystem = next(c for c in found if type(c).__name__ == "FileSystem")
        assert set(filesystem.tools) == set(READ_TOOLS)
        assert "write_file" not in filesystem.tools
        assert "edit_file" not in filesystem.tools

    def test_a_cycle_still_holds_both(self, tmp_path: Path) -> None:
        found = build_capabilities(Settings(), tmp_path)
        filesystem = next(c for c in found if type(c).__name__ == "FileSystem")
        assert set(filesystem.tools) == set(FILE_TOOLS)

    def test_an_errand_holds_no_verification_gate(self, tmp_path: Path) -> None:
        """A run that cannot edit has nothing for the gate to judge."""
        names = [type(c).__name__ for c in build_capabilities(Settings(), tmp_path, read_only=True)]
        assert "RequireVerification" not in names

    def test_an_errand_keeps_every_other_bound(self, tmp_path: Path) -> None:
        """The security surface is the point. Read only narrows the tools, not the guards."""
        names = [type(c).__name__ for c in build_capabilities(Settings(), tmp_path, read_only=True)]
        for guard in ("Shell", "PromptInjectionDefender", "ToolBudgets", "DetectLoops"):
            assert guard in names


class TestAnOpsErrand:
    async def test_a_run_reports_what_it_found(self, tmp_path: Path) -> None:
        report = OpsReport(summary="Four routes answer open", detail="They are /health and…")
        context = make_context(answering(report), tmp_path)
        result = await OpsRun(context=context).run(make_item())
        assert result.kind is WorkKind.OPS
        assert result.summary == "Four routes answer open"
        assert result.detail == "They are /health and…"
        assert result.failed is False
        assert result.blocked is False

    async def test_a_run_comments_on_the_issue(self, tmp_path: Path) -> None:
        api = FakeApi()
        context = make_context(
            answering(OpsReport(summary="Four routes answer open", done=True)),
            tmp_path,
            client=make_client(api),
        )
        await OpsRun(context=context).run(make_item())
        assert [key for key, _ in api.added] == [ISSUE_KEY]
        assert "changed no file" in api.added[0][1]

    async def test_a_dry_run_posts_nothing(self, tmp_path: Path) -> None:
        api = FakeApi()
        context = make_context(answering(OpsReport()), tmp_path, client=make_client(api))
        context.dry_run = True
        await OpsRun(context=context).run(make_item())
        assert api.added == []

    async def test_a_refused_comment_is_a_note_rather_than_a_failure(self, tmp_path: Path) -> None:
        """The work happened. A lost comment is a reporting loss."""
        api = FakeApi()

        def refuse(issue_key: str, comment: str) -> Any:
            raise JiraError("the issue is closed")

        api.issue_add_comment = refuse  # type: ignore[method-assign]
        context = make_context(
            answering(OpsReport(summary="Four routes answer open")),
            tmp_path,
            client=make_client(api),
        )
        result = await OpsRun(context=context).run(make_item())
        assert result.failed is False
        assert any("comment could not be posted" in note for note in result.notes)

    async def test_an_absent_tree_raises(self, tmp_path: Path) -> None:
        """A worktree git refused to build is the worker's business, not the errand's."""
        context = make_context(answering(OpsReport()), tmp_path / "nowhere")
        with pytest.raises(ActError, match="does not exist"):
            await OpsRun(context=context).run(make_item())

    async def test_a_ceiling_becomes_a_reason(self, tmp_path: Path) -> None:
        context = make_context(raising(UsageLimitExceeded("spent it all")), tmp_path)
        result = await OpsRun(context=context).run(make_item())
        assert result.failed is True
        assert "ceiling" in result.error

    async def test_a_failed_run_becomes_a_reason(self, tmp_path: Path) -> None:
        """A run with no tool that keeps calling one exhausts its retries and raises."""
        context = make_context(calling("shell", {"command": "curl http://elsewhere"}), tmp_path)
        result = await OpsRun(context=context).run(make_item())
        assert result.failed is True
        assert result.summary == ""


class TestAReportErrand:
    async def test_a_report_lands_in_the_blob_store(self, tmp_path: Path) -> None:
        blobs = MemoryBlobStore()
        plan = ReportPlan(summary="Three options", report="# Three options\n\nThe first is…")
        context = make_context(answering(plan), tmp_path, blobs=blobs)
        result = await PlanningRun(context=context, kind=WorkKind.REPORT).run(make_item())
        assert result.report_key == f"reports/{ISSUE_KEY}/{result.run_id}.md"
        assert blobs.get_text(result.report_key).startswith("# Three options")

    async def test_the_comment_points_at_the_page_rather_than_carrying_the_report(
        self, tmp_path: Path
    ) -> None:
        """A Jira comment is the one place sodbreak cannot render model text as text."""
        api = FakeApi()
        plan = ReportPlan(summary="Three options", report="# Three options\n\nThe first is…")
        context = make_context(
            answering(plan), tmp_path, blobs=MemoryBlobStore(), client=make_client(api)
        )
        await PlanningRun(context=context, kind=WorkKind.REPORT).run(make_item())
        assert "The first is" not in api.added[0][1]
        assert "page in sodbreak" in api.added[0][1]

    async def test_an_empty_report_stores_nothing(self, tmp_path: Path) -> None:
        blobs = MemoryBlobStore()
        context = make_context(
            answering(ReportPlan(summary="Nothing to say")), tmp_path, blobs=blobs
        )
        result = await PlanningRun(context=context, kind=WorkKind.REPORT).run(make_item())
        assert result.report_key == ""
        assert any("empty report" in note for note in result.notes)

    async def test_no_blob_store_is_a_note_rather_than_a_failure(self, tmp_path: Path) -> None:
        """The summary still carries the conclusion, which is better than nothing."""
        plan = ReportPlan(summary="Three options", report="# Three options")
        context = make_context(answering(plan), tmp_path)
        result = await PlanningRun(context=context, kind=WorkKind.REPORT).run(make_item())
        assert result.failed is False
        assert result.summary == "Three options"
        assert any("not stored" in note for note in result.notes)


class TestATicketErrand:
    def plan_for(self, count: int) -> TicketPlan:
        """Build a plan asking for a given number of issues.

        :param count: How many issues to ask for.
        :returns: The plan.
        """
        return TicketPlan(
            summary="Four changes",
            issues=[
                PlannedIssue(summary=f"Change number {index}", description="Do the thing.")
                for index in range(count)
            ],
        )

    async def test_every_issue_is_filed_and_linked(self, tmp_path: Path) -> None:
        api = FakeApi()
        context = make_context(
            answering(self.plan_for(2)),
            tmp_path,
            client=make_client(api),
            settings=jira_settings(),
        )
        result = await PlanningRun(context=context, kind=WorkKind.TICKET).run(make_item())
        assert len(result.filed) == 2
        assert result.linked == result.filed
        assert len(api.links) == 2

    async def test_the_source_is_the_outward_issue_of_every_link(self, tmp_path: Path) -> None:
        """Reversed, the link would say the child caused the planning issue."""
        api = FakeApi()
        context = make_context(
            answering(self.plan_for(1)),
            tmp_path,
            client=make_client(api),
            settings=jira_settings(),
        )
        result = await PlanningRun(context=context, kind=WorkKind.TICKET).run(make_item())
        assert api.links[0]["outwardIssue"] == {"key": ISSUE_KEY}
        assert api.links[0]["inwardIssue"] == {"key": result.filed[0]}

    async def test_the_link_type_comes_from_the_configuration(self, tmp_path: Path) -> None:
        """No link type name is universal, so a site names its own."""
        api = FakeApi()
        context = make_context(
            answering(self.plan_for(1)),
            tmp_path,
            client=make_client(api),
            settings=jira_settings(causes_link_type="Problem/Incident"),
        )
        await PlanningRun(context=context, kind=WorkKind.TICKET).run(make_item())
        assert api.links[0]["type"] == {"name": "Problem/Incident"}

    async def test_a_child_carries_the_plan_label(self, tmp_path: Path) -> None:
        api = FakeApi()
        context = make_context(
            answering(self.plan_for(1)),
            tmp_path,
            client=make_client(api),
            settings=jira_settings(),
        )
        await PlanningRun(context=context, kind=WorkKind.TICKET).run(make_item())
        assert api.created[0]["labels"] == [f"sbplan:{ISSUE_KEY}"]

    async def test_a_child_hangs_under_the_epic(self, tmp_path: Path) -> None:
        """So each one enters the same queue and runs as ordinary cycle work."""
        api = FakeApi()
        context = make_context(
            answering(self.plan_for(1)),
            tmp_path,
            client=make_client(api),
            settings=jira_settings(),
        )
        await PlanningRun(context=context, kind=WorkKind.TICKET).run(make_item())
        assert api.created[0]["parent"] == {"key": "SOD-1"}

    async def test_the_ceiling_is_enforced_in_the_code(self, tmp_path: Path) -> None:
        """The prompt states it too, and the prompt is advice."""
        api = FakeApi()
        context = make_context(
            answering(self.plan_for(5)),
            tmp_path,
            client=make_client(api),
            settings=jira_settings(max_planning_issues=2),
        )
        result = await PlanningRun(context=context, kind=WorkKind.TICKET).run(make_item())
        assert len(result.filed) == 2
        assert any("max_planning_issues" in note for note in result.notes)

    async def test_an_issue_with_no_summary_is_dropped(self, tmp_path: Path) -> None:
        """Jira accepts one, and it reads as a blank row on somebody's board."""
        api = FakeApi()
        plan = TicketPlan(summary="One change", issues=[PlannedIssue(description="Do the thing.")])
        context = make_context(
            answering(plan), tmp_path, client=make_client(api), settings=jira_settings()
        )
        result = await PlanningRun(context=context, kind=WorkKind.TICKET).run(make_item())
        assert result.filed == []
        assert any("no summary" in note for note in result.notes)

    async def test_a_refused_link_keeps_the_child(self, tmp_path: Path) -> None:
        """The issue is the work. The link is the trail."""
        api = FakeApi()
        api.link_raises = JiraError("no link type named 'Causes'")
        context = make_context(
            answering(self.plan_for(1)),
            tmp_path,
            client=make_client(api),
            settings=jira_settings(),
        )
        result = await PlanningRun(context=context, kind=WorkKind.TICKET).run(make_item())
        assert len(result.filed) == 1
        assert result.linked == []
        assert result.failed is False
        assert any("could not be linked" in note for note in result.notes)

    async def test_a_refused_create_leaves_the_rest_filed(self, tmp_path: Path) -> None:
        api = FakeApi()
        api.create_raises = JiraError("the project refused the issue type")
        context = make_context(
            answering(self.plan_for(2)),
            tmp_path,
            client=make_client(api),
            settings=jira_settings(),
        )
        result = await PlanningRun(context=context, kind=WorkKind.TICKET).run(make_item())
        assert result.filed == []
        assert len(result.notes) == 2

    async def test_a_dry_run_files_nothing(self, tmp_path: Path) -> None:
        api = FakeApi()
        context = make_context(
            answering(self.plan_for(2)),
            tmp_path,
            client=make_client(api),
            settings=jira_settings(),
        )
        context.dry_run = True
        result = await PlanningRun(context=context, kind=WorkKind.TICKET).run(make_item())
        assert api.created == []
        assert result.filed == []
        assert any("files none" in note for note in result.notes)

    async def test_an_empty_plan_is_a_legitimate_answer(self, tmp_path: Path) -> None:
        """A research run that found nothing to do should say so, not invent work."""
        api = FakeApi()
        plan = TicketPlan(summary="The code already does this", issues=[])
        context = make_context(
            answering(plan), tmp_path, client=make_client(api), settings=jira_settings()
        )
        result = await PlanningRun(context=context, kind=WorkKind.TICKET).run(make_item())
        assert result.filed == []
        assert result.failed is False
        assert "filed no issue" in api.added[0][1]


class TestADeferredApproval:
    """The harness may ask to run a command outside the allowlist."""

    class Approving(ErrandContext):
        """A context whose agent holds one tool that needs an approval.

        The real gate comes from ``Permissions`` and a real command. This subclass gives the
        same shape with no container, so the deferred path gets a direct test. It is the
        same device ``tests/test_act_harness.py`` uses on the executor.
        """

        def build_agent(
            self,
            item: WorkItem,
            root: Path,
            instructions: str,
            output_type: type[BaseModel],
            *,
            use: str = "ops",
        ) -> Agent[None, Any]:
            """Add one approval gated tool to the ordinary agent.

            :param item: The claimed work item.
            :param root: The working tree to read.
            :param instructions: The persona.
            :param output_type: What the model answers with.
            :returns: The agent.
            """
            agent = super().build_agent(item, root, instructions, output_type)

            @agent.tool_plain(requires_approval=True)
            def shell(command: str) -> str:
                """Run a command.

                :param command: What to run.
                :returns: The output.
                """
                return ""  # pragma: no cover - the approval stops it first

            return agent

    @staticmethod
    def requesting() -> FunctionModel:
        """Build a model that calls the approval gated tool.

        :returns: The model.
        """

        def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            return ModelResponse(parts=[ToolCallPart("shell", {"command": "docker compose ps"})])

        return scripted(answer)

    def approving_context(
        self,
        root: Path,
        *,
        client: JiraClient | None = None,
        feedback: FeedbackChannel | None = None,
    ) -> ErrandContext:
        """Build the approval gated context.

        :param root: The tree to read.
        :param client: The Jira client.
        :param feedback: The question channel.
        :returns: The context.
        """
        return self.Approving(
            settings=Settings(),
            registry=ModelRegistry.for_testing([ACTOR_ROLE], model=self.requesting()),
            root=root,
            client=client,
            feedback=feedback,
            capabilities=[],
        )

    async def test_a_request_becomes_a_question(self, tmp_path: Path) -> None:
        api = FakeApi()
        feedback = FeedbackChannel(records=MemoryRecordStore(), client=make_client(api))
        context = self.approving_context(tmp_path, client=make_client(api), feedback=feedback)
        result = await OpsRun(context=context).run(make_item())
        assert result.blocked is True
        assert len(result.questions) == 1
        asked = feedback.get(ISSUE_KEY, result.questions[0])
        assert asked is not None
        assert asked.kind is QuestionKind.APPROVAL
        assert asked.tool_call_id
        assert "docker compose ps" in asked.context

    async def test_a_blocked_run_delivers_nothing(self, tmp_path: Path) -> None:
        """It waits. A comment claiming a result would be a lie."""
        api = FakeApi()
        feedback = FeedbackChannel(records=MemoryRecordStore(), client=make_client(api))
        context = self.approving_context(tmp_path, client=make_client(api), feedback=feedback)
        result = await OpsRun(context=context).run(make_item())
        assert result.summary == ""
        # The question itself is a comment. What is absent is the delivery comment, which
        # would claim a result the run never reached.
        assert len(api.added) == 1
        assert "changed no file" not in api.added[0][1]

    async def test_no_channel_asks_nobody_and_still_blocks(self, tmp_path: Path) -> None:
        """A worker with no question channel cannot ask, and must not pretend it ran."""
        context = self.approving_context(tmp_path)
        result = await OpsRun(context=context).run(make_item())
        assert result.questions == []
        assert result.summary == ""

    async def test_a_blocked_run_has_not_failed(self, tmp_path: Path) -> None:
        """The worker keeps the lease on a blocked item and releases it on a failed one."""
        context = self.approving_context(tmp_path)
        result = await OpsRun(context=context).run(make_item())
        assert result.failed is False


class TestTheComments:
    def test_every_comment_says_the_run_changed_nothing(self) -> None:
        """A reader arriving at the issue wants that answered before anything else."""
        result = ErrandResult(kind=WorkKind.OPS, issue_key=ISSUE_KEY, run_id="errand-1")
        for body in (ops_comment(result), report_comment(result), ticket_comment(result)):
            assert "changed no file" in body
            assert "no pull request" in body

    def test_an_unfinished_ops_run_says_so(self) -> None:
        result = ErrandResult(
            kind=WorkKind.OPS, issue_key=ISSUE_KEY, run_id="errand-1", summary="I got partway"
        )
        assert "unfinished" in ops_comment(result)

    def test_a_ticket_comment_names_the_children_whose_link_failed(self) -> None:
        """The list is the backup trail when the link type name is wrong."""
        result = ErrandResult(
            kind=WorkKind.TICKET,
            issue_key=ISSUE_KEY,
            run_id="errand-1",
            filed=["SOD-9", "SOD-10"],
            linked=["SOD-9"],
        )
        body = ticket_comment(result)
        assert "SOD-9" in body
        assert "SOD-10 (no link" in body

    def test_a_summary_line_reads_at_a_glance(self) -> None:
        result = ErrandResult(
            kind=WorkKind.TICKET,
            issue_key=ISSUE_KEY,
            run_id="errand-1",
            filed=["SOD-9"],
            linked=["SOD-9"],
        )
        assert "filed 1, linked 1" in result.summarize()
