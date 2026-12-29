"""The Jira issue sodbreak files for a failing maturity target.

A cycle starts only when the queue hands the worker an issue. So the maturity framework has
no way to ask for work of its own, and framework work used to reach a cycle by riding
inside a ticket cycle. That is what buried the ticket. The repair is this module.
**Framework work becomes Jira work.** sodbreak drafts an issue for a failing target, a
person files it, and the issue then enters the same queue as any other issue. Two sources,
one queue, and each cycle serves exactly one of them.

**sodbreak composes the draft, and no model does.** The description is a bundle of facts the
verdict already holds: the reason, the recommendations, the citations, and the rubric anchor
at the current level and at the pass level. A model call would make the preview slow, make
it cost money, and make the preview differ from the filed issue. :func:`draft_for` is pure,
so the bytes on the page and the bytes in Jira are the same bytes.

**The web process files nothing.** It holds no Jira credential, by design and by test. So
the targets page writes a :class:`~sodbreak.models.work.FrameworkTicket` record in the
``REQUESTED`` state, and the worker files the issue on its next idle poll. That is the same
route a human answer to a question already takes. A :class:`GroomChannel` built with no
queue is exactly the web safe half of this module.

**A closed issue blocks a replacement for a while.** A person can close a framework issue
without the target improving, and the groom would otherwise file a new one on the next poll,
forever. So ``jira.refile_after_days`` holds the slot. A person is never blocked by the
window. The button files whatever the window says, and the page states how long is left.

This module is not exported from :mod:`sodbreak.jira`. It reaches the target registry and
the record store, and the package init serves processes that need neither.

:var MAX_SUMMARY: How long a Jira summary may be.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field

from sodbreak.jira.client import JiraError
from sodbreak.jira.queries import framework_label, label_query
from sodbreak.models.council import Verdict
from sodbreak.models.score import ProjectState
from sodbreak.models.work import FrameworkTicket, TicketState
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import project_key, target_state_key, ticket_key, ticket_prefix

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.config import Settings
    from sodbreak.jira.client import JiraClient
    from sodbreak.jira.queue import WorkQueue
    from sodbreak.models.target import Target
    from sodbreak.models.work import WorkItem
    from sodbreak.storage.base import RecordStore
    from sodbreak.targets.registry import TargetRegistry

__all__ = [
    "MAX_SUMMARY",
    "GroomChannel",
    "GroomReport",
    "TicketDraft",
    "draft_for",
]

LOGGER = logging.getLogger(__name__)

#: How long a Jira summary may be. Jira refuses a longer one, so :func:`draft_for` cuts it.
MAX_SUMMARY = 255

#: Who a record names as the requester when ``jira.auto_file_framework`` filed it.
_AUTO = "auto"

#: The time a closed issue sorts under when Jira recorded none. Nothing sorts below it.
_FLOOR = dt.datetime.min.replace(tzinfo=dt.UTC)


def _now() -> dt.datetime:
    """Return the current time, with a zone attached.

    :returns: The time in UTC.
    """
    return dt.datetime.now(tz=dt.UTC)


class TicketDraft(BaseModel):
    """One Jira issue, composed and not yet filed.

    The model is frozen. The draft is read twice, once by the preview on the targets page
    and once by the create call, and those two readings have to agree. Freezing it says so.
    """

    model_config = ConfigDict(frozen=True)

    target_id: str = Field(min_length=1, description="The target this issue advances.")
    project_key: str = Field(default="", description="The Jira project, from jira.project_key.")
    parent: str = Field(default="", description="The epic, from jira.epic.")
    issue_type: str = Field(default="", description="The type, from jira.framework_type.")
    summary: str = Field(default="")
    description: str = Field(default="")
    labels: tuple[str, ...] = Field(default=())

    def missing(self) -> str:
        """Name what stops this draft from being filed.

        A draft renders on the page whatever is configured, because a person reading the
        description learns what the council found either way. The create call is the one
        that has to refuse, so the test lives here rather than in :func:`draft_for`.

        :returns: One sentence naming every absent setting, or an empty string.
        """
        absent = [
            name
            for name, value in (
                ("jira.project_key", self.project_key),
                ("jira.epic", self.parent),
                ("jira.framework_type", self.issue_type),
            )
            if not value
        ]
        if not absent:
            return ""
        joined = ", ".join(absent)
        return (
            f"{joined} is empty. Each one is private, so the tracked configuration file "
            "leaves it blank. Set it in config/sodbreak.local.toml, or export the matching "
            "SODBREAK_ variable."
        )

    def fields(self) -> dict[str, Any]:
        """Render the draft as the ``fields`` object the create route takes.

        :returns: The mapping :meth:`~sodbreak.jira.client.JiraClient.create_issue` sends.
        """
        return {
            "project": {"key": self.project_key},
            "summary": self.summary,
            "description": self.description,
            "issuetype": {"name": self.issue_type},
            "labels": list(self.labels),
            "parent": {"key": self.parent},
        }


def _summary_for(target: Target, verdict: Verdict, pass_level: int) -> str:
    """Compose the summary line of one framework issue.

    :param target: The target the issue advances.
    :param verdict: The latest verdict on it.
    :param pass_level: The rubric level that counts as a pass.
    :returns: The summary, cut to :data:`MAX_SUMMARY` characters.
    """
    return f"{target.title}: raise level {verdict.level} to level {pass_level}"[:MAX_SUMMARY]


def _monospace(text: str) -> str:
    """Render one short value as Jira monospace.

    Wiki markup spells monospace with two braces on each side, and an f-string needs two
    braces to write one. So the nesting lives here rather than at six call sites.

    :param text: The value, such as a target id or a file location.
    :returns: The marked up text.
    """
    return f"{{{{{text}}}}}"


def _description_for(target: Target, verdict: Verdict, pass_level: int) -> str:
    """Compose the description of one framework issue, in Jira wiki markup.

    Wiki markup rather than Atlassian Document Format, because the client talks to API
    version 2 on both Cloud and Data Center. :mod:`sodbreak.jira.client` records why.

    :param target: The target the issue advances.
    :param verdict: The latest verdict on it.
    :param pass_level: The rubric level that counts as a pass.
    :raises KeyError: The rubric holds no anchor at one of the two levels.
    :returns: The description.
    """
    lines = [
        f"sodbreak scored the maturity target {_monospace(target.id)} at level "
        f"{verdict.level}. A pass needs level {pass_level}.",
        "",
        "h3. The target",
        "",
        f"*{target.title}*",
        "",
        target.description,
        "",
        "h3. Where the project stands",
        "",
        f"*Level {verdict.level}:* {target.anchor(verdict.level)}",
        "",
        "h3. What a pass looks like",
        "",
        f"*Level {pass_level}:* {target.anchor(pass_level)}",
        "",
        "h3. Why the council said so",
        "",
        verdict.reason or "The council recorded no reason.",
        "",
    ]
    if verdict.recommendations:
        lines += ["h3. What the council recommends", ""]
        lines += [f"# {text}" for text in verdict.recommendations]
        lines.append("")
    if verdict.citations:
        lines += ["h3. What the council read", ""]
        lines += [
            f"* {_monospace(citation.locator())}"
            + (f" reads: {citation.quote.strip()}" if citation.quote.strip() else "")
            for citation in verdict.citations
        ]
        lines.append("")
    lines += [
        "----",
        "",
        f"sodbreak filed this issue. The label {_monospace(framework_label(target.id))} binds "
        f"it to the target {_monospace(target.id)}, so a cycle on this issue may advance that "
        "target and no other. Remove the label to break the binding.",
    ]
    return "\n".join(lines)


def draft_for(
    target: Target, verdict: Verdict, *, settings: Settings, pass_level: int
) -> TicketDraft:
    """Compose the Jira issue one failing target deserves.

    The function is pure. It makes no Jira call, no model call, and no store read, so the
    preview on the targets page and the filed issue are the same bytes. A test builds a
    target and a verdict by hand and reads the whole description.

    An absent setting produces a draft all the same, and :meth:`TicketDraft.missing` names
    it. A person reading a description learns what the council found whether or not the
    board is reachable.

    :param target: The target the issue advances.
    :param verdict: The latest verdict on it.
    :param settings: The resolved settings, for the project, the epic, and the issue type.
    :param pass_level: The rubric level that counts as a pass.
    :raises KeyError: The rubric holds no anchor at one of the two levels.
    :returns: The draft.
    """
    jira = settings.jira
    return TicketDraft(
        target_id=target.id,
        project_key=jira.project_key,
        parent=jira.epic,
        issue_type=jira.framework_type,
        summary=_summary_for(target, verdict, pass_level),
        description=_description_for(target, verdict, pass_level),
        labels=(framework_label(target.id),),
    )


class GroomReport(BaseModel):
    """What one groom pass did.

    The report is the whole account. ``sodbreak work groom`` prints it and the worker logs
    one line of it, so a person reads the same facts from either side.
    """

    failing: int = Field(default=0, description="How many active targets fail right now.")
    drafted: list[str] = Field(
        default_factory=list,
        description="Targets whose record is a draft, waiting on a person to press it.",
    )
    would_file: list[str] = Field(
        default_factory=list,
        description="Targets a real pass would have filed. A dry run fills this.",
    )
    filed: list[str] = Field(default_factory=list, description="Issue keys this pass filed.")
    failed: list[str] = Field(
        default_factory=list,
        description="Targets whose create failed. The record holds the whole reason.",
    )
    notes: list[str] = Field(
        default_factory=list,
        description="One line per thing a person should know, such as a reached cap.",
    )

    def summarize(self) -> str:
        """Render the report as one line.

        :returns: The line a log and a terminal both carry.
        """
        return (
            f"{self.failing} failing, {len(self.drafted)} drafted, {len(self.filed)} filed, "
            f"{len(self.failed)} failed"
        )


@dataclass(slots=True)
class GroomChannel:
    """Draft an issue for every failing target, and file the requested ones.

    The record store is the required part. Every other collaborator is optional, and each
    absent one narrows what the channel does rather than stopping it. No queue means the
    channel reads and writes records and files nothing, which is exactly what the web
    process needs. No registry means the channel reads a record and composes no draft.

    The queue carries the Jira client rather than a second field holding one. The groom
    files an issue and then waives the start delay on it, so it needs the queue either way,
    and two fields could disagree about which board is which.

    :ivar records: The record store that holds the tickets.
    :ivar settings: The resolved settings, for the project, the epic, and the three rules.
    :ivar queue: The work queue, or ``None`` for a process that cannot reach Jira.
    :ivar targets: The loaded target library, or ``None`` to compose no draft.
    """

    records: RecordStore
    settings: Settings
    queue: WorkQueue | None = None
    targets: TargetRegistry | None = None

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        records: RecordStore,
        queue: WorkQueue | None = None,
        targets: TargetRegistry | None = None,
    ) -> GroomChannel:
        """Build the channel from the resolved settings.

        :param settings: The resolved settings.
        :param records: The record store.
        :param queue: The work queue. ``None`` builds a channel that files nothing.
        :param targets: The loaded target library.
        :returns: The channel.
        """
        return cls(records=records, settings=settings, queue=queue, targets=targets)

    @property
    def client(self) -> JiraClient | None:
        """Return the Jira client, when one is reachable.

        :returns: The queue's client, or ``None``.
        """
        return self.queue.client if self.queue is not None else None

    @property
    def project_id(self) -> str:
        """Return the project every ticket belongs to.

        :returns: The id from ``project.id``.
        """
        return self.settings.project.id

    @property
    def pass_level(self) -> int:
        """Return the rubric level that counts as a pass.

        :returns: The level from ``project.pass_level``.
        """
        return self.settings.project.pass_level

    # --- storage -------------------------------------------------------------------------

    def _record(self, ticket: FrameworkTicket) -> Record:
        """Build the record that holds one ticket.

        The state reaches ``Record.status``, so the worker reads every requested ticket
        through the status index in one query rather than by scanning the table.

        :param ticket: The ticket.
        :returns: The record.
        """
        pk, sk = ticket_key(ticket.project_id, ticket.target_id)
        return Record(
            pk=pk,
            sk=sk,
            kind=RecordKind.TICKET,
            data=ticket.model_dump(mode="json"),
            status=str(ticket.state),
        )

    def get(self, target_id: str) -> FrameworkTicket | None:
        """Read the ticket record for one target.

        :param target_id: The target id.
        :returns: The ticket, or ``None`` when nothing is stored.
        """
        pk, sk = ticket_key(self.project_id, target_id)
        found = self.records.get(pk, sk)
        if found is None:
            return None
        return FrameworkTicket.model_validate(found.data)

    def tickets(self) -> list[FrameworkTicket]:
        """Read every ticket record in this project, in target id order.

        The index page reads this, so one query fills a whole column.

        :returns: The tickets.
        """
        pk, _ = project_key(self.project_id)
        return [
            FrameworkTicket.model_validate(record.data)
            for record in self.records.query(pk, sk_prefix=ticket_prefix())
        ]

    def save(self, ticket: FrameworkTicket) -> FrameworkTicket:
        """Write one ticket record.

        :param ticket: The ticket.
        :returns: The ticket, with its timestamps filled.
        """
        now = dt.datetime.now(tz=dt.UTC)
        written = ticket.model_copy(
            update={"created_at": ticket.created_at or now, "updated_at": now}
        )
        self.records.put(self._record(written))
        return written

    def ensure(self, target_id: str) -> FrameworkTicket:
        """Read the ticket record for one target, composing a draft when none is stored.

        This writes nothing. A target nobody has looked at holds no record, and a page that
        wrote one on every view would fill the table with drafts nobody asked for.

        :param target_id: The target id.
        :returns: The stored ticket, or a fresh draft.
        """
        found = self.get(target_id)
        if found is not None:
            return found
        return FrameworkTicket(project_id=self.project_id, target_id=target_id)

    def request(self, target_id: str, *, by: str) -> FrameworkTicket:
        """Mark one ticket as requested, so the worker files it on its next poll.

        A person is never blocked by the refile window. This records the request whatever
        the stored state says, because the page already stated how many days are left and
        the choice is then informed.

        :param target_id: The target id.
        :param by: Who asked. The page passes the signed in name.
        :returns: The written ticket.
        """
        ticket = self.ensure(target_id)
        return self.save(
            ticket.model_copy(
                update={"state": TicketState.REQUESTED, "requested_by": by, "error": ""}
            )
        )

    # --- the draft -----------------------------------------------------------------------

    def draft(self, target_id: str, verdict: Verdict) -> TicketDraft | None:
        """Compose the draft for one target.

        :param target_id: The target id.
        :param verdict: The latest verdict on it.
        :returns: The draft, or ``None`` when no registry is loaded or the registry holds no
            such target.
        """
        if self.targets is None or target_id not in self.targets:
            return None
        return draft_for(
            self.targets.get(target_id),
            verdict,
            settings=self.settings,
            pass_level=self.pass_level,
        )

    # --- what fails ------------------------------------------------------------------------

    def maturity(self) -> int:
        """Read the project maturity.

        :returns: The stored maturity, or the configured one when no record exists.
        """
        pk, sk = project_key(self.project_id)
        found = self.records.get(pk, sk)
        if found is None:
            return self.settings.project.maturity
        try:
            return ProjectState.model_validate(found.data).maturity
        except ValueError:
            LOGGER.warning("the project record does not read as a project state")
            return self.settings.project.maturity

    def failing(self) -> list[Verdict]:
        """Read the latest verdict of every active target that fails.

        The target state record holds the latest verdict, so this is one query rather than
        a walk over every cycle.

        :returns: The verdicts, in target id order. No registry returns nothing, because a
            channel that cannot name an active target cannot say what fails.
        """
        if self.targets is None:
            return []
        maturity = self.maturity()
        pk, prefix = target_state_key(self.project_id, "")
        found: list[Verdict] = []
        for record in self.records.query(pk, sk_prefix=prefix):
            try:
                verdict = Verdict.model_validate(record.data)
            except ValueError:
                LOGGER.warning("a target state record under %s does not read as a verdict", pk)
                continue
            if verdict.target_id not in self.targets:
                continue
            if not self.targets.get(verdict.target_id).is_active(maturity):
                continue
            if verdict.level < self.pass_level:
                found.append(verdict)
        return sorted(found, key=lambda verdict: verdict.target_id)

    # --- reconciling against Jira ------------------------------------------------------------

    def settle(self, ticket: FrameworkTicket) -> FrameworkTicket:
        """Reconcile one ticket record against what Jira actually holds.

        One query covers three cases a record alone cannot. A person may have written the
        ticket by hand, a create may have landed with its answer lost, and a filed issue may
        since have closed. The query carries no status clause for that reason, so it returns
        the closed issue as well as the open one.

        :param ticket: The stored or drafted ticket.
        :raises JiraError: The query failed.
        :returns: The ticket, reconciled. The caller saves it when it changed.
        """
        client = self.client
        if client is None:
            return ticket
        query = label_query(client.epic, framework_label(ticket.target_id))
        if not query:
            return ticket
        found = client.work_items(query, max_issues=self.settings.jira.page_size)
        live = [issue for issue in found if not issue.is_finished()]
        if live:
            return self._as_filed(ticket, live[0])
        closed = [issue for issue in found if issue.closed_at() is not None]
        if closed:
            newest = max(closed, key=lambda issue: issue.closed_at() or _FLOOR)
            return self._as_closed(ticket, newest)
        return ticket

    def _as_filed(self, ticket: FrameworkTicket, issue: WorkItem) -> FrameworkTicket:
        """Return the ticket as a filed one, pointing at a live issue.

        :param ticket: The stored or drafted ticket.
        :param issue: The open issue the label query found.
        :returns: The ticket.
        """
        return ticket.model_copy(
            update={
                "state": TicketState.FILED,
                "issue_key": issue.key,
                "issue_url": issue.url,
                "summary": issue.summary or ticket.summary,
                "closed_at": None,
                "error": "",
            }
        )

    def _as_closed(self, ticket: FrameworkTicket, issue: WorkItem) -> FrameworkTicket:
        """Return the ticket as a closed one, holding the refile window open.

        :param ticket: The stored or drafted ticket.
        :param issue: The closed issue the label query found.
        :returns: The ticket. An elapsed window returns a draft instead, so the next pass
            may file a replacement.
        """
        closed = ticket.model_copy(
            update={
                "state": TicketState.CLOSED,
                "issue_key": issue.key,
                "issue_url": issue.url,
                "summary": issue.summary or ticket.summary,
                "closed_at": issue.closed_at(),
                "error": "",
            }
        )
        if closed.refile_allowed(_now(), after_days=self.settings.jira.refile_after_days):
            return closed.model_copy(update={"state": TicketState.DRAFT})
        return closed

    def open_count(self) -> int:
        """Count how many framework issues stay open in this project.

        The record set answers it, because :meth:`settle` reconciles every record against
        Jira in the same pass. A second Jira query would read the same thing twice.

        :returns: The count.
        """
        return len([ticket for ticket in self.tickets() if ticket.state is TicketState.FILED])

    # --- one pass ----------------------------------------------------------------------------

    def run_once(self, *, dry_run: bool = False) -> GroomReport:
        """Draft an issue for every failing target, and file the requested ones.

        The worker calls this on a poll that claimed nothing, and ``sodbreak work groom``
        calls it from a terminal. Every failure is recorded rather than raised, because a
        groom failure must never stop the worker.

        :param dry_run: Reconcile and report, and write nothing.
        :returns: What the pass did.
        """
        report = GroomReport()
        if self.targets is None:
            report.notes.append("No target library is loaded, so sodbreak drafted nothing.")
            return report
        verdicts = self.failing()
        report.failing = len(verdicts)
        for verdict in verdicts:
            self._one_target(verdict, report, dry_run=dry_run)
        self._explain_drafts(report)
        return report

    def _explain_drafts(self, report: GroomReport) -> None:
        """Say why a draft went no further, when the answer is a setting rather than a person.

        A draft waits for one of two things, and the count alone does not say which. It may
        wait for a person to press the button on the targets page, or it may wait for a
        setting nobody has turned on. Those read the same in a log, and that cost hours once:
        ``jira.auto_file_framework`` was set in a shell, the host resolved it, and the
        container never received it, so every pass reported a draft and nothing else.

        One note covers the whole pass rather than one per target, because the reason is the
        same for all of them and this runs on every idle poll.

        :param report: The report to add to.
        """
        if not report.drafted or self.settings.jira.auto_file_framework:
            return
        report.notes.append(
            f"{len(report.drafted)} drafted and none filed, because "
            f"jira.auto_file_framework is off. Each draft waits for the button on its "
            f"target page. Set SODBREAK_JIRA_AUTO_FILE_FRAMEWORK=true to file without one."
        )

    def _one_target(self, verdict: Verdict, report: GroomReport, *, dry_run: bool) -> None:
        """Settle one failing target, and file its issue when the rules allow.

        :param verdict: The failing verdict.
        :param report: The report to add to.
        :param dry_run: Write nothing and file nothing.
        """
        jira = self.settings.jira
        ticket = self.ensure(verdict.target_id)
        try:
            settled = self.settle(ticket)
        except JiraError as exc:
            report.notes.append(f"The duplicate check for {verdict.target_id} failed: {exc}")
            LOGGER.warning("the duplicate check for %s failed", verdict.target_id)
            return
        if settled != ticket:
            ticket = self._store(settled, dry_run=dry_run)
        if ticket.state is TicketState.FILED:
            return
        if ticket.state is TicketState.CLOSED:
            left = ticket.days_left(_now(), after_days=jira.refile_after_days)
            report.notes.append(
                f"{ticket.target_id} closed as {ticket.issue_key}, so the refile window "
                f"holds the slot for {left} more days."
            )
            return
        if ticket.state is TicketState.DRAFT and jira.auto_file_framework:
            ticket = self._store(
                ticket.model_copy(
                    update={"state": TicketState.REQUESTED, "requested_by": _AUTO},
                ),
                dry_run=dry_run,
            )
        if ticket.state is not TicketState.REQUESTED:
            report.drafted.append(ticket.target_id)
            return
        if self.open_count() >= jira.max_framework_issues:
            report.notes.append(
                f"The project already holds {jira.max_framework_issues} open framework "
                f"issues, so {ticket.target_id} waits."
            )
            return
        self._file(ticket, verdict, report, dry_run=dry_run)

    def _store(self, ticket: FrameworkTicket, *, dry_run: bool) -> FrameworkTicket:
        """Write one ticket unless this is a dry run.

        :param ticket: The ticket.
        :param dry_run: Write nothing.
        :returns: The ticket.
        """
        return ticket if dry_run else self.save(ticket)

    def _file(
        self, ticket: FrameworkTicket, verdict: Verdict, report: GroomReport, *, dry_run: bool
    ) -> None:
        """File one requested issue, and record what happened.

        The create is the irreversible step, so the record follows it rather than leading
        it. :meth:`settle` is what makes a repeat safe. A create whose answer was lost is
        found by its label on the next pass, and no second issue appears.

        :param ticket: The requested ticket.
        :param verdict: The latest verdict on its target.
        :param report: The report to add to.
        :param dry_run: File nothing.
        """
        draft = self.draft(ticket.target_id, verdict)
        if draft is None:
            report.notes.append(f"The target library holds no {ticket.target_id}.")
            return
        client = self.client
        if dry_run or client is None:
            report.would_file.append(ticket.target_id)
            return
        try:
            issue = client.create_issue(draft)
        except JiraError as exc:
            LOGGER.warning("filing an issue for %s failed", ticket.target_id)
            self.save(ticket.model_copy(update={"state": TicketState.FAILED, "error": str(exc)}))
            report.failed.append(ticket.target_id)
            return
        self.save(
            ticket.model_copy(
                update={
                    "state": TicketState.FILED,
                    "issue_key": issue.key,
                    "issue_url": issue.url,
                    "summary": draft.summary,
                    "error": "",
                }
            )
        )
        self._waive_delay(issue)
        report.filed.append(issue.key)

    def _waive_delay(self, issue: WorkItem) -> None:
        """Let the next poll claim the issue sodbreak just filed.

        ``jira.start_delay_seconds`` defaults to six hours and runs from the time Jira
        created the issue. The delay exists because a person keeps editing an issue after
        writing it. sodbreak does not, so an issue it wrote itself waits for nothing.

        A failure here logs and returns. The issue is filed, and a six hour wait is a far
        smaller fault than a groom that raises.

        :param issue: The filed issue, as the create read it back.
        """
        if self.queue is None:
            return
        held = self.queue.stored(issue.key)
        waived = issue.model_copy(update={"skip_start_delay": True})
        if held is None:
            self.queue.save(waived, expected_version=None)
            return
        stored, version = held
        self.queue.save(
            stored.model_copy(update={"skip_start_delay": True}), expected_version=version
        )
