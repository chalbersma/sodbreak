"""Tests for the Act contract.

The contract is the blast wall around an Alpha dependency, so it gets its own tests. Two
properties carry the weight.

1. **An unknown step id raises.** A run that silently dropped a step would report success
   for work nobody did.
2. **A blocked run is neither a success nor a failure.** It waits on a person, and the
   engine has to tell the three apart.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from sodbreak.act.protocol import (
    ActError,
    ActEvent,
    ActExecutor,
    ActQuestion,
    ActRequest,
    ActResult,
    ActStepOutcome,
    ActStepStatus,
    SandboxUnavailableError,
    StopReason,
)
from sodbreak.models.plan import Plan, PlanStep


def plan_with(*ids: str) -> Plan:
    """Build a plan holding one step per id.

    :param ids: The step ids.
    :returns: The plan.
    """
    return Plan(
        cycle_id="c-1",
        steps=[PlanStep(id=step_id, intent=f"do {step_id}") for step_id in ids],
        rationale="because the council asked",
    )


def request_for(*ids: str, step_ids: list[str] | None = None) -> ActRequest:
    """Build a request against a plan holding one step per id.

    :param ids: The plan's step ids.
    :param step_ids: The subset to run.
    :returns: The request.
    """
    return ActRequest(
        cycle_id="c-1",
        root=Path.cwd(),
        plan=plan_with(*ids),
        step_ids=list(step_ids or []),
    )


class TestChoosingTheSteps:
    """An empty step list runs the whole plan, and an unknown id raises."""

    def test_no_step_ids_runs_every_step(self) -> None:
        request = request_for("step-1", "step-2")
        assert [step.id for step in request.steps()] == ["step-1", "step-2"]

    def test_a_subset_comes_back_in_plan_order(self) -> None:
        """The plan order holds the dependencies, so the request order cannot win."""
        request = request_for("step-1", "step-2", "step-3", step_ids=["step-3", "step-1"])
        assert [step.id for step in request.steps()] == ["step-1", "step-3"]

    def test_an_unknown_step_id_raises(self) -> None:
        request = request_for("step-1", step_ids=["step-9"])
        with pytest.raises(ActError, match="step-9"):
            request.steps()

    def test_the_error_lists_the_steps_the_plan_holds(self) -> None:
        request = request_for("step-1", step_ids=["step-9"])
        with pytest.raises(ActError, match="step-1"):
            request.steps()

    def test_an_empty_plan_returns_no_step(self) -> None:
        assert request_for().steps() == []


class TestTheRunId:
    """A retry gets its own id, so it writes over nothing."""

    def test_the_first_attempt_has_a_plain_id(self) -> None:
        assert request_for("step-1").run_id() == "c-1-act"

    def test_a_retry_carries_the_attempt_number(self) -> None:
        request = request_for("step-1")
        request.attempt = 2
        assert request.run_id() == "c-1-act-r2"


class TestTheStepOutcome:
    """One outcome per step, and only ``done`` counts as finished."""

    def test_done_succeeded(self) -> None:
        outcome = ActStepOutcome(step_id="step-1", status=ActStepStatus.DONE)
        assert outcome.succeeded() is True

    @pytest.mark.parametrize(
        "status",
        [ActStepStatus.FAILED, ActStepStatus.SKIPPED, ActStepStatus.BLOCKED],
    )
    def test_nothing_else_succeeded(self, status: ActStepStatus) -> None:
        assert ActStepOutcome(step_id="step-1", status=status).succeeded() is False

    def test_a_step_id_cannot_be_empty(self) -> None:
        with pytest.raises(ValueError, match="step_id"):
            ActStepOutcome(step_id="")


class TestTheResult:
    """Success, failure, and waiting are three states, not two."""

    def test_a_clean_run_succeeded(self) -> None:
        result = ActResult(
            cycle_id="c-1",
            steps=[ActStepOutcome(step_id="step-1", status=ActStepStatus.DONE)],
        )
        assert result.succeeded is True
        assert result.blocked is False

    def test_a_failed_step_sinks_the_run(self) -> None:
        result = ActResult(
            cycle_id="c-1",
            steps=[
                ActStepOutcome(step_id="step-1", status=ActStepStatus.DONE),
                ActStepOutcome(step_id="step-2", status=ActStepStatus.FAILED, error="boom"),
            ],
        )
        assert result.succeeded is False
        assert [step.step_id for step in result.failed_steps()] == ["step-2"]

    def test_a_skipped_step_does_not_sink_the_run(self) -> None:
        """The Observe stage judges unfinished work. Act only reports it."""
        result = ActResult(
            cycle_id="c-1",
            steps=[ActStepOutcome(step_id="step-1", status=ActStepStatus.SKIPPED)],
        )
        assert result.succeeded is True

    def test_a_blocked_run_has_not_succeeded(self) -> None:
        result = ActResult(
            cycle_id="c-1",
            steps=[ActStepOutcome(step_id="step-1", status=ActStepStatus.BLOCKED)],
            questions=[ActQuestion(tool_call_id="call-1", text="Approve the push?")],
            stopped=StopReason.BLOCKED,
        )
        assert result.blocked is True
        assert result.succeeded is False

    def test_an_error_sinks_the_run(self) -> None:
        result = ActResult(cycle_id="c-1", error="the model stopped")
        assert result.succeeded is False

    def test_the_summary_counts_the_finished_steps(self) -> None:
        result = ActResult(
            cycle_id="c-1",
            steps=[
                ActStepOutcome(step_id="step-1", status=ActStepStatus.DONE),
                ActStepOutcome(step_id="step-2", status=ActStepStatus.FAILED),
            ],
            tool_calls=["read_file", "shell"],
        )
        assert result.summary() == "1/2 steps, 2 tool calls"

    def test_the_summary_names_a_waiting_question(self) -> None:
        result = ActResult(
            cycle_id="c-1",
            questions=[ActQuestion(tool_call_id="call-1", text="Approve it?")],
            stopped=StopReason.BLOCKED,
        )
        assert "1 waiting on a person" in result.summary()
        assert "stopped: blocked" in result.summary()


class TestTheTranscript:
    """The transcript is JSON Lines, in the shape a council transcript already uses."""

    def test_one_line_per_event(self) -> None:
        now = dt.datetime(2026, 12, 8, tzinfo=dt.UTC)
        result = ActResult(
            cycle_id="c-1",
            events=[
                ActEvent(type="brief", at=now, payload={"steps": 1}),
                ActEvent(type="result", at=now),
            ],
        )
        lines = result.transcript_jsonl().splitlines()
        assert len(lines) == 2
        assert '"type":"brief"' in lines[0]

    def test_no_event_renders_an_empty_string(self) -> None:
        assert ActResult(cycle_id="c-1").transcript_jsonl() == ""

    def test_an_event_type_cannot_be_empty(self) -> None:
        with pytest.raises(ValueError, match="type"):
            ActEvent(type="", at=dt.datetime(2026, 12, 8, tzinfo=dt.UTC))


class TestTheQuestion:
    """A question without its tool call id cannot be answered."""

    def test_the_tool_call_id_is_required(self) -> None:
        with pytest.raises(ValueError, match="tool_call_id"):
            ActQuestion(tool_call_id="", text="Approve it?")

    def test_the_summary_names_the_tool(self) -> None:
        question = ActQuestion(tool_call_id="call-1", tool_name="shell", text="Approve it?")
        assert question.summary() == "shell: Approve it?"

    def test_an_unnamed_tool_leaves_the_text_alone(self) -> None:
        assert ActQuestion(tool_call_id="call-1", text="Approve it?").summary() == "Approve it?"


class TestTheProtocol:
    """The Protocol is runtime checkable, so the engine can verify an injected executor."""

    def test_an_object_with_a_name_and_a_run_satisfies_it(self) -> None:
        class Stub:
            name = "stub"

            async def run(self, request: ActRequest) -> ActResult:
                return ActResult(cycle_id=request.cycle_id)

        assert isinstance(Stub(), ActExecutor)

    def test_an_object_without_run_does_not(self) -> None:
        class Stub:
            name = "stub"

        assert not isinstance(Stub(), ActExecutor)


class TestTheErrors:
    """A missing sandbox extra is an Act error, so one handler covers both."""

    def test_the_sandbox_error_is_an_act_error(self) -> None:
        assert issubclass(SandboxUnavailableError, ActError)
