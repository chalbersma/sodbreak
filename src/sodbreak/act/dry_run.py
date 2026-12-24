"""An executor that runs the whole Act stage and calls no model.

This is what ``--dry-run`` uses, and it does three jobs.

It proves the pipeline
    A dry run walks the same path a real run walks. The workspace is created, the plan is
    read, a file changes, a commit lands on the work branch, and the diff reaches the blob
    store. So a cycle test exercises the engine end to end with no container, no key, and
    no spend.

It gives a person a readable artifact
    The note file lists each step with its intent, its targets, and its acceptance
    criteria. A reviewer reads the plan as a file in the branch rather than as a record in
    a table.

It is the safe default for a new repository
    A first cycle against an unfamiliar repository should change nothing a person did not
    read. So the operator runs a dry cycle, reads the note, and then runs for real.

The note is one file under :data:`NOTE_DIR`, inside the working tree. Nothing else on disk
is touched, and the executor writes no file outside the requested root.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import TYPE_CHECKING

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
from sodbreak.logging import get_logger
from sodbreak.models.plan import Risk
from sodbreak.models.usage import Usage

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.models.plan import PlanStep

__all__ = ["NOTE_DIR", "DryRunExecutor", "note_for", "step_note"]

LOGGER = get_logger(__name__)

#: Where the note lands, relative to the working tree root.
NOTE_DIR = ".sodbreak"


def _now() -> dt.datetime:
    """Return the current time, with a zone attached.

    :returns: The current UTC time.
    """
    return dt.datetime.now(tz=dt.UTC)


def step_note(step: PlanStep) -> str:
    """Render one plan step as a markdown section.

    :param step: The step to render.
    :returns: The section text, with no trailing newline.
    """
    lines = [f"## {step.id}: {step.intent}", "", f"Risk: {step.risk}"]
    if step.targets:
        lines += ["", f"Advances: {', '.join(step.targets)}"]
    if step.depends_on:
        lines += ["", f"Depends on: {', '.join(step.depends_on)}"]
    if step.files:
        lines += ["", "Files this step expects to touch:", ""]
        lines += [f"- `{name}`" for name in step.files]
    if step.acceptance:
        lines += ["", "A reviewer confirms this step by:", ""]
        lines += [f"- {item}" for item in step.acceptance]
    return "\n".join(lines)


def note_for(request: ActRequest) -> str:
    """Render the whole note one dry run writes.

    :param request: The run this note describes.
    :raises ActError: The request names a step the plan does not hold.
    :returns: The markdown text, ending in a newline.
    """
    steps = request.steps()
    lines = [
        f"# Dry run of cycle {request.cycle_id}",
        "",
        "sodbreak made this file instead of changing the code. No model ran, and no",
        "command ran. Read the steps below, then run the cycle again without --dry-run.",
        "",
        f"- Branch: `{request.branch or 'none'}`",
        f"- Jira issue: {request.work_item_key or 'none'}",
        f"- Steps in this run: {len(steps)} of {len(request.plan.steps)}",
    ]
    if request.plan.rationale:
        lines += ["", "## Why this plan", "", request.plan.rationale]
    for step in steps:
        lines += ["", step_note(step)]
    if request.guidance:
        lines += ["", "## Target guidance the real run would read", "", request.guidance]
    return "\n".join(lines) + "\n"


class DryRunExecutor:
    """Carry out a plan on paper.

    :ivar name: The implementation name, recorded on every result.
    :ivar write_note: Write the note file. ``False`` leaves the working tree untouched,
        which suits a caller that only wants the step outcomes.
    :ivar ask_approval: Raise one question per high risk step, as a real run would. Off by
        default, because a dry run that blocks on a person is a poor default.
    """

    name = "dry-run"

    def __init__(self, *, write_note: bool = True, ask_approval: bool = False) -> None:
        """Set up the executor.

        :param write_note: Write the note file into the working tree.
        :param ask_approval: Raise a question for each high risk step.
        """
        self.write_note = write_note
        self.ask_approval = ask_approval

    def note_path(self, request: ActRequest) -> Path:
        """Return the file this run writes.

        :param request: The run.
        :returns: The path, inside the working tree.
        """
        return Path(request.root) / NOTE_DIR / f"act-{request.cycle_id}.md"

    async def run(self, request: ActRequest) -> ActResult:
        """Walk the plan, write the note, and report every step as done.

        :param request: The work, the working tree, and the ceilings.
        :raises ActError: The working tree is absent, or a step id is unknown.
        :returns: The result, with zero usage and ``dry_run`` set.
        """
        root = Path(request.root)
        if not root.is_dir():
            raise ActError(f"the working tree {root} does not exist, so Act cannot run")
        steps = request.steps()
        if not steps:
            raise ActError(f"cycle {request.cycle_id} holds no plan step to run")

        events = [
            ActEvent(
                type="brief",
                at=_now(),
                payload={
                    "executor": self.name,
                    "cycle_id": request.cycle_id,
                    "branch": request.branch,
                    "steps": [step.id for step in steps],
                },
            )
        ]
        outcomes: list[ActStepOutcome] = []
        questions: list[ActQuestion] = []
        for step in steps:
            blocked = self.ask_approval and step.risk is Risk.HIGH
            if blocked:
                questions.append(
                    ActQuestion(
                        tool_call_id=f"{request.run_id()}-{step.id}",
                        tool_name="dry_run",
                        text=f"Step {step.id} is high risk. Approve it before the next run?",
                        arguments={"intent": step.intent},
                        step_id=step.id,
                    )
                )
            outcomes.append(
                ActStepOutcome(
                    step_id=step.id,
                    status=ActStepStatus.BLOCKED if blocked else ActStepStatus.DONE,
                    summary=(
                        f"a dry run described {step.id} and changed no code"
                        if not blocked
                        else f"{step.id} waits on an approval"
                    ),
                )
            )
            events.append(
                ActEvent(
                    type="step",
                    at=_now(),
                    payload={"step_id": step.id, "intent": step.intent, "blocked": blocked},
                )
            )

        changed: list[str] = []
        if self.write_note:
            path = self.note_path(request)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(note_for(request), encoding="utf-8")
            changed = [str(path.relative_to(root))]
            for outcome in outcomes:
                outcome.changed_files = list(changed)
            events.append(ActEvent(type="write", at=_now(), payload={"files": changed}))

        LOGGER.info(
            "a dry run described %s steps of cycle %s and changed no code",
            len(steps),
            request.cycle_id,
        )
        events.append(
            ActEvent(
                type="result",
                at=_now(),
                payload={"steps": len(outcomes), "questions": len(questions)},
            )
        )
        return ActResult(
            cycle_id=request.cycle_id,
            executor=self.name,
            output=f"dry run: {len(steps)} steps described, nothing changed",
            usage=Usage(),
            steps=outcomes,
            events=events,
            tool_calls=["write_file"] if self.write_note else [],
            questions=questions,
            stopped=StopReason.BLOCKED if questions else StopReason.FINISHED,
            dry_run=True,
        )
