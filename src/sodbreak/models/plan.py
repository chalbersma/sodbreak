"""The plan the meta council writes, and one step of it.

One meta council runs per cycle, not one per target. Each member drafts a plan as
structured output. The members then debate the drafts, and the president merges them into
one plan.

A step names the targets it advances. That naming is what makes the audit trail join up. A
reviewer reading a diff can find the plan step that asked for it, the target it advances,
and the council verdict that motivated it. The commit trailer carries both ids.

:attr:`Plan.president_model` carries one more piece of that trail. It names the model that
merged the drafts, and the commit trailer credits it as a co-author. See
:mod:`sodbreak.llm.authors`.
"""

from __future__ import annotations

import collections
import enum
from datetime import datetime

from pydantic import BaseModel, Field, field_validator

__all__ = ["Plan", "PlanStep", "Risk"]


class Risk(enum.StrEnum):
    """How much damage a step could do if the agent gets it wrong.

    The Act stage reads this. A high risk step runs with a tighter tool budget, and the
    engine may route it to a human instead.
    """

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class PlanStep(BaseModel):
    """One unit of work the Act stage carries out.

    :attr:`acceptance` is the field that makes a step checkable. A step with no acceptance
    criteria cannot be verified, so the Observe stage would have nothing to measure.
    """

    id: str = Field(
        min_length=1,
        description="Short id, such as step-3. The commit trailer carries it.",
    )
    intent: str = Field(min_length=1, description="What this step changes, in one sentence.")
    targets: list[str] = Field(
        default_factory=list,
        description="Target ids this step advances. The commit trailer lists them.",
    )
    acceptance: list[str] = Field(
        default_factory=list,
        description="How a reviewer confirms the step succeeded.",
    )
    files: list[str] = Field(
        default_factory=list,
        description="Files the step likely touches. A hint, not a limit.",
    )
    risk: Risk = Risk.LOW
    depends_on: list[str] = Field(
        default_factory=list,
        description="Step ids that must finish first.",
    )

    def commit_trailer(self) -> str:
        """Render the trailer lines this step contributes to a commit message.

        :returns: The ``Advances`` and ``Plan-Step`` lines, or an empty string with no
            targets.
        """
        if not self.targets:
            return f"Plan-Step: {self.id}"
        return f"Advances: {', '.join(self.targets)}\nPlan-Step: {self.id}"


class Plan(BaseModel):
    """One ordered plan for one cycle."""

    cycle_id: str = Field(min_length=1)
    steps: list[PlanStep] = Field(default_factory=list)
    rationale: str = Field(default="", description="Why this plan, written by the president.")
    president_id: str | None = None
    president_model: str = Field(
        default="",
        description=(
            "The model the president ran on, as provider:model. The commit trailer credits "
            "it as a co-author. Empty when no model wrote the plan."
        ),
    )
    work_item_key: str | None = Field(
        default=None,
        description="The Jira issue that supplied the work, when one did.",
    )
    created_at: datetime | None = None

    @field_validator("steps")
    @classmethod
    def _step_ids_are_unique(cls, value: list[PlanStep]) -> list[PlanStep]:
        """Reject a plan holding two steps with one id.

        A commit trailer names a step by id. A duplicate id would make the audit trail
        ambiguous, which defeats the reason the trailer exists.

        :param value: The steps.
        :raises ValueError: Two steps share an id.
        :returns: The unchanged steps.
        """
        counts = collections.Counter(step.id for step in value)
        duplicates = sorted(step_id for step_id, count in counts.items() if count > 1)
        if duplicates:
            raise ValueError(f"plan holds a duplicate step id: {duplicates}")
        return value

    def step(self, step_id: str) -> PlanStep:
        """Return one step by id.

        :param step_id: The step id.
        :raises KeyError: The plan holds no such step.
        :returns: The step.
        """
        for step in self.steps:
            if step.id == step_id:
                return step
        known = ", ".join(step.id for step in self.steps) or "none"
        raise KeyError(f"no step named {step_id!r}. Steps: {known}")

    def steps_for_target(self, target_id: str) -> list[PlanStep]:
        """Return every step that advances one target.

        :param target_id: The target id.
        :returns: The matching steps, in plan order.
        """
        return [step for step in self.steps if target_id in step.targets]

    def targets(self) -> list[str]:
        """Return every target this plan advances, with no repeat.

        :returns: The target ids, sorted.
        """
        return sorted({target for step in self.steps for target in step.targets})

    def unresolved_dependencies(self) -> dict[str, list[str]]:
        """Return the dependencies that name a step the plan does not hold.

        The meta council writes the step ids, and a model may name a step it never wrote.
        So the engine checks this before it runs anything.

        :returns: A mapping of step id to the missing dependency ids. Empty when the plan
            is sound.
        """
        known = {step.id for step in self.steps}
        broken = {
            step.id: sorted(set(step.depends_on) - known)
            for step in self.steps
            if set(step.depends_on) - known
        }
        return broken
