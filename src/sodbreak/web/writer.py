"""The writes the web process owns.

The web process reads almost everything and writes three things. A person answers a
question. A person confirms or rejects a maturity change. A person returns a failed issue
to the queue. Those are the decisions the loop cannot make for itself.

:class:`~sodbreak.jira.feedback.FeedbackChannel` already owns the answer path, and it
writes the record without reaching Jira. So this module holds the other two.

Promotion is the one decision with no undo that matters. Raising maturity activates new
targets, and a new target starts low, so the dashboard drops right after the change. A
person who did not ask for that reads it as a fault. That is why
``project.promote_confirm`` exists, and why this write sits behind a form rather than
behind an API call.

A requeue is the opposite shape. It has an undo, because a second failure returns the item
to the same place. So it sits behind the API as well as behind a form. The write is small
on purpose. It moves one status and drops one lease. It starts no cycle, because a web
request must answer in milliseconds and a cycle runs for minutes. The worker picks the item
up on its next poll.

:var REJECTED: What a rejected proposal records as its reason prefix.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sodbreak.jira.queue import work_record
from sodbreak.logging import get_logger
from sodbreak.loop.engine import apply_proposal, project_record
from sodbreak.models.score import MaturityMove, ProjectState
from sodbreak.models.work import WorkItem, WorkItemStatus
from sodbreak.storage.keys import project_key, work_key

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.storage.base import RecordStore

__all__ = ["REJECTED", "ProposalError", "RequeueError", "StoreWriter"]

LOGGER = get_logger(__name__)

#: What a rejected proposal records as its reason prefix.
REJECTED = "rejected by"


class ProposalError(Exception):
    """A maturity decision cannot apply.

    The message says why in one sentence, because a form shows it to a person.
    """


class RequeueError(Exception):
    """A work item cannot return to the queue.

    The message says why in one sentence, because a form shows it to a person and the API
    puts it in the error body.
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

    def requeue(self, issue_key: str, *, by: str = "web") -> WorkItem:
        """Return one failed issue to the queue.

        A cycle that raises leaves the item in ``failed`` with no lease, and
        :meth:`~sodbreak.models.work.WorkItem.is_claimable` refuses a failed item outright.
        So the worker never looks at it again. This write moves the status back to
        ``queued``, and the worker claims it on the next poll.

        The failed cycle stays as it is. The worker runs a new cycle rather than resuming
        the old one, so the history keeps both. A person reading the item sees the failure
        and the retry beside each other, which is the record a repeated failure needs.

        Only a failed item qualifies. A queued item needs nothing. A leased or running item
        belongs to a worker, and clearing its status would let a second worker claim it
        while the first one still writes.

        :param issue_key: The Jira issue key.
        :param by: Who asked. It goes into the log line.
        :raises RequeueError: The store holds no such item, the status is not ``failed``,
            or another writer changed the item first.
        :returns: The queued item.
        """
        pk, sk = work_key(issue_key)
        found = self.records.get(pk, sk)
        if found is None:
            raise RequeueError(f"no work item exists for {issue_key}")
        item = WorkItem.model_validate(found.data)
        if item.status is not WorkItemStatus.FAILED:
            raise RequeueError(f"{issue_key} reads {item.status.value}. A requeue needs failed")
        queued = item.model_copy(
            update={
                "status": WorkItemStatus.QUEUED,
                "lease": None,
                "updated_at": dt.datetime.now(tz=dt.UTC),
            }
        )
        written = self.records.put_if_unchanged(
            work_record(queued, version=found.version + 1), found.version
        )
        if not written:
            raise RequeueError(f"another writer changed {issue_key}. Reload and try again")
        LOGGER.info(
            "a person returned a failed item to the queue",
            extra={"project": self.project_id, "issue": issue_key, "by": by},
        )
        return queued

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
