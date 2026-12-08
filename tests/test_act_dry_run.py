"""Tests for the executor that calls no model.

This executor is the safe default for a new repository, and it is how the cycle tests run
end to end with no container and no key. So two properties need proof.

1. **The note stays inside the working tree.** A dry run must change nothing a person did
   not ask for.
2. **Every step gets an outcome.** The engine reads the outcomes, so a dry run has to fill
   them the same way a real run does.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sodbreak.act.dry_run import NOTE_DIR, DryRunExecutor, note_for, step_note
from sodbreak.act.protocol import ActError, ActRequest, ActStepStatus, StopReason
from sodbreak.models.plan import Plan, PlanStep, Risk


@pytest.fixture
def plan() -> Plan:
    """Build a two step plan, one of them high risk.

    :returns: The plan.
    """
    return Plan(
        cycle_id="c-1",
        rationale="The injection target fails, so close the hole first.",
        steps=[
            PlanStep(
                id="step-1",
                intent="Parameterize the user lookup query",
                targets=["owasp-a03-injection"],
                acceptance=["No formatted SQL string remains in the module"],
                files=["src/app/users.py"],
            ),
            PlanStep(
                id="step-2",
                intent="Drop the legacy admin endpoint",
                targets=["owasp-a01-access-control"],
                risk=Risk.HIGH,
                depends_on=["step-1"],
            ),
        ],
    )


@pytest.fixture
def request_in(tmp_path: Path, plan: Plan) -> ActRequest:
    """Build a request against a real directory.

    :param tmp_path: The pytest temporary directory.
    :param plan: The plan to carry out.
    :returns: The request.
    """
    return ActRequest(
        cycle_id="c-1",
        root=tmp_path,
        plan=plan,
        work_item_key="SOD-412",
        branch="sodbreak/sod-412",
        guidance="Never build SQL with a format string.",
        dry_run=True,
    )


class TestTheStepNote:
    """One markdown section per step, so the review is a reading task."""

    def test_the_heading_carries_the_id_and_the_intent(self, plan: Plan) -> None:
        assert step_note(plan.steps[0]).startswith("## step-1: Parameterize")

    def test_the_targets_appear(self, plan: Plan) -> None:
        assert "Advances: owasp-a03-injection" in step_note(plan.steps[0])

    def test_the_acceptance_criteria_appear(self, plan: Plan) -> None:
        assert "- No formatted SQL string remains in the module" in step_note(plan.steps[0])

    def test_the_dependencies_appear(self, plan: Plan) -> None:
        assert "Depends on: step-1" in step_note(plan.steps[1])

    def test_a_step_with_no_files_names_none(self, plan: Plan) -> None:
        assert "Files this step expects to touch" not in step_note(plan.steps[1])


class TestTheNote:
    """The whole note names the branch, the issue, and every step."""

    def test_the_branch_and_the_issue_appear(self, request_in: ActRequest) -> None:
        text = note_for(request_in)
        assert "sodbreak/sod-412" in text
        assert "SOD-412" in text

    def test_the_rationale_appears(self, request_in: ActRequest) -> None:
        assert "close the hole first" in note_for(request_in)

    def test_the_guidance_appears(self, request_in: ActRequest) -> None:
        """A reviewer reads the policy the steps advance, not only the steps."""
        assert "Never build SQL with a format string." in note_for(request_in)

    def test_the_step_count_names_the_subset(self, request_in: ActRequest) -> None:
        request_in.step_ids = ["step-2"]
        assert "Steps in this run: 1 of 2" in note_for(request_in)

    def test_the_note_ends_in_a_newline(self, request_in: ActRequest) -> None:
        assert note_for(request_in).endswith("\n")


class TestRunning:
    """The run writes one note, reports every step, and makes no model call."""

    async def test_the_note_lands_inside_the_working_tree(self, request_in: ActRequest) -> None:
        executor = DryRunExecutor()
        await executor.run(request_in)
        path = Path(request_in.root) / NOTE_DIR / "act-c-1.md"
        assert path.is_file()
        assert "step-1" in path.read_text(encoding="utf-8")

    async def test_nothing_else_appears_in_the_tree(self, request_in: ActRequest) -> None:
        await DryRunExecutor().run(request_in)
        found = sorted(
            str(path.relative_to(request_in.root))
            for path in Path(request_in.root).rglob("*")
            if path.is_file()
        )
        assert found == [f"{NOTE_DIR}/act-c-1.md"]

    async def test_every_step_reports_done(self, request_in: ActRequest) -> None:
        result = await DryRunExecutor().run(request_in)
        assert [step.step_id for step in result.steps] == ["step-1", "step-2"]
        assert all(step.status is ActStepStatus.DONE for step in result.steps)

    async def test_the_result_says_it_was_a_dry_run(self, request_in: ActRequest) -> None:
        result = await DryRunExecutor().run(request_in)
        assert result.dry_run is True
        assert result.executor == "dry-run"
        assert result.stopped is StopReason.FINISHED

    async def test_the_run_costs_nothing(self, request_in: ActRequest) -> None:
        """This is what makes a cycle test free, so it gets an assertion."""
        result = await DryRunExecutor().run(request_in)
        assert result.usage.usd == 0.0
        assert result.usage.requests == 0

    async def test_the_changed_file_is_reported(self, request_in: ActRequest) -> None:
        result = await DryRunExecutor().run(request_in)
        assert result.steps[0].changed_files == [f"{NOTE_DIR}/act-c-1.md"]

    async def test_the_transcript_holds_the_brief_and_the_result(
        self, request_in: ActRequest
    ) -> None:
        result = await DryRunExecutor().run(request_in)
        assert [event.type for event in result.events] == [
            "brief",
            "step",
            "step",
            "write",
            "result",
        ]

    async def test_a_subset_runs_alone(self, request_in: ActRequest) -> None:
        request_in.step_ids = ["step-2"]
        result = await DryRunExecutor().run(request_in)
        assert [step.step_id for step in result.steps] == ["step-2"]

    async def test_writing_can_be_turned_off(self, request_in: ActRequest) -> None:
        result = await DryRunExecutor(write_note=False).run(request_in)
        assert not (Path(request_in.root) / NOTE_DIR).exists()
        assert result.tool_calls == []

    async def test_an_absent_working_tree_raises(self, request_in: ActRequest) -> None:
        request_in.root = Path(request_in.root) / "absent"
        with pytest.raises(ActError, match="does not exist"):
            await DryRunExecutor().run(request_in)

    async def test_an_empty_plan_raises(self, tmp_path: Path) -> None:
        """A cycle with nothing to do is a planning failure, not an Act result."""
        request = ActRequest(cycle_id="c-1", root=tmp_path, plan=Plan(cycle_id="c-1"))
        with pytest.raises(ActError, match="no plan step"):
            await DryRunExecutor().run(request)

    async def test_an_unknown_step_id_raises(self, request_in: ActRequest) -> None:
        request_in.step_ids = ["step-9"]
        with pytest.raises(ActError, match="step-9"):
            await DryRunExecutor().run(request_in)


class TestAskingForApproval:
    """A dry run can rehearse the approval gate, and it does not by default."""

    async def test_the_default_asks_nothing(self, request_in: ActRequest) -> None:
        result = await DryRunExecutor().run(request_in)
        assert result.questions == []

    async def test_a_high_risk_step_raises_a_question(self, request_in: ActRequest) -> None:
        result = await DryRunExecutor(ask_approval=True).run(request_in)
        assert [question.step_id for question in result.questions] == ["step-2"]
        assert result.stopped is StopReason.BLOCKED
        assert result.blocked is True

    async def test_the_low_risk_step_still_finishes(self, request_in: ActRequest) -> None:
        result = await DryRunExecutor(ask_approval=True).run(request_in)
        statuses = {step.step_id: step.status for step in result.steps}
        assert statuses == {
            "step-1": ActStepStatus.DONE,
            "step-2": ActStepStatus.BLOCKED,
        }

    async def test_the_question_carries_the_run_id(self, request_in: ActRequest) -> None:
        """The engine matches an answer by the id, so it cannot be invented twice."""
        result = await DryRunExecutor(ask_approval=True).run(request_in)
        assert result.questions[0].tool_call_id == "c-1-act-step-2"


class TestTheNotePath:
    """One note per cycle, so a second run writes over its own file."""

    def test_the_path_names_the_cycle(self, request_in: ActRequest) -> None:
        path = DryRunExecutor().note_path(request_in)
        assert path == Path(request_in.root) / NOTE_DIR / "act-c-1.md"
