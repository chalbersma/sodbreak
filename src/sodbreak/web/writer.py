"""The two writes the web process owns.

The web process reads almost everything and writes two things. A person answers a question,
and a person confirms or rejects a maturity change. Those are the two decisions the loop
cannot make for itself.

:class:`~sodbreak.jira.feedback.FeedbackChannel` already owns the answer path, and it
writes the record without reaching Jira. So this module holds the maturity decision alone.

Promotion is the one decision with no undo that matters. Raising maturity activates new
targets, and a new target starts low, so the dashboard drops right after the change. A
person who did not ask for that reads it as a fault. That is why
``project.promote_confirm`` exists, and why this write sits behind a form rather than
behind an API call.

:var REJECTED: What a rejected proposal records as its reason prefix.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sodbreak.logging import get_logger
from sodbreak.loop.engine import apply_proposal, project_record
from sodbreak.models.score import MaturityMove, ProjectState
from sodbreak.storage.keys import project_key

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.storage.base import RecordStore

__all__ = ["REJECTED", "ProposalError", "StoreWriter"]

LOGGER = get_logger(__name__)

#: What a rejected proposal records as its reason prefix.
REJECTED = "rejected by"


class ProposalError(Exception):
    """A maturity decision cannot apply.

    The message says why in one sentence, because a form shows it to a person.
    """


@dataclass(slots=True)
class StoreWriter:
    """Write the project decision a person makes.

    :ivar records: The record store.
    :ivar project_id: Which project the decision applies to.
    """

    records: RecordStore
    project_id: str = "sodbreak"

    def confirm_proposal(self, *, by: str = "web") -> ProjectState:
        """Carry out the open maturity proposal.

        The read and the write are two calls, so two people confirming at the same moment
        both succeed and the second one is a repeat of the first. That is safe here,
        because :func:`~sodbreak.loop.engine.apply_proposal` returns the state unchanged
        once the proposal is applied. ``possible_todo.md`` records the conditional write.

        :param by: Who confirmed. It goes into the log line.
        :raises ProposalError: No proposal waits, or it already applied.
        :returns: The new project state.
        """
        state = self._state()
        proposal = state.proposal
        if proposal is None or proposal.move is MaturityMove.HOLD:
            raise ProposalError("no maturity proposal is waiting on a decision")
        if proposal.applied:
            raise ProposalError("that proposal already applied")
        moved = apply_proposal(state)
        self.records.put(project_record(moved))
        LOGGER.info(
            "a person confirmed a maturity change",
            extra={
                "project": self.project_id,
                "move": str(proposal.move),
                "from": proposal.from_maturity,
                "to": proposal.to_maturity,
                "by": by,
            },
        )
        return moved

    def reject_proposal(self, *, by: str = "web") -> ProjectState:
        """Refuse the open maturity proposal.

        A refusal marks the proposal applied and leaves the maturity alone, so the
        dashboard stops asking. The reason records who refused it, because the next cycle
        may raise the same proposal and a reader needs to know this one was seen.

        :param by: Who refused it.
        :raises ProposalError: No proposal waits, or it already applied.
        :returns: The new project state.
        """
        state = self._state()
        proposal = state.proposal
        if proposal is None or proposal.move is MaturityMove.HOLD:
            raise ProposalError("no maturity proposal is waiting on a decision")
        if proposal.applied:
            raise ProposalError("that proposal already applied")
        refused = proposal.model_copy(
            update={
                "move": MaturityMove.HOLD,
                "to_maturity": proposal.from_maturity,
                "applied": True,
                "reason": f"{REJECTED} {by}. It read: {proposal.reason}".strip(),
            }
        )
        moved = state.model_copy(
            update={"proposal": refused, "updated_at": dt.datetime.now(tz=dt.UTC)}
        )
        self.records.put(project_record(moved))
        LOGGER.info(
            "a person refused a maturity change",
            extra={"project": self.project_id, "by": by},
        )
        return moved

    def _state(self) -> ProjectState:
        """Read the project record.

        :raises ProposalError: The store holds no project record, so no cycle has run.
        :returns: The project state.
        """
        pk, sk = project_key(self.project_id)
        found = self.records.get(pk, sk)
        if found is None:
            raise ProposalError(f"no project record exists for {self.project_id!r}")
        return ProjectState.model_validate(found.data)
