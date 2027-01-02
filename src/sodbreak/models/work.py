"""A Jira issue, its lease, and a question for a human.

Jira supplies the work. One epic selects it, because a project owns one Jira project and one
epic. Every unfinished issue under that epic is work for sodbreak, and
:func:`~sodbreak.jira.queries.epic_queue` composes the query.

A lease stops two workers from claiming one issue. The lease carries a timeout, so a
crashed worker releases its issue rather than holding it forever.

A start delay holds a new issue back. :meth:`WorkItem.is_held` runs the clock from the time
Jira created the issue, which Jira never moves, so an edit does not extend the wait. It is a
separate question from :meth:`WorkItem.is_claimable`, which answers about the lease alone.

The ``sb:wait`` label holds an issue back with no clock at all, and that is a third separate
question. :meth:`WorkItem.is_waiting` answers it. A person releases one run from the work
page, which sets :attr:`WorkItem.skip_wait_label`, and the run consumes the flag. The label
stays on the issue, so the next cycle waits again. That is the point of it: a ticket under
``sb:wait`` moves when somebody says so and never on its own.

**A label also says what kind of work the issue is.** :class:`WorkKind` is the answer, and
:meth:`WorkItem.kind` reads it off the labels. An unlabelled issue is a
:attr:`WorkKind.CYCLE`, which is the four stage loop that ends in a pull request. The other
three kinds run a smaller shape, see :mod:`sodbreak.loop.errands`. The labels sit here rather
than in :mod:`sodbreak.jira.queries` because that package imports this module.

A question is how the loop reaches a person. Two things raise one. The loop may need an
answer it cannot derive, and the Act stage may hit an approval gate. Both land in one queue,
so a human reads one list rather than two.

A summary is how the loop reports back. One :class:`IssueSummary` covers one ISO week of
delivered work on one issue, and it holds one :class:`CycleNote` per successful cycle. The
record is the whole input to the Jira comment, so the comment never reads a cycle again.

A :class:`FrameworkTicket` runs the other direction. The maturity framework cannot ask for
work, because a cycle starts only when the queue hands the worker an issue. So sodbreak
drafts an issue for a failing target, and the ticket record tracks that draft from
:attr:`TicketState.DRAFT` to a filed Jira key. The issue then enters the same queue as any
other issue, and one planner path serves both sources.

:var SECONDS_PER_DAY: How many seconds one day holds. The refile window counts in days.
:var WAIT_LABEL: Hold this issue out of the queue until a person asks for it.
:var OPS_LABEL: Run this issue as an operations errand.
:var TICKET_LABEL: Run this issue as a planning errand that files Jira issues.
:var REPORT_LABEL: Run this issue as a planning errand that writes a markdown report.
"""

from __future__ import annotations

import enum
import hashlib
import re
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, field_validator

__all__ = [
    "DEFAULT_BRANCH_LEAF",
    "DONE_CATEGORY",
    "OPS_LABEL",
    "REPORT_LABEL",
    "SECONDS_PER_DAY",
    "TICKET_LABEL",
    "WAIT_LABEL",
    "BranchBrief",
    "BranchLine",
    "CycleNote",
    "DayParagraph",
    "EarlierRun",
    "FrameworkTicket",
    "IssueSummary",
    "Lease",
    "NoteKind",
    "Question",
    "QuestionKind",
    "QuestionStatus",
    "StageBar",
    "TicketState",
    "WorkItem",
    "WorkItemStatus",
    "WorkKind",
    "is_issue_branch",
    "issue_key_of_branch",
]

#: How many seconds one day holds. The refile window counts whole days.
SECONDS_PER_DAY = 86_400

#: The last path segment of the branch sodbreak itself works on. A work branch is
#: ``{prefix}{key}/default``, so a person can push ``{prefix}{key}/anything`` beside it and
#: the weekly summary reads both as work on the issue. See :func:`issue_key_of_branch`.
DEFAULT_BRANCH_LEAF = "default"

#: An issue key at the front of a branch name with the prefix removed. The key ends at the
#: end of the name, at a slash, or at a hyphen, so ``is-5316/default``, ``is-5316/jane``,
#: ``is-5316-jane``, and the bare legacy ``is-5316`` all name ``IS-5316``. ``\d+`` is greedy,
#: so ``is-5316/x`` never reads as ``IS-53``.
_ISSUE_IN_BRANCH = re.compile(r"^(?P<key>[a-z][a-z0-9_]*-\d+)(?:$|/|-)", re.IGNORECASE)


def issue_key_of_branch(branch: str, prefix: str = "sodbreak/") -> str | None:
    """Read the Jira issue key a branch name carries.

    Four shapes count as work on one issue. The branch sodbreak works on,
    ``{prefix}{key}/default``; a branch a person pushed beside it, ``{prefix}{key}/anything``
    or ``{prefix}{key}-anything``; and the bare ``{prefix}{key}`` an older build used. A
    branch outside the prefix, or one whose stem is not an issue key, names no issue.

    :param branch: The branch name, as origin spells it.
    :param prefix: The configured branch prefix.
    :returns: The issue key, upper cased, or ``None``.
    """
    if not branch.startswith(prefix):
        return None
    match = _ISSUE_IN_BRANCH.match(branch[len(prefix) :])
    return match.group("key").upper() if match else None


def is_issue_branch(branch: str, key: str, prefix: str = "sodbreak/") -> bool:
    """Report whether a branch carries work on one issue.

    :param branch: The branch name.
    :param key: The Jira issue key.
    :param prefix: The configured branch prefix.
    :returns: True when :func:`issue_key_of_branch` names this key.
    """
    return issue_key_of_branch(branch, prefix) == key.upper()


#: The status category key Jira gives every status that means the work is over. A board
#: owner renames a status freely and cannot rename a category, so this value is stable.
DONE_CATEGORY = "done"

#: Hold this issue out of the queue. A person releases one run from the work page, and the
#: label keeps holding afterwards.
WAIT_LABEL = "sb:wait"

#: Run this issue as an operations errand. The repository mounts read only, and the run ends
#: in a comment rather than a pull request.
OPS_LABEL = "sb:ops"

#: Run this issue as a planning errand that files Jira issues, each linked back to it.
TICKET_LABEL = "sb:ticket"

#: Run this issue as a planning errand that writes a markdown report.
REPORT_LABEL = "sb:report"


class WorkKind(enum.StrEnum):
    """What shape of run one issue asks for.

    A label decides this, so the Jira board stays the control surface. An issue carrying none
    of the labels is a :attr:`CYCLE`, which is what every issue was before these existed.

    The three errand kinds share two properties. The repository mounts read only, and the run
    produces no pull request. They differ in what they deliver.
    """

    #: Improve, Plan, Act, Observe. Ends in a pull request.
    CYCLE = "cycle"
    #: Use the application rather than change it. Ends in a comment on the issue.
    OPS = "ops"
    #: Decide or research a topic, then file Jira issues that link back to this one.
    TICKET = "ticket"
    #: Decide or research a topic, then write a markdown report.
    REPORT = "report"


#: Which label names which kind, in the order a conflict resolves. An issue carrying two kind
#: labels takes the first match here rather than failing, because a frozen issue reports
#: nothing to the person who mislabelled it. ``sb:ops`` wins, because it is the one kind that
#: may reach something outside the repository, and the narrower reading is the safer one.
KIND_LABELS: tuple[tuple[str, WorkKind], ...] = (
    (OPS_LABEL, WorkKind.OPS),
    (TICKET_LABEL, WorkKind.TICKET),
    (REPORT_LABEL, WorkKind.REPORT),
)


class WorkItemStatus(enum.StrEnum):
    """How one work item stands inside sodbreak.

    This is sodbreak's own view. The Jira status stays in :attr:`WorkItem.jira_status`,
    because a board owner may rename a Jira status at any time and the engine must not
    depend on the name.
    """

    QUEUED = "queued"
    LEASED = "leased"
    RUNNING = "running"
    BLOCKED = "blocked"
    DONE = "done"
    FAILED = "failed"


class QuestionKind(enum.StrEnum):
    """Why the loop needs a person.

    ``APPROVAL`` comes from the Act stage. The harness raises ``ApprovalRequired`` for a
    command that matches its ask list, and the platform turns that into a question.
    ``CLARIFICATION`` comes from a stage that cannot derive an answer from the issue text.
    """

    APPROVAL = "approval"
    CLARIFICATION = "clarification"
    PROMOTION = "promotion"
    DEMOTION = "demotion"


class QuestionStatus(enum.StrEnum):
    """How one question stands."""

    OPEN = "open"
    ANSWERED = "answered"
    EXPIRED = "expired"
    WITHDRAWN = "withdrawn"


class Lease(BaseModel):
    """A time limited claim on one work item.

    :attr:`owner` names the worker. :attr:`expires_at` is what makes a crash recoverable.
    A worker that dies holds the lease only until it lapses.
    """

    owner: str = Field(min_length=1, description="The worker id that holds the claim.")
    acquired_at: datetime
    expires_at: datetime

    def is_expired(self, now: datetime) -> bool:
        """Report whether the lease has lapsed.

        :param now: The time to test against.
        :returns: True when another worker may claim the item.
        """
        return now >= self.expires_at

    def seconds_left(self, now: datetime) -> float:
        """Return how long the lease still holds.

        :param now: The time to measure from.
        :returns: The remaining seconds. A lapsed lease returns 0.0.
        """
        return max(0.0, (self.expires_at - now).total_seconds())

    def renewed(self, now: datetime, seconds: int) -> Lease:
        """Return the same lease with a later expiry.

        A long Act run outlives one lease period, so the worker renews rather than
        reacquires. Reacquiring would let a second worker slip in between.

        :param now: The current time.
        :param seconds: How long the renewed lease holds.
        :returns: A new lease.
        """
        return Lease(
            owner=self.owner,
            acquired_at=self.acquired_at,
            expires_at=now + timedelta(seconds=seconds),
        )


class WorkItem(BaseModel):
    """One Jira issue, mapped onto what the loop needs.

    The loop treats every text field here as untrusted input. Anyone who can comment on an
    issue can write into it, and that text reaches a model prompt. So the Act agent runs
    behind ``PromptInjectionDefender`` and inside a sandbox.
    """

    key: str = Field(min_length=1, description="The Jira issue key, such as SOD-412.")
    project_id: str = Field(
        default="",
        description=(
            "The project whose queue this issue came from. The work key carries no project, "
            "so this is what a page checks before it shows the item. Empty means a record an "
            "older build wrote, which `sodbreak storage migrate` stamps."
        ),
    )
    summary: str = Field(default="")
    description: str = Field(default="")
    issue_type: str = Field(default="")
    priority: str = Field(default="")
    labels: list[str] = Field(default_factory=list)
    url: str = Field(default="")
    jira_status: str = Field(default="", description="The status name Jira reported.")
    status_category: str = Field(
        default="",
        description="The built in status category key, which is new, indeterminate, or done.",
    )
    parent_key: str = Field(
        default="",
        description="The epic the issue hangs under. A reader confirms the queue from it.",
    )
    jira_created_at: datetime | None = Field(
        default=None,
        description="When Jira created the issue. The start delay runs from this.",
    )
    jira_updated_at: datetime | None = Field(
        default=None,
        description="When Jira last changed the issue.",
    )
    resolved_at: datetime | None = Field(
        default=None,
        description="When Jira resolved the issue. None means no resolution is recorded.",
    )
    status: WorkItemStatus = WorkItemStatus.QUEUED
    lease: Lease | None = None
    branch: str | None = None
    branch_tips: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "The commit each branch of this issue pointed at when the weekly summary last "
            "gathered. The sweep compares origin against this, so an issue nobody pushed to "
            "costs no log."
        ),
    )
    workspace: str | None = Field(
        default=None,
        description="The worktree path, while one exists.",
    )
    cycle_ids: list[str] = Field(default_factory=list)
    token_multiplier: float | None = Field(
        default=None,
        gt=0.0,
        description="Scale the cycle token ceiling for the next cycle alone, then clear.",
    )
    in_active_sprint: bool = Field(
        default=False,
        description="Jira reports the issue in an open sprint. The Work Queue page filters on it.",
    )
    skip_start_delay: bool = Field(
        default=False,
        description="A person asked to start this issue before the delay elapsed.",
    )
    skip_wait_label: bool = Field(
        default=False,
        description="A person released this issue for one run, despite its sb:wait label.",
    )
    refresh_from_origin: bool = Field(
        default=False,
        description="Pull the work branch forward from origin before the next cycle starts.",
    )
    discard_commits: bool = Field(
        default=False,
        description="Throw the work branch away and start the next cycle from the default branch.",
    )
    requeued_by: str = Field(
        default="", description="Who last returned this item to the queue, or rejected a cycle."
    )
    started_by: str = Field(default="", description="Who waived the start delay, when someone did.")
    released_by: str = Field(
        default="", description="Who last released the sb:wait hold, when someone did."
    )
    report_key: str = Field(
        default="",
        description="The blob key of the markdown an sb:report run wrote. Empty means none.",
    )
    filed_keys: list[str] = Field(
        default_factory=list,
        description="The Jira issues an sb:ticket run filed, in file order.",
    )
    updated_at: datetime | None = None

    @property
    def kind(self) -> WorkKind:
        """Report what shape of run this issue asks for.

        The labels decide. :data:`KIND_LABELS` holds the order a conflict resolves in, and
        the reason for that order.

        A label comparison is case folded, because Jira accepts ``SB:Ops`` as readily as
        ``sb:ops`` and a person typing a label by hand gets to be inconsistent.

        :returns: The kind. An issue carrying no kind label is a :attr:`WorkKind.CYCLE`.
        """
        carried = {label.casefold() for label in self.labels}
        for label, kind in KIND_LABELS:
            if label in carried:
                return kind
        return WorkKind.CYCLE

    def is_claimable(self, now: datetime) -> bool:
        """Report whether a worker may claim this item.

        :param now: The current time.
        :returns: True when no live lease holds the item.
        """
        if self.status in (WorkItemStatus.DONE, WorkItemStatus.FAILED):
            return False
        return self.lease is None or self.lease.is_expired(now)

    def is_waiting(self) -> bool:
        """Report whether the ``sb:wait`` label holds this item out of the queue.

        This is a third question beside :meth:`is_claimable` and :meth:`is_held`, and it is
        kept apart for the same reason those two are. Each one has a different cause and a
        different cure, and a page that printed one answer for all three could not say what
        a person has to do about it.

        The wait has no clock. A ``sb:wait`` ticket moves when a person releases it on the
        work page and never on its own. The release covers one run, so this reads
        :attr:`skip_wait_label` rather than removing the label from Jira. sodbreak writes no
        Jira field, and a person who labelled an issue keeps the right to decide when it
        stops being labelled.

        :returns: True when a worker must leave the item alone.
        """
        if self.skip_wait_label:
            return False
        return WAIT_LABEL in {label.casefold() for label in self.labels}

    def is_finished(self) -> bool:
        """Report whether anybody still expects work on this issue in Jira.

        This reads the status category rather than the status name or the resolution. A
        board owner renames a status freely and cannot rename a category, and a workflow
        can close an issue without setting a resolution. So the category is the only field
        that answers the question on every board.

        An empty category reads as unfinished. The field arrives from Jira, so an empty one
        means sodbreak built the item by hand, and a hand built item is not a closed issue.

        :returns: True when Jira puts the issue in the ``Done`` category.
        """
        return self.status_category.casefold() == DONE_CATEGORY

    def closed_at(self) -> datetime | None:
        """Return when this issue closed, as well as Jira records it.

        The resolution date is the exact answer and it is not always there. A workflow can
        move an issue into the ``Done`` category without setting a resolution, and that
        issue carries no resolution date forever. The last update is then the closest
        reading, because the move itself was an update.

        :returns: The time, or ``None`` when the issue is open or carries neither time.
        """
        if not self.is_finished():
            return None
        return self.resolved_at or self.jira_updated_at

    def held_until(self, delay_seconds: int) -> datetime | None:
        """Return when the start delay ends, or None when no delay applies.

        Three cases return ``None``. A delay of zero turns the feature off. A waived delay
        means a person already asked for the work. And an absent create time fails open,
        because Jira always sets ``created``, so a missing value means a client problem
        rather than a new issue. A frozen queue is the worse failure.

        This answers the clock alone. It still returns a time after the wait ends, so a
        page can print when the issue became claimable. Ask :meth:`is_held` whether the
        wait still holds.

        :param delay_seconds: The configured wait, from ``jira.start_delay_seconds``.
        :returns: The time the wait ends, or ``None``.
        """
        if delay_seconds <= 0 or self.skip_start_delay or self.jira_created_at is None:
            return None
        created = self.jira_created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        return created + timedelta(seconds=delay_seconds)

    def is_held(self, now: datetime, delay_seconds: int) -> bool:
        """Report whether the start delay has yet to elapse.

        A person writes an issue and then keeps editing it. A cycle that starts at once
        plans against half an issue. So a new issue waits.

        This is a second question beside :meth:`is_claimable`, not part of it. That method
        answers whether a lease holds the item, and the work detail page prints its answer.

        :param now: The current time.
        :param delay_seconds: The configured wait, from ``jira.start_delay_seconds``.
        :returns: True when a worker must leave the item alone for now.
        """
        ends = self.held_until(delay_seconds)
        return ends is not None and now < ends

    def branch_name(self, prefix: str = "sodbreak/") -> str:
        """Return the work branch name for this item.

        The branch carries the issue key, so a reviewer can find the issue from the branch
        and the forge layer can refuse anything that is not a work branch. It ends in
        :data:`DEFAULT_BRANCH_LEAF`, so a person can push a sibling under the same stem and
        the weekly summary reads both as work on the issue. An item that already holds an
        older bare branch keeps it, because git cannot hold ``x`` and ``x/default`` at once.

        :param prefix: The configured branch prefix.
        :returns: The branch name.
        """
        return f"{prefix}{self.key.lower()}/{DEFAULT_BRANCH_LEAF}"

    def prompt_text(self) -> str:
        """Render the issue as the text a planning stage reads.

        :returns: The summary and the description, joined.
        """
        if not self.description:
            return self.summary
        return f"{self.summary}\n\n{self.description}"

    def recent_cycle_ids(self) -> list[str]:
        """Return the cycle ids with the newest first.

        ``cycle_ids`` grows by append, so it reads oldest first. A person who opens a work
        item wants the last run, and an item that failed several times buries that run at
        the bottom. So the page reads this instead.

        This reverses rather than sorts. A cycle id starts with its timestamp, so a sort
        would usually agree, but the append order is the real sequence and a sort would
        quietly reorder two cycles that started in the same second.

        :returns: A new list, newest first.
        """
        return list(reversed(self.cycle_ids))


class EarlierRun(BaseModel):
    """What one earlier Act run on the issue reported, as the next planner reads it.

    The stage record supplies the status, the one line summary, and the error. The Act
    transcript supplies the rest: the agent's own account of what it left undone, and the
    outcome it reported for each plan step. That account is the most useful line in the
    whole brief, because the agent wrote it for whoever runs next.

    :ivar cycle_id: The cycle the run belonged to.
    :ivar status: The stage status word, such as ``done`` or ``failed``.
    :ivar summary: The one line the stage recorded.
    :ivar error: Why the stage failed, when it did.
    :ivar account: What the agent said it did, in its own words.
    :ivar unfinished: What the agent said it left undone, in its own words.
    :ivar steps: Each plan step and the outcome the agent reported for it.
    """

    cycle_id: str = Field(min_length=1)
    status: str = ""
    summary: str = ""
    error: str = ""
    account: str = ""
    unfinished: str = ""
    steps: dict[str, str] = Field(default_factory=dict)

    def lines(self) -> list[str]:
        """Render the run as markdown lines for a prompt.

        :returns: The lines, with the cycle id and status first.
        """
        head = f"- cycle `{self.cycle_id}` {self.status}".rstrip()
        if self.summary:
            head += f": {self.summary}"
        lines = [head]
        if self.error:
            lines.append(f"  - error: {self.error}")
        if self.steps:
            outcomes = ", ".join(f"{step} {state}" for step, state in self.steps.items())
            lines.append(f"  - steps: {outcomes}")
        if self.account:
            lines.append(f"  - the agent said: {self.account}")
        if self.unfinished:
            lines.append(f"  - left undone: {self.unfinished}")
        return lines


class BranchBrief(BaseModel):
    """What the work branch already holds, as the planner reads it.

    A cycle that keeps its branch inherits every commit an earlier cycle made, and the Act
    agent reads them in the worktree. The planner never did. It read the issue, the
    scorecard, and the targets, so a rerun on an unreset branch planned the whole feature
    again and the agent then found a plan that did not match the code. This record is the
    planner's view of the branch, built when a person asks for it on the retry form.

    :ivar branch: The work branch.
    :ivar commits: The subjects of the commits the branch holds beyond the default branch,
        oldest first.
    :ivar files: The paths the branch changes against the default branch.
    :ivar diff: The unified diff against the default branch, cut when it is long.
    :ivar diff_truncated: Whether the diff was cut.
    :ivar runs: What each earlier Act run on the issue reported, oldest first.
    """

    branch: str = ""
    commits: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)
    diff: str = ""
    diff_truncated: bool = False
    runs: list[EarlierRun] = Field(default_factory=list)

    def is_empty(self) -> bool:
        """Say whether there is nothing to tell.

        :returns: True when the branch holds no commits and no earlier run was found.
        """
        return not self.commits and not self.files and not self.runs

    def sections(self) -> dict[str, str]:
        """Render the four prompt sections.

        Each one has an empty case that says so in a sentence, so the prompt never shows
        an empty heading and the council never guesses what an absence means.

        :returns: The ``commits``, ``files``, ``runs``, and ``diff`` texts, plus ``branch``.
        """
        commits = (
            "\n".join(f"- {subject}" for subject in self.commits)
            or "The branch holds no commit beyond the default branch."
        )
        files = (
            "\n".join(f"- `{path}`" for path in self.files)
            or "The branch changes no file against the default branch."
        )
        runs = (
            "\n".join(line for run in self.runs for line in run.lines())
            or "No earlier Act run on this issue left a report."
        )
        if self.diff:
            note = (
                "\n\nThe diff was cut here. The files list above is complete."
                if self.diff_truncated
                else ""
            )
            diff = f"```diff\n{self.diff.rstrip()}\n```{note}"
        else:
            diff = "There is no diff against the default branch."
        return {
            "branch": self.branch or "the work branch",
            "commits": commits,
            "files": files,
            "runs": runs,
            "diff": diff,
        }


class TicketState(enum.StrEnum):
    """How one framework ticket stands.

    The state reaches ``Record.status``, so the worker reads every requested ticket through
    the status index in one query rather than by scanning the table.
    """

    #: Nothing is requested. The targets page shows the draft and a button.
    DRAFT = "draft"

    #: A person pressed the button, or auto filing is on. The worker files it next poll.
    REQUESTED = "requested"

    #: An open issue exists. Nothing files a second one.
    FILED = "filed"

    #: The issue closed, and the refile window has not elapsed.
    CLOSED = "closed"

    #: The create call failed. :attr:`FrameworkTicket.error` says why.
    FAILED = "failed"


class FrameworkTicket(BaseModel):
    """One Jira issue sodbreak drafted for one failing target.

    The record exists because the web process holds no Jira credential. A person presses a
    button, the page writes this record as ``REQUESTED``, and the worker files the issue on
    its next poll. That is the same route a human answer to a question takes.

    The record is not the draft. :func:`~sodbreak.jira.groom.draft_for` builds the draft
    from the target and the verdict every time, so the preview on the page and the filed
    issue are the same bytes.
    """

    project_id: str = Field(min_length=1)
    target_id: str = Field(min_length=1)
    state: TicketState = TicketState.DRAFT
    issue_key: str = Field(default="", description="The Jira key, once an issue exists.")
    issue_url: str = Field(default="", description="The page a person opens to read it.")
    summary: str = Field(default="", description="The summary the issue carries.")
    requested_by: str = Field(default="", description="Who pressed the button.")
    closed_at: datetime | None = Field(
        default=None,
        description="When the issue resolved. The refile window measures from this.",
    )
    error: str = Field(
        default="",
        description="The Jira rejection body, whole. A project names every mandatory field.",
    )
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def refile_allowed(self, now: datetime, *, after_days: int) -> bool:
        """Report whether the groom may file a replacement for a closed issue.

        A person can close a framework issue without the target improving. A faulty
        council, a stale maturity record, or a target the project cannot meet all produce
        that. Without a window the groom would file a new issue on every poll, forever.

        A person is never blocked by the window. The button files whatever this returns,
        and the page states how long is left so the choice is informed.

        :param now: The current time.
        :param after_days: How long a closed issue blocks a replacement. ``0`` never
            refiles on the groom's own initiative.
        :returns: True when the window has elapsed.
        """
        if after_days <= 0:
            return False
        if self.closed_at is None:
            return True
        return now - self.closed_at >= timedelta(days=after_days)

    def days_left(self, now: datetime, *, after_days: int) -> int:
        """Return how many days of the refile window remain.

        :param now: The current time.
        :param after_days: The window length in days.
        :returns: The whole days left, rounded up. ``0`` once the window has elapsed.
        """
        if after_days <= 0 or self.closed_at is None:
            return 0
        left = (timedelta(days=after_days) - (now - self.closed_at)).total_seconds()
        if left <= 0:
            return 0
        whole, part = divmod(left, SECONDS_PER_DAY)
        return int(whole) + (1 if part else 0)


class Question(BaseModel):
    """One question waiting on a person.

    An answer arrives either through the web UI or through a Jira comment, and the poller
    reads both. ``DenyUnanswered`` covers the unattended path, so a worker never blocks
    forever on an unanswered approval.

    :attr:`tool_call_id` is what makes an approval applicable. The harness matches a
    deferred result to its request by that id, so an approval that loses it cannot resume
    the run it came from. See :meth:`~sodbreak.loop.stages.ActStage.approvals`.
    """

    id: str = Field(min_length=1)
    issue_key: str = Field(min_length=1)
    project_id: str = Field(
        default="",
        description="The project the issue belongs to. Empty means an older record.",
    )
    kind: QuestionKind = QuestionKind.CLARIFICATION
    text: str = Field(min_length=1)
    context: str = Field(default="", description="What the loop was doing when it asked.")
    options: list[str] = Field(
        default_factory=list,
        description="Allowed answers, when the question is a choice. Empty means free text.",
    )
    cycle_id: str | None = None
    step_id: str | None = None
    tool_call_id: str | None = Field(
        default=None,
        description="The harness tool call an approval answers. None for every other kind.",
    )
    status: QuestionStatus = QuestionStatus.OPEN
    answer: str | None = None
    answered_by: str | None = None
    answered_at: datetime | None = None
    created_at: datetime | None = None
    expires_at: datetime | None = Field(
        default=None,
        description="When an unanswered question becomes a denial. None means it waits.",
    )
    jira_comment_id: str | None = None

    def is_open(self, now: datetime) -> bool:
        """Report whether the question still waits on an answer.

        :param now: The current time.
        :returns: True while the question is open and unexpired.
        """
        if self.status is not QuestionStatus.OPEN:
            return False
        return self.expires_at is None or now < self.expires_at

    def answered(self, answer: str, by: str, at: datetime) -> Question:
        """Return the question with an answer recorded.

        :param answer: The answer text.
        :param by: Who answered.
        :param at: When they answered.
        :raises ValueError: The answer is not one of the offered options.
        :returns: A new instance.
        """
        if self.options and answer not in self.options:
            allowed = ", ".join(self.options)
            raise ValueError(f"answer {answer!r} is not an option. Allowed: {allowed}")
        return self.model_copy(
            update={
                "status": QuestionStatus.ANSWERED,
                "answer": answer,
                "answered_by": by,
                "answered_at": at,
            }
        )


class StageBar(BaseModel):
    """One bar on the Gantt chart, copied out of a stage record.

    The bar is a copy rather than a reference. A comment that reads a cycle again would
    need every cycle of the week in hand, and a pruned cycle would then drop a bar. The
    numbers here are small and they never change, so the summary keeps its own.

    :ivar minutes: How long the stage ran, rounded to a whole minute. A fast stage rounds
        to zero. The chart floors a zero, because Mermaid draws nothing from no duration.
    """

    stage: str = Field(min_length=1)
    started_at: datetime
    minutes: int = Field(ge=0)


class NoteKind(enum.StrEnum):
    """What one row of the weekly summary reports.

    A delivered cycle was the only row for a long time, and the chart drew one bar per
    stage. The other kinds exist so the week says what else happened to the issue: a cycle
    that failed, a cycle a person sent back, a thing a person asked for, every commit on
    every branch of the issue whoever made it, and a rebase. The chart draws a failed or
    rejected row as a critical bar and a commit or a rebase as a milestone, so the week
    reads at a glance.

    A record from before every commit was gathered spells the commit kind
    ``foreign_commit``. :meth:`CycleNote.kind` reads that spelling as :attr:`COMMIT`.
    """

    CYCLE = "cycle"
    FAILED = "failed"
    REJECTED = "rejected"
    ASK = "ask"
    COMMIT = "commit"
    REBASE = "rebase"

    @property
    def is_critical(self) -> bool:
        """Report whether the chart tags this row as critical.

        :returns: True for a failed and a rejected cycle.
        """
        return self in (NoteKind.FAILED, NoteKind.REJECTED)

    @property
    def is_milestone(self) -> bool:
        """Report whether the chart draws this row as a point rather than a bar.

        :returns: True for a commit and a rebase.
        """
        return self in (NoteKind.COMMIT, NoteKind.REBASE)


class CycleNote(BaseModel):
    """One row of a week's work on an issue, in prose a person can read.

    One note is written once and never rewritten. A cycle that runs on Friday must not pay
    a model to restate Monday's work, so the comment assembles the stored notes instead.

    :ivar kind: What the row reports. A record from before kinds existed is a cycle.
    :ivar finished_at: When the row's moment was, in UTC. :meth:`IssueSummary.days` converts
        it, and nothing else reads a zone.
    :ivar cycle_id: The cycle the row belongs to. A commit row has no cycle, so it carries
        the branch the commit sits on instead, which is what the chart prints beside it.
    :ivar headline: The commit subject the cycle already wrote, or the one line the row has.
    :ivar body: A paragraph an older build stored per cycle. New rows leave it empty; the
        day's paragraph on :class:`IssueSummary` carries the prose now.
    :ivar sha: The commit a commit row names.
    :ivar author: Who did the thing the row reports: the person who wrote the commit, the
        person who rejected the cycle, or the person who asked.
    :ivar email: The author email of a commit row. It is what :attr:`own` was decided on.
    :ivar own: Whether sodbreak itself wrote the commit, by its configured committer email.
    :ivar branch: The branch a commit row sits on, as origin spells it.
    :ivar ask_kind: What an ask row asked for.
    :ivar reason: Why a failed or a rejected row happened, in one line.
    """

    cycle_id: str = Field(min_length=1)
    kind: NoteKind = NoteKind.CYCLE
    finished_at: datetime
    headline: str = Field(default="")
    body: str = Field(default="")
    pull_request_url: str | None = None
    stage_bars: list[StageBar] = Field(default_factory=list)
    usd: float = Field(default=0.0, ge=0.0)
    tokens: int = Field(default=0, ge=0)
    sha: str = Field(default="")
    author: str = Field(default="")
    email: str = Field(default="")
    own: bool = Field(default=False)
    branch: str = Field(default="")
    ask_kind: str = Field(default="")
    reason: str = Field(default="")

    @field_validator("kind", mode="before")
    @classmethod
    def _read_the_old_spelling(cls, value: object) -> object:
        """Read ``foreign_commit``, which an older build stored, as a commit.

        :param value: The stored kind.
        :returns: The kind, with the old spelling mapped.
        """
        return NoteKind.COMMIT if value == "foreign_commit" else value

    def key(self) -> tuple[str, str, str]:
        """Return what makes this row the same row as another.

        A cycle and its rejection share a cycle id and differ in kind. A commit row has no
        cycle of its own, so its sha alone names it, whichever branch it was first seen on.

        :returns: The kind, the cycle id, and the sha.
        """
        if self.kind is NoteKind.COMMIT:
            return (str(self.kind), "", self.sha)
        return (str(self.kind), self.cycle_id, self.sha)

    def fingerprint(self) -> str:
        """Return what survives a rebase of a commit row.

        A rebase gives every commit a new sha and keeps the author, the author time, and the
        subject. So a row that matches on these three is the same commit moved, and the
        week replaces its sha rather than adding a second row.

        :returns: A short hex digest, or empty for a row that is not a commit.
        """
        if self.kind is not NoteKind.COMMIT:
            return ""
        moment = self.finished_at
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        text = "\n".join((moment.astimezone(UTC).isoformat(), self.email, self.headline))
        return hashlib.sha1(text.encode("utf-8"), usedforsecurity=False).hexdigest()[:16]

    def order(self) -> tuple[datetime, str, str, str]:
        """Return the sort key that makes a week render the same bytes every time.

        Two rows in one minute would otherwise take the order the store returned them in,
        and the chart and the comment would differ between two renders of one record.

        :returns: The moment, then the kind, the cycle id, and the sha.
        """
        moment = self.finished_at
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        return (moment, str(self.kind), self.cycle_id, self.sha)


class DayParagraph(BaseModel):
    """The prose one day of a week's comment carries.

    A model writes it from the day's rows. While the day runs it is rewritten whenever the
    rows change, so the comment keeps up with the afternoon. On the first publish after the
    day ends it is written once more and then it is final: nothing rewrites a closed day,
    and a republish keeps it, so the comment a person read on Tuesday still reads the same
    on Friday.

    :ivar text: The paragraph. Empty when no model ran.
    :ivar final: Whether the day has closed and the text is frozen.
    :ivar of: A digest of the row keys the text described, so a publish that changed no row
        of this day pays no model call.
    """

    text: str = Field(default="")
    final: bool = Field(default=False)
    of: str = Field(default="")


class BranchLine(BaseModel):
    """One branch of the issue, as the Branches block of the comment lists it.

    :ivar branch: The branch name, as origin spells it.
    :ivar commits: How many commits the branch holds beyond the default branch.
    :ivar pull_request_url: The pull request opened from it, when the week knows one.
    :ivar url: Where a person reads the branch on the forge. Empty when unknown.
    :ivar deleted: The forge removed the branch after its merge. Its commits were read
        through the merge commit, and no link is offered because the page is gone.
    """

    branch: str = Field(min_length=1)
    commits: int = Field(default=0, ge=0)
    pull_request_url: str | None = None
    url: str = Field(default="")
    deleted: bool = Field(default=False)


class IssueSummary(BaseModel):
    """One ISO week of delivered work on one issue, and the comment that carries it.

    One comment covers one week. A long lived issue runs many cycles, and one comment per
    cycle would bury the issue. So a cycle inside the week edits the existing comment, and
    a cycle in a new week starts a new one.

    :ivar week: The ISO week, such as ``2026-W52``. The sort key carries the same value.
    :ivar timezone: The IANA zone that named the week and that names each day. The record
        keeps it, so a later change to ``jira.summary_timezone`` cannot regroup a week that
        is already written.
    :ivar issue_cycles: How many cycles have run on the issue to date, across every week.
        The header states it, and storing it keeps the comment a pure function of this
        record.
    :ivar revision: How many times the comment has been written. The chart file name
        carries it, because Jira keeps two attachments of the same name.
    :ivar paragraphs: One :class:`DayParagraph` per day that has one, keyed by the ISO date
        in :attr:`timezone`.
    :ivar branches: Every branch of the issue the last gather saw, with its commit count.
    """

    issue_key: str = Field(min_length=1)
    week: str = Field(min_length=1)
    timezone: str = Field(
        default="UTC",
        description="The zone that grouped this week. The channel always sets it.",
    )
    comment_id: str = Field(default="")
    attachment_id: str = Field(default="")
    revision: int = Field(default=0, ge=0)
    issue_cycles: int = Field(default=0, ge=0)
    notes: list[CycleNote] = Field(default_factory=list)
    paragraphs: dict[str, DayParagraph] = Field(default_factory=dict)
    branches: list[BranchLine] = Field(default_factory=list)
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def zone(self) -> ZoneInfo:
        """Return the zone that names the day.

        :raises ZoneInfoNotFoundError: The stored name is not an IANA zone.
        :returns: The zone.
        """
        return ZoneInfo(self.timezone)

    def holds(self, cycle_id: str, *, kind: NoteKind = NoteKind.CYCLE, sha: str = "") -> bool:
        """Report whether this week already covers one row.

        A report may replay, and a second note for one row would double the day entry. A
        cycle and its rejection are two rows on one cycle, so the kind takes part, and two
        foreign commits on one cycle differ in sha.

        :param cycle_id: The cycle to look for.
        :param kind: The kind of row.
        :param sha: The commit, for a foreign commit row.
        :returns: True when that row exists.
        """
        if kind is NoteKind.COMMIT:
            return any(note.kind is NoteKind.COMMIT and note.sha == sha for note in self.notes)
        wanted = (str(kind), cycle_id, sha)
        return any(note.key() == wanted for note in self.notes)

    def holds_commit(self, note: CycleNote) -> CycleNote | None:
        """Find the stored commit row that is this commit, by sha or by fingerprint.

        :param note: A commit row.
        :returns: The stored row, or ``None`` when the week has never seen the commit.
        """
        if note.kind is not NoteKind.COMMIT:
            return None
        print_ = note.fingerprint()
        for stored in self.notes:
            if stored.kind is not NoteKind.COMMIT:
                continue
            if stored.sha == note.sha or stored.fingerprint() == print_:
                return stored
        return None

    def paragraph_for(self, day: date) -> DayParagraph:
        """Read the paragraph one day carries, or an empty one.

        :param day: The local date.
        :returns: The paragraph.
        """
        return self.paragraphs.get(day.isoformat(), DayParagraph())

    def sorted_branches(self) -> list[BranchLine]:
        """Return the branches in name order, so the comment renders the same bytes twice.

        :returns: The branches, sorted.
        """
        return sorted(self.branches, key=lambda line: line.branch)

    def cycle_notes(self) -> list[CycleNote]:
        """Return the rows that report a delivered cycle.

        The header counts cycles, and a failed cycle or an ask is not one.

        :returns: The cycle rows, in stored order.
        """
        return [note for note in self.notes if note.kind is NoteKind.CYCLE]

    def days(self) -> list[tuple[date, list[CycleNote]]]:
        """Group the notes by calendar day, oldest first.

        The comment body and the chart both read this one method, so the two cannot
        disagree about which day a cycle belongs to. The order inside a day is
        :meth:`CycleNote.order`, so two renders of one record produce one byte sequence.

        :returns: One pair per day. Each pair holds the date and its notes, oldest first.
        """
        zone = self.zone()
        grouped: dict[date, list[CycleNote]] = defaultdict(list)
        for note in sorted(self.notes, key=CycleNote.order):
            moment = note.finished_at
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=UTC)
            grouped[moment.astimezone(zone).date()].append(note)
        return [(day, grouped[day]) for day in sorted(grouped)]
