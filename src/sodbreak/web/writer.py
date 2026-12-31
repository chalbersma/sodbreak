"""The writes the web process owns.

The web process reads almost everything and writes nine things. A person answers a
question. A person confirms or rejects a maturity change. A person returns a failed issue
to the queue. A person starts a held issue early. A person releases a waiting issue for one
run. A person tells a cycle to run one more Act turn. A person asks for the Jira issue a
failing target deserves. A person asks for a score. A person sets the maturity the project
aims at. Those are the decisions the loop cannot make for itself.

:class:`~sodbreak.jira.feedback.FeedbackChannel` already owns the answer path, and it
writes the record without reaching Jira. So this module holds the other eight.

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

An early start is smaller still. It sets one flag and starts nothing, so the worker reads it
on the next poll. The flag never clears, because a delay that already elapsed makes it
meaningless.

A wait release has the same shape and the opposite lifetime. The flag clears when the lease
drops, because the ``sb:wait`` label stays on the issue and a label runs out of nothing. See
:meth:`StoreWriter.release_wait`.

A requested Jira issue is the one write that reaches outside this project. The web process
holds no Jira credential, so :meth:`StoreWriter.request_ticket` records the request and the
worker files the issue on its next idle poll. The record is small and the consequence is
not, so the route that calls it says so in its own docstring.

A requested Act turn follows the requeue pattern for the same reason, and
:mod:`sodbreak.loop.continuations` owns the queue it writes to. :meth:`StoreWriter.say`
delegates to it, so the worker and the web process share one record shape.

A requested score takes the same route through :mod:`sodbreak.loop.scoring_requests`, and it
is the most expensive of these writes. A council run calls a model once per member per round,
and a sweep runs one council per active target. So the page states what a press covers.

The maturity goal is the one write here that changes what every later cycle does. It decides
which targets are active, which decides what the councils score, what the quorum counts, and
which failures the groom files for. :meth:`StoreWriter.set_maturity` carries the argument.

:var REJECTED: What a rejected proposal records as its reason prefix.
:var TOKEN_MULTIPLIERS: The token multipliers a requeue may ask for.
:var MAX_TOKEN_MULTIPLIER: The largest multiplier the writer accepts.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sodbreak.jira.queue import work_record
from sodbreak.logging import get_logger
from sodbreak.loop.continuations import MAX_MESSAGE, ContinuationQueue
from sodbreak.loop.engine import apply_proposal, project_record
from sodbreak.loop.rejections import rejection_record
from sodbreak.loop.scoring_requests import ScoreRequestQueue
from sodbreak.models.cycle import AskKind, Cycle, CycleStatus
from sodbreak.models.project import Rejection
from sodbreak.models.score import (
    MAX_MATURITY,
    MIN_MATURITY,
    MaturityMove,
    ProjectState,
)
from sodbreak.models.work import WAIT_LABEL, TicketState, WorkItem, WorkItemStatus
from sodbreak.storage.keys import EVERY_TARGET, cycle_key, project_key, work_key

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.jira.groom import GroomChannel
    from sodbreak.models.cycle import Continuation
    from sodbreak.models.score import ScoreRequest
    from sodbreak.models.work import FrameworkTicket
    from sodbreak.storage.base import RecordStore

__all__ = [
    "MAX_TOKEN_MULTIPLIER",
    "REJECTED",
    "TOKEN_MULTIPLIERS",
    "MaturityError",
    "PauseError",
    "ProposalError",
    "RejectError",
    "RequeueError",
    "ScoreError",
    "StartNowError",
    "StoreWriter",
    "TicketError",
    "WaitError",
]

LOGGER = get_logger(__name__)

#: What a rejected proposal records as its reason prefix.
REJECTED = "rejected by"

#: The token multipliers a requeue may ask for, with the label a form shows.
#:
#: The form offers these four and nothing else. A person who retries a run that hit the
#: ceiling wants a bigger ceiling, not an arithmetic exercise, so the choices are coarse.
TOKEN_MULTIPLIERS: tuple[tuple[float, str], ...] = (
    (1.0, "the configured ceiling"),
    (1.5, "1.5 times the ceiling"),
    (2.0, "2 times the ceiling"),
    (3.0, "3 times the ceiling"),
)

#: The largest multiplier the writer accepts.
#:
#: The form cannot send anything else, but the API takes a number and an API caller is not a
#: form. A cycle that may spend three times its configured tokens is already a decision worth
#: making on purpose. So the writer refuses more than that rather than trusting the caller.
MAX_TOKEN_MULTIPLIER = 3.0


def _checked_multiplier(value: float | None) -> float | None:
    """Return the multiplier to store, or refuse it.

    ``1.0`` stores as ``None``. The two mean the same thing, and one representation keeps
    :meth:`sodbreak.loop.engine.CycleEngine.budget_for` from carrying two cases.

    :param value: What the caller asked for.
    :raises RequeueError: The value is at or below zero, or above
        :data:`MAX_TOKEN_MULTIPLIER`.
    :returns: The multiplier, or None for the configured ceiling.
    """
    if value is None or value == 1.0:
        return None
    if value <= 0.0:
        raise RequeueError("a token multiplier must be above zero")
    if value > MAX_TOKEN_MULTIPLIER:
        raise RequeueError(f"a token multiplier above {MAX_TOKEN_MULTIPLIER:g} is refused")
    return value


class ProposalError(Exception):
    """A maturity decision cannot apply.

    The message says why in one sentence, because a form shows it to a person.
    """


class RejectError(Exception):
    """A rejection cannot be recorded.

    The item is not done, the cycle is not its latest, the cycle is already rejected, or
    another writer won the race. The message says which, because a form shows it.
    """


class RequeueError(Exception):
    """A work item cannot return to the queue.

    The message says why in one sentence, because a form shows it to a person and the API
    puts it in the error body.
    """


class StartNowError(Exception):
    """A work item cannot start before its delay elapses.

    The message says why in one sentence, for the same two readers as
    :class:`RequeueError`.
    """


class WaitError(Exception):
    """A work item cannot be released from its ``sb:wait`` label.

    The message says why in one sentence, for the same two readers as
    :class:`RequeueError`.
    """


class TicketError(Exception):
    """No Jira issue can be requested for this target.

    The message says why in one sentence, for the same two readers as
    :class:`RequeueError`.
    """


class ScoreError(Exception):
    """No score can be requested for this target.

    The message says why in one sentence, for the same two readers as
    :class:`RequeueError`.
    """


class MaturityError(Exception):
    """The project maturity cannot move to that level.

    The message says why in one sentence, for the same two readers as
    :class:`RequeueError`.
    """


class PauseError(Exception):
    """The queue switch could not be written.

    The message says why in one sentence, for the same two readers as
    :class:`RequeueError`.
    """


@dataclass(slots=True)
class StoreWriter:
    """Write the project decision a person makes.

    :ivar records: The record store.
    :ivar project_id: Which project the decision applies to. It is required rather than
        defaulted, so a writer bound to no project fails at construction rather than writing
        into another project's records.
    :ivar groom: The framework issue channel, or ``None`` to request no issue. The channel
        this process holds carries no queue, so it writes a record and reaches no board.
    """

    records: RecordStore
    project_id: str
    groom: GroomChannel | None = None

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

    def requeue(
        self,
        issue_key: str,
        *,
        by: str = "web",
        token_multiplier: float | None = None,
        refresh_from_origin: bool = False,
        discard_commits: bool = False,
    ) -> WorkItem:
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

        A retry may also ask for more tokens. An Act run that reached the cycle token
        ceiling stops mid plan and reports the steps it did not reach, so running it again
        under the same ceiling reaches the same place. :attr:`token_multiplier` scales the
        ceiling for the next cycle alone.

        A retry may also ask for the commit origin holds. A person who fixed the branch by
        hand and pushed gets nothing from a retry today, because the mirror fetches that
        commit into ``refs/remotes/origin/`` and nothing moves the work branch onto it.
        :attr:`refresh_from_origin` resets the branch and the worktree onto the pushed
        commit before the next cycle starts. It discards whatever the failed run left
        uncommitted, which is the point rather than a side effect.

        A retry may instead ask for the branch to go away. A cycle can leave a branch worse
        than it found it, and every later cycle then builds on what it left.
        :attr:`discard_commits` resets the branch onto the default branch, so the next
        cycle starts from a clean base and its push forces with a lease.

        The two flags are refused together. They ask for opposite moves, so a person who
        set both has not decided which they want. The project holds a ``zen-refuse-ambiguity``
        target, and this is that rule.

        :param issue_key: The Jira issue key.
        :param by: Who asked. It goes into the log line.
        :param token_multiplier: Scale ``budget.max_cycle_tokens`` for the next cycle.
            ``None`` and ``1.0`` both leave the configured ceiling alone.
        :param refresh_from_origin: Reset the work branch onto the commit origin holds
            before the next cycle starts. This discards uncommitted work in the worktree.
        :param discard_commits: Reset the work branch onto the default branch before the
            next cycle starts. This discards every commit the branch holds.
        :raises RequeueError: The store holds no such item, the status is not ``failed``,
            both reset flags are set, the multiplier is out of range, or another writer
            changed the item first.
        :returns: The queued item.
        """
        if refresh_from_origin and discard_commits:
            raise RequeueError(
                "refresh_from_origin and discard_commits ask for opposite moves. "
                "Pick one. The refresh takes what origin holds for this branch, and the "
                "discard throws the branch away and starts from the default branch."
            )
        multiplier = _checked_multiplier(token_multiplier)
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
                "token_multiplier": multiplier,
                "refresh_from_origin": refresh_from_origin,
                "discard_commits": discard_commits,
                "requeued_by": by,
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
            extra={
                "project": self.project_id,
                "issue": issue_key,
                "by": by,
                "token_multiplier": multiplier,
                "refresh_from_origin": refresh_from_origin,
                "discard_commits": discard_commits,
            },
        )
        return queued

    def start_now(self, issue_key: str, *, by: str = "web") -> WorkItem:
        """Let one issue skip the rest of its start delay.

        A new issue waits ``jira.start_delay_seconds`` after Jira created it, because a
        person often keeps editing an issue after writing it. A person who finished writing
        sooner than that asks for the work here, and the worker claims the issue on its next
        poll.

        The flag never clears. Once the delay elapses it changes nothing, and a done or
        failed item is unclaimable whatever it says. So this differs from
        ``token_multiplier``, which a released lease clears because an attempt is over.

        Only a queued item qualifies. A leased or running item already started. A done or
        failed item is finished, and a failed one needs :meth:`requeue` instead.

        :param issue_key: The Jira issue key.
        :param by: Who asked. It goes into the log line.
        :raises StartNowError: The store holds no such item, the status is not ``queued``,
            or another writer changed the item first.
        :returns: The item, with the delay waived.
        """
        pk, sk = work_key(issue_key)
        found = self.records.get(pk, sk)
        if found is None:
            raise StartNowError(f"no work item exists for {issue_key}")
        item = WorkItem.model_validate(found.data)
        if item.status is not WorkItemStatus.QUEUED:
            raise StartNowError(f"{issue_key} reads {item.status.value}. A start needs queued")
        started = item.model_copy(
            update={
                "skip_start_delay": True,
                "started_by": by,
                "updated_at": dt.datetime.now(tz=dt.UTC),
            }
        )
        written = self.records.put_if_unchanged(
            work_record(started, version=found.version + 1), found.version
        )
        if not written:
            raise StartNowError(f"another writer changed {issue_key}. Reload and try again")
        LOGGER.info(
            "a person waived the start delay",
            extra={"project": self.project_id, "issue": issue_key, "by": by},
        )
        return started

    def release_wait(self, issue_key: str, *, by: str = "web") -> WorkItem:
        """Let one issue run once, despite its ``sb:wait`` label.

        ``sb:wait`` says the issue moves when a person says so and never on its own. This is
        how a person says so. The worker claims the issue on its next poll.

        **The release covers one run.** It differs from :meth:`start_now` on exactly this
        point. A waived start delay never has to be waived again, because the clock runs out
        on its own. A label does not run out. So the lease release clears this flag, and the
        item returns to waiting afterwards, which is what somebody who labelled the issue
        asked for. Removing the label instead would be sodbreak deciding that the wait is
        over, and sodbreak writes no Jira field.

        Only a queued item qualifies, for the same reasons :meth:`start_now` says so.

        :param issue_key: The Jira issue key.
        :param by: Who asked. It goes into the log line.
        :raises WaitError: The store holds no such item, the item carries no ``sb:wait``
            label, the status is not ``queued``, or another writer changed the item first.
        :returns: The item, released for one run.
        """
        pk, sk = work_key(issue_key)
        found = self.records.get(pk, sk)
        if found is None:
            raise WaitError(f"no work item exists for {issue_key}")
        item = WorkItem.model_validate(found.data)
        if WAIT_LABEL not in {label.casefold() for label in item.labels}:
            raise WaitError(f"{issue_key} carries no {WAIT_LABEL} label, so nothing holds it")
        if item.status is not WorkItemStatus.QUEUED:
            raise WaitError(f"{issue_key} reads {item.status.value}. A release needs queued")
        released = item.model_copy(
            update={
                "skip_wait_label": True,
                "released_by": by,
                "updated_at": dt.datetime.now(tz=dt.UTC),
            }
        )
        written = self.records.put_if_unchanged(
            work_record(released, version=found.version + 1), found.version
        )
        if not written:
            raise WaitError(f"another writer changed {issue_key}. Reload and try again")
        LOGGER.info(
            "a person released a waiting issue for one run",
            extra={"project": self.project_id, "issue": issue_key, "by": by},
        )
        return released

    def request_ticket(self, target_id: str, *, by: str = "web") -> FrameworkTicket:
        """Ask the worker to file the Jira issue one failing target deserves.

        **This write makes another process reach a real Jira board.** The web process holds
        no Jira credential, so it cannot file the issue itself. It records the request, and
        the worker files it on its next idle poll. That is the same route a human answer to
        a question already takes.

        A person is never blocked by the refile window. The page states how many days are
        left, and this records the request whatever the window says, because the choice is
        then informed. An already filed issue is the one refusal of that shape, because a
        second issue for one target is a duplicate rather than a decision.

        :param target_id: The target the issue advances.
        :param by: Who asked. It goes into the record and into the log line.
        :raises TicketError: No groom channel is wired, the target library holds no such
            target, the target passes, or an issue is already open for it.
        :returns: The requested ticket.
        """
        if self.groom is None:
            raise TicketError("this process cannot request a Jira issue")
        if self.groom.targets is None or target_id not in self.groom.targets:
            raise TicketError(f"no target {target_id!r} is loaded")
        if not any(verdict.target_id == target_id for verdict in self.groom.failing()):
            raise TicketError(
                f"{target_id} does not fail right now, so it needs no issue. A target with "
                "no recorded verdict counts as passing until a cycle scores it."
            )
        held = self.groom.get(target_id)
        if held is not None and held.state is TicketState.FILED:
            raise TicketError(f"{held.issue_key} is already open for {target_id}")
        ticket = self.groom.request(target_id, by=by)
        LOGGER.info(
            "a person requested a framework issue",
            extra={"project": self.project_id, "target": target_id, "by": by},
        )
        return ticket

    def request_score(self, target_id: str | None = None, *, by: str = "web") -> ScoreRequest:
        """Ask the worker to score one target, or every active one.

        A cycle scores on its own schedule. A person who changed something, or who just moved
        the maturity goal, wants the answer before the next cycle. This records the ask and
        the worker runs the councils on its next idle poll, for the same reason
        :meth:`request_ticket` records rather than acts.

        **This write spends money.** A council run calls a model once per member per round.
        One target is a few calls and a sweep is a few per active target. So the page says how
        many targets a sweep covers before a person presses it.

        One target holds one ask. A second press replaces the first rather than queueing a
        second run against the same tree. :func:`~sodbreak.storage.keys.score_request_key` is
        what enforces that, so no caller has to remember it.

        :param target_id: The target to score, or ``None`` for every active target.
        :param by: Who asked. It goes into the record and the log line.
        :raises ScoreError: The target library is loaded and holds no such target.
        :returns: The queued score.
        """
        wanted = EVERY_TARGET if target_id is None else target_id
        targets = None if self.groom is None else self.groom.targets
        if target_id is not None and targets is not None and target_id not in targets:
            raise ScoreError(f"no target {target_id!r} is loaded")
        ask = self.scores.ask(wanted, by=by)
        LOGGER.info(
            "a person requested a score",
            extra={"project": self.project_id, "target": wanted, "by": by},
        )
        return ask

    def set_maturity(self, level: int, *, by: str = "web") -> ProjectState:
        """Set the maturity the project aims at.

        Maturity decides which targets are active. So this one number sets what the councils
        score, what the quorum counts, and which failures the groom files an issue for.
        Raising it widens all three at once.

        The number a person sets here is a starting point, not a ceiling. The promotion rule
        in :mod:`sodbreak.loop.engine` still proposes a move each cycle, and a confirmed
        proposal overwrites this. The flash on the page says so, because somebody who sets a
        goal and watches it move needs to know what moved it.

        Expect the dashboard to drop right after a rise. A newly activated target starts at
        level 1 until a council scores it, and nothing has scored it yet. That is the reason
        this write pairs with :meth:`request_score` on the same page.

        The write is conditional, which :meth:`confirm_proposal` is not. A confirmation is
        idempotent, so a lost race there costs nothing. This read-modify-write carries the
        streaks and any open proposal along with it, so a cycle that finishes in the same
        moment would lose them.

        :param level: The maturity to aim at, from :data:`~sodbreak.models.score.MIN_MATURITY`
            to :data:`~sodbreak.models.score.MAX_MATURITY`.
        :param by: Who set it. It goes into the log line.
        :raises MaturityError: The level sits outside the range, or another writer changed the
            project record first.
        :returns: The new project state.
        """
        if not MIN_MATURITY <= level <= MAX_MATURITY:
            raise MaturityError(f"maturity must be {MIN_MATURITY} to {MAX_MATURITY}, got {level}")
        pk, sk = project_key(self.project_id)
        found = self.records.get(pk, sk)
        held = (
            ProjectState(project_id=self.project_id)
            if found is None
            else ProjectState.model_validate(found.data)
        )
        was = held.maturity
        moved = held.model_copy(
            update={"maturity": level, "updated_at": dt.datetime.now(tz=dt.UTC)}
        )
        record = project_record(moved)
        expected = None if found is None else found.version
        if found is not None:
            record = record.model_copy(update={"version": found.version + 1})
        if not self.records.put_if_unchanged(record, expected):
            raise MaturityError("another writer changed the project. Reload and try again")
        LOGGER.info(
            "a person set the maturity goal",
            extra={"project": self.project_id, "from": was, "to": level, "by": by},
        )
        return moved

    def pause_queue(self, paused: bool, *, by: str = "web") -> ProjectState:
        """Hold every new pickup, or let them resume.

        A paused worker finishes the cycle it is running and then claims nothing. It keeps
        polling and it keeps writing its heartbeat, so the page shows a live worker that is
        holding rather than a worker that died. The switch stops work items, requested Act
        turns, requested scores, and the framework groom, because all four start new work
        and new spend.

        Nothing here reaches a worker. The flag goes onto the project record, and
        :meth:`~sodbreak.worker.runner.WorkerRunner._queue_is_paused` reads it on the next
        poll. So the delay between the press and the hold is at most one poll interval, and
        a worker mid cycle takes however long that cycle has left.

        The write is conditional for the same reason :meth:`set_maturity` is. This is a
        read-modify-write that carries the maturity, the streaks, and any open proposal
        along with it, so a cycle settling in the same moment would lose them.

        Setting the state it already holds still writes, and that is deliberate. It
        refreshes :attr:`~sodbreak.models.score.ProjectState.paused_by`, so two people
        pressing the same button leaves the second name rather than the first.

        :param paused: True holds the queue. False lets it run.
        :param by: Who pressed it. It goes into the record and the log line.
        :raises PauseError: Another writer changed the project record first.
        :returns: The new project state.
        """
        pk, sk = project_key(self.project_id)
        found = self.records.get(pk, sk)
        held = (
            ProjectState(project_id=self.project_id)
            if found is None
            else ProjectState.model_validate(found.data)
        )
        now = dt.datetime.now(tz=dt.UTC)
        moved = held.model_copy(
            update={
                "queue_paused": paused,
                "paused_at": now,
                "paused_by": by,
                "updated_at": now,
            }
        )
        record = project_record(moved)
        expected = None if found is None else found.version
        if found is not None:
            record = record.model_copy(update={"version": found.version + 1})
        if not self.records.put_if_unchanged(record, expected):
            raise PauseError("another writer changed the project. Reload and try again")
        LOGGER.info(
            "a person set the queue switch",
            extra={"project": self.project_id, "paused": paused, "by": by},
        )
        return moved

    def say(
        self,
        cycle_id: str,
        message: str,
        *,
        by: str = "web",
        kind: AskKind = AskKind.TURN,
    ) -> Continuation:
        """Ask one cycle for something, from another Act turn to a rebase.

        A turn re-opens the saved Act conversation, so the agent keeps what it already
        knows and the message tells it what to do next. ``sodbreak cycle say`` runs the same
        turn in process. This path queues it, because a web request cannot wait minutes.
        Every other kind queues the same way, and the worker dispatches on the kind. See
        :class:`~sodbreak.models.cycle.AskKind`.

        :param cycle_id: The cycle to continue.
        :param message: What to tell the run.
        :param by: Who asked. It goes into the record and the log line.
        :param kind: What the person asked for.
        :raises ContinuationError: The message is blank or too long, the store holds no such
            cycle, or an ask already waits on it.
        :returns: The queued ask.
        """
        return self.turns.ask(cycle_id, message, by=by, kind=kind)

    def reject(self, issue_key: str, cycle_id: str, note: str, *, by: str = "web") -> Rejection:
        """Reject what one finished cycle delivered, and send the issue back to the queue.

        Three writes, in an order a crash leaves sensible. The rejection record lands first,
        because it is the note the next cycle reads and losing it loses the reason. The cycle
        is marked second, so the page says who rejected it. The item moves last, because the
        move is what makes a worker claim it, and a worker must not claim an issue whose note
        is not yet written.

        The item returns to the queue with ``discard_commits`` set, so the next cycle starts
        from the default branch and its push forces with a lease. That is the same move a
        requeue with the discard box offers. sodbreak still closes no pull request. The
        forced push replaces its content, and a person who wants no rerun at all labels the
        issue ``sb:wait`` or pauses the queue instead.

        Only the item's latest cycle can be rejected, and only when both the item and the
        cycle read ``done``. A rejection of an older cycle would describe a branch that no
        longer exists, and a rejection of a running one would race the worker.

        :param issue_key: The Jira issue key.
        :param cycle_id: The cycle to reject. It has to be the item's latest.
        :param note: What went wrong, and what to do instead.
        :param by: Who rejected it.
        :raises RejectError: The store holds no such item or cycle, either is not done, the
            cycle is not the item's latest, the cycle is already rejected, the note is too
            long, or another writer changed a record first.
        :returns: The recorded rejection.
        """
        text = note.strip()
        if len(text) > MAX_MESSAGE:
            raise RejectError(f"a note over {MAX_MESSAGE} characters is refused")
        pk, sk = work_key(issue_key)
        found = self.records.get(pk, sk)
        if found is None:
            raise RejectError(f"no work item exists for {issue_key}")
        item = WorkItem.model_validate(found.data)
        if item.status is not WorkItemStatus.DONE:
            raise RejectError(f"{issue_key} reads {item.status.value}. A rejection needs done")
        if not item.cycle_ids or item.cycle_ids[-1] != cycle_id:
            raise RejectError(
                f"{cycle_id} is not the latest cycle of {issue_key}, so rejecting it would "
                "describe a branch that no longer exists"
            )
        cpk, csk = cycle_key(cycle_id)
        held = self.records.get(cpk, csk)
        if held is None:
            raise RejectError(f"no cycle exists for {cycle_id}")
        cycle = Cycle.model_validate(held.data)
        if cycle.status is not CycleStatus.DONE:
            raise RejectError(
                f"cycle {cycle_id} reads {cycle.status.value}. A rejection needs done"
            )
        if cycle.rejected_at is not None:
            raise RejectError(f"cycle {cycle_id} is already rejected")

        now = dt.datetime.now(tz=dt.UTC)
        rejection = Rejection(issue_key=issue_key, cycle_id=cycle_id, note=text, by=by, at=now)
        self.records.put(rejection_record(rejection))
        marked = cycle.model_copy(update={"rejected_at": now, "rejected_by": by})
        if not self.records.put_if_unchanged(
            held.bumped(data=marked.model_dump(mode="json", exclude={"stages"})), held.version
        ):
            raise RejectError(f"another writer changed cycle {cycle_id}. Reload and try again")
        queued = item.model_copy(
            update={
                "status": WorkItemStatus.QUEUED,
                "lease": None,
                "token_multiplier": None,
                "refresh_from_origin": False,
                "discard_commits": True,
                "requeued_by": by,
                "updated_at": now,
            }
        )
        if not self.records.put_if_unchanged(
            work_record(queued, version=found.version + 1), found.version
        ):
            raise RejectError(f"another writer changed {issue_key}. Reload and try again")
        LOGGER.info(
            "a person rejected a delivered cycle",
            extra={"project": self.project_id, "issue": issue_key, "cycle": cycle_id, "by": by},
        )
        return rejection

    def said(self, cycle_id: str, *, limit: int | None = None) -> list[Continuation]:
        """Return every turn asked of one cycle, newest first.

        The cycle page reads this beside the stages, so a person sees what they asked for
        and what came of it.

        :param cycle_id: The cycle id.
        :param limit: Stop after this many turns.
        :returns: The turns, newest first.
        """
        return self.turns.for_cycle(cycle_id, limit=limit)

    @property
    def turns(self) -> ContinuationQueue:
        """Return the queue of requested Act turns.

        :returns: One queue over the same record store, for this project.
        """
        return ContinuationQueue(records=self.records, project_id=self.project_id)

    @property
    def scores(self) -> ScoreRequestQueue:
        """Return the queue of requested scores.

        :returns: One queue over the same record store, for this project.
        """
        return ScoreRequestQueue(records=self.records, project_id=self.project_id)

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
