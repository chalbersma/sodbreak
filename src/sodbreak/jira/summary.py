"""The executive summary sodbreak comments onto a Jira issue.

A cycle finishes and nothing tells the person who filed the ticket what happened. The
record exists. The cycle holds every stage, the plan holds the rationale, and the commit
subject already wrote the one line version. All of it sits in the dashboard and in git, and
none of it reaches the issue. So the loop writes that answer onto the issue, in prose,
grouped by day.

**One comment covers one ISO week.** A long lived issue runs many cycles, and one comment
per cycle would bury the issue under noise. A cycle inside the week edits the existing
comment. A cycle in a new week starts a new one. A reader then scrolls one comment per week
of work, and each one reads as a timeline.

**Every commit on every branch of the issue is a row.** Before the comment is written the
channel reads origin: the branch sodbreak works on, the bare legacy one, and every branch a
person pushed beside them under the same stem. Each commit becomes a row at the moment its
author made it and a milestone on the chart, whoever made it. So a person who fixes a thing
by hand on their own branch sees it in the week, and the person who filed the ticket sees
that somebody did.

**A model writes one paragraph per day.** The paragraph is rewritten while the day runs,
whenever the day's rows change, so the comment keeps up with the afternoon. On the first
publish after the day ends it is written once more and then it is final. Nothing rewrites a
closed day, and the paragraph is stored, so :func:`comment_body` stays a pure function of
the record and a republish renders the same bytes. A test reads it with no Jira and no model.

**sodbreak composes the chart source.** The bars are stage timestamps, and the data is
already exact. A model cannot improve it and a bad block fails to render. Jira renders no
Mermaid either, so the chart goes up as a rendered PNG attachment and the comment embeds it
by name.

**A failed summary never fails a cycle.** The work shipped. A missing comment is a cosmetic
loss, so every failure here logs and returns.

This module is not exported from :mod:`sodbreak.jira`. It reaches the model layer and the
renderer, and the package init serves the web process too, which needs neither.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import re
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from sodbreak.act.protocol import ACTOR_ROLE
from sodbreak.config import DEFAULT_TIMEZONE
from sodbreak.councils.prompts import render
from sodbreak.jira.queue import record_branch_tips
from sodbreak.llm.agents import AgentBuildError, build_agent, run_agent
from sodbreak.llm.registry import UnknownRoleError
from sodbreak.loop.budget import summary_limits
from sodbreak.mermaid import MermaidError
from sodbreak.mermaid import render as render_chart
from sodbreak.models.cycle import CycleStatus
from sodbreak.models.work import (
    BranchLine,
    CycleNote,
    DayParagraph,
    IssueSummary,
    NoteKind,
    StageBar,
    WorkItem,
    issue_key_of_branch,
)
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import summary_key, summary_prefix, work_key

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from pydantic_ai.usage import UsageLimits

    from sodbreak.config import Settings
    from sodbreak.forges.workspace import Commit, WorkspaceManager
    from sodbreak.jira.client import JiraClient
    from sodbreak.llm.registry import ModelRegistry
    from sodbreak.models.cycle import Cycle
    from sodbreak.models.plan import Plan
    from sodbreak.storage.base import RecordStore

__all__ = [
    "CHART_DATE",
    "CHART_WIDTH",
    "MAX_BODY",
    "MAX_MILESTONES",
    "MIN_BAR_MINUTES",
    "SUMMARIZER_INSTRUCTIONS",
    "SUMMARIZER_ROLE",
    "CycleSummary",
    "SummaryChannel",
    "SweepReport",
    "ask_note",
    "author_slug",
    "chart_name",
    "comment_body",
    "commit_note",
    "day_digest",
    "failed_note",
    "gantt_source",
    "rebase_note",
    "rejected_note",
    "summary_marker",
    "week_of",
]

LOGGER = logging.getLogger(__name__)

#: The ``[models]`` key the paragraph runs on. An absent key falls back to ``actor``.
SUMMARIZER_ROLE = "summarizer"

#: How many characters a paragraph may hold. The persona asks for under 80 words, and
#: this is the ceiling that makes a model which ignores that still fit in a comment.
MAX_BODY = 600

#: The shortest bar the chart draws, in minutes. Mermaid draws nothing from no duration, so
#: a stage that rounded to zero minutes needs a floor. Five minutes is a mark a reader can
#: see on a working day, rather than one that is technically correct and invisible.
MIN_BAR_MINUTES = 5

#: How many commit milestones one chart draws. A week with more commits than this draws the
#: first ones by time and the comment rows carry the rest, because Mermaid stacks every
#: milestone on its own line and the chart would run off the page.
MAX_MILESTONES = 40

#: The date every bar carries. :func:`gantt_source` says why the chart folds a week onto one
#: day, and the value itself means nothing. The axis prints the hour alone.
CHART_DATE = "2000-01-01"

#: How wide the rendered chart is, in pixels. merman defaults to 800, which crowds a working
#: day of sections into an unreadable strip.
CHART_WIDTH = 1400

#: What the summarizer is for. The persona bans invention, because this text goes to the
#: person who filed the ticket and nothing checks it before it does.
SUMMARIZER_INSTRUCTIONS = """
You write one paragraph for the person who filed a Jira ticket.

They read the board, not the code. Tell them what changed on this day and what it means for
the ticket.

Rules:
1. Write one paragraph. Stay under 80 words.
2. Report only what the input states. Invent nothing. Name no file the input does not name.
3. Write active voice and plain words. Use no marketing adjective.
4. Do not repeat a commit subject word for word. Say what the day adds up to.
5. Name a person when the input names one, and say sodbreak when sodbreak did it.
6. Do not greet, do not sign off, and do not offer to help.
""".strip()

#: What :func:`author_slug` keeps. Mermaid reads a task name up to the colon, and a label
#: with punctuation in it has broken the renderer before.
_UNSAFE = re.compile(r"[^a-z0-9-]+")


def summary_marker(issue_key: str, week: str) -> str:
    """Return the marker one weekly comment carries.

    The marker is how a reader, and a later recovery path, recognise a sodbreak comment.
    It follows the convention :func:`sodbreak.jira.feedback.marker_for` set.

    :param issue_key: The Jira issue key.
    :param week: The ISO week, such as ``2026-W52``.
    :returns: The marker text.
    """
    return f"[sodbreak:summary:{issue_key}:{week}]"


def week_of(moment: dt.datetime, timezone: str) -> str:
    """Return the ISO week one moment falls in, read in one zone.

    The zone decides the answer near a week boundary. A cycle that finishes at 17:00
    Sunday Pacific is already Monday in UTC, and the two answers name different weeks.

    :param moment: The moment to place. A naive value reads as UTC.
    :param timezone: The IANA zone name.
    :raises ZoneInfoNotFoundError: The name is not an IANA zone.
    :returns: The week, such as ``2026-W52``.
    """
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.UTC)
    local = moment.astimezone(ZoneInfo(timezone))
    year, week, _ = local.isocalendar()
    return f"{year}-W{week:02d}"


def _local_date(moment: dt.datetime, zone: ZoneInfo) -> dt.date:
    """Return the calendar day one moment falls on in one zone.

    :param moment: The moment. A naive value reads as UTC.
    :param zone: The zone.
    :returns: The date.
    """
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.UTC)
    return moment.astimezone(zone).date()


def chart_name(summary: IssueSummary) -> str:
    """Return the file name the chart goes up under.

    The revision is in the name because Jira keeps two attachments of the same name, and
    the comment has to embed exactly one of them.

    :param summary: The week record, with its revision already set.
    :returns: The file name.
    """
    return f"sodbreak-{summary.issue_key}-{summary.week}-{summary.revision}.png"


def author_slug(author: str) -> str:
    """Render an author name as a chart task name.

    :param author: The name git recorded.
    :returns: Lower case letters, digits, and hyphens. ``someone`` for a name with none.
    """
    return _UNSAFE.sub("-", author.lower()).strip("-") or "someone"


def day_digest(notes: Iterable[CycleNote]) -> str:
    """Digest the rows one day holds, so a paragraph knows whether its input changed.

    :param notes: The rows of one day.
    :returns: A short hex digest of the sorted row keys.
    """
    keys = sorted("\x1f".join(note.key()) for note in notes)
    return hashlib.sha1("\n".join(keys).encode("utf-8"), usedforsecurity=False).hexdigest()[:16]


def _plural(count: int, word: str) -> str:
    """Return a count and its noun, with the noun pluralised.

    :param count: How many.
    :param word: The singular noun.
    :returns: The phrase, such as ``3 cycles``.
    """
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def comment_body(summary: IssueSummary, *, chart: str = "") -> str:
    """Render the wiki markup comment that carries one week of work.

    This reads the record alone. Nothing here calls Jira, calls a model, reads a cycle, or
    reads git, which is what makes the comment reproducible from storage.

    The footer names the zone on purpose. A reader in another zone can then see why a cycle
    sits under one day and not the next.

    :param summary: The week record.
    :param chart: The attachment name to embed. Empty leaves the image out, which is what a
        failed render falls back to.
    :raises ZoneInfoNotFoundError: The record names a zone this system cannot resolve.
    :returns: The comment text, in Jira wiki markup.
    """
    days = summary.days()
    cycles = len(summary.cycle_notes())
    commits = sum(1 for note in summary.notes if note.kind is NoteKind.COMMIT)
    lines = [
        summary_marker(summary.issue_key, summary.week),
        "",
        f"h3. sodbreak worked on {summary.issue_key} this week",
        "",
        f"Week {summary.week}. {_plural(cycles, 'cycle')} and {_plural(commits, 'commit')} "
        f"this week, {summary.issue_cycles} cycles on this issue to date.",
    ]
    if chart:
        lines += ["", f"!{chart}|thumbnail!"]
    branches = summary.sorted_branches()
    if branches:
        lines += ["", "*Branches:*"]
        for line in branches:
            name = f"[{line.branch}|{line.url}]" if line.url else line.branch
            if line.deleted:
                name += " (merged and deleted)"
            text = f"* {name}: {_plural(line.commits, 'commit')}"
            if line.pull_request_url:
                text += f", [Pull request|{line.pull_request_url}]"
            lines.append(text)
    for day, notes in days:
        lines += ["", f"h4. {day:%A} {day.day} {day:%B}", ""]
        paragraph = summary.paragraph_for(day)
        if paragraph.text:
            lines += [paragraph.text, ""]
        for note in notes:
            lines += _note_lines(note)
    lines += [
        "",
        "----",
        f"Written by sodbreak. It edits this comment through week {summary.week}, and a "
        "day's paragraph is rewritten until the day closes.",
        f"Days read in {summary.timezone}.",
    ]
    return "\n".join(lines)


def _note_lines(note: CycleNote) -> list[str]:
    """Render one row of the comment, by its kind.

    A delivered cycle reads as it always did. Every other kind opens with a word in
    parentheses that says what happened, and the reason or the author follows, so the
    week reads as a timeline of the issue rather than of the agent alone.

    :param note: The row.
    :returns: The wiki markup lines.
    """
    kind = note.kind
    if kind is NoteKind.CYCLE:
        lines = [f"* {note.headline or note.cycle_id}"]
        if note.body:
            lines.append(f"** {note.body}")
        if note.pull_request_url:
            lines.append(f"** [Pull request|{note.pull_request_url}]")
        return lines
    if kind is NoteKind.FAILED:
        lines = [f"* (failed) {note.headline or note.cycle_id}"]
        if note.reason:
            lines.append(f"** {note.reason}")
        return lines
    if kind is NoteKind.REJECTED:
        who = f" by {note.author}" if note.author else ""
        lines = [f"* (rejected{who}) {note.headline or note.cycle_id}"]
        if note.reason:
            lines.append(f"** {note.reason}")
        return lines
    if kind is NoteKind.ASK:
        who = f" by {note.author}" if note.author else ""
        what = note.ask_kind or "ask"
        lines = [f"* ({what} ask{who}) {note.headline or note.cycle_id}"]
        if note.reason:
            lines.append(f"** {note.reason}")
        return lines
    if kind is NoteKind.COMMIT:
        who = f" by {note.author}" if note.author else ""
        where = f" on {note.branch}" if note.branch else ""
        return [f"* (commit {note.sha[:7]}{who}{where}) {note.headline}"]
    lines = [f"* (rebased) {note.headline or note.cycle_id}"]
    if note.reason:
        lines.append(f"** {note.reason}")
    return lines


def _chart_label(note: CycleNote) -> str:
    """Return the word a non cycle row carries on the chart.

    :param note: The row.
    :returns: The label, with no space in it, because Mermaid reads the first space as the
        end of the task name.
    """
    kind = note.kind
    if kind is NoteKind.ASK:
        return f"ask-{note.ask_kind}" if note.ask_kind else "ask"
    if kind is NoteKind.COMMIT:
        return f"commit-{note.sha[:7]}"
    return str(kind)


def gantt_source(summary: IssueSummary) -> str:
    """Compose the Mermaid Gantt chart for one week of work.

    One ``section`` per day, one bar per stage. **The axis is the time of day, not the
    date.** Every bar carries one reference date, and the section heading names the real
    day instead.

    A calendar axis across a whole week was the obvious shape and it does not work. A
    rendered week is about 2000 pixels wide, so one day is under 300 of them, and a ninety
    minute Act run draws as a mark too thin to read. Folding the week onto one day makes
    every bar wide enough to carry its own label, and the reader still learns the hour the
    stage ran. Mermaid trims the axis to the hours the work covered, so a team that works
    one shift gets a chart of that shift.

    The reference date is a constant rather than today. ``dateFormat HH:mm`` would parse
    against the render clock, and a render that straddled midnight would then place two
    bars on two different days.

    Every row kind draws. A delivered cycle draws one bar per stage, as it always did. A
    failed or a rejected cycle draws the same bars tagged ``crit``, so the eye finds them. A
    row with no bars, which a rejection and an ask without timing are, draws one bar at its
    moment. A commit draws as a milestone at the moment its author made it, labelled by the
    seven character sha and the author, because the chart knows when a commit was made and
    not how long it took. A rebase draws as a milestone too. Past :data:`MAX_MILESTONES`
    commits in one week the chart stops drawing them, and the comment rows carry the rest.

    The output is a pure function of the record. :meth:`~sodbreak.models.work.IssueSummary
    .days` orders the rows, the minutes are whole numbers the record already holds, and no
    model text reaches the chart, so two renders of one record produce one byte sequence.

    :param summary: The week record.
    :raises ZoneInfoNotFoundError: The record names a zone this system cannot resolve.
    :returns: The Mermaid source.
    """
    zone = summary.zone()
    lines = [
        "gantt",
        "    %% Every bar carries one reference date. The section names the real day.",
        f"    title {summary.issue_key}, week {summary.week}, by time of day",
        "    dateFormat YYYY-MM-DD HH:mm",
        "    axisFormat %H:%M",
        "    tickInterval 2hour",
    ]
    milestones = 0
    for day, notes in summary.days():
        lines.append(f"    section {day:%a} {day.day}")
        for note in notes:
            if note.kind is NoteKind.COMMIT:
                milestones += 1
                if milestones > MAX_MILESTONES:
                    continue
            lines += _chart_lines(note, zone)
    return "\n".join(lines) + "\n"


def _stamp(moment: dt.datetime, zone: ZoneInfo) -> str:
    """Render one moment as the chart's reference date and the local time of day.

    :param moment: The moment, in UTC or naive.
    :param zone: The display zone.
    :returns: The stamp, such as ``2000-01-01 09:30``.
    """
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.UTC)
    local = moment.astimezone(zone)
    # The date is the constant. The day this bar belongs to is the section above it, and a
    # bar that runs past midnight rolls onto the next reference day on its own.
    return f"{CHART_DATE} {local:%H:%M}"


def _chart_lines(note: CycleNote, zone: ZoneInfo) -> list[str]:
    """Render the chart entries one row draws.

    :param note: The row.
    :param zone: The display zone.
    :returns: The Mermaid task lines, indented for the section they sit in.
    """
    kind = note.kind
    if kind is NoteKind.COMMIT:
        who = author_slug(note.author)
        return [f"    {_chart_label(note)} {who} :milestone, {_stamp(note.finished_at, zone)}, 0m"]
    short = note.cycle_id[-4:]
    if kind.is_milestone:
        return [
            f"    {_chart_label(note)} {short} :milestone, {_stamp(note.finished_at, zone)}, 0m"
        ]
    tag = "crit, " if kind.is_critical else ""
    if not note.stage_bars:
        # A row with no timing of its own still marks its moment, so a rejection written
        # from a page shows beside the cycle it rejected.
        return [
            f"    {_chart_label(note)} {short} :{tag}{_stamp(note.finished_at, zone)}, "
            f"{MIN_BAR_MINUTES}m"
        ]
    lines = []
    for bar in note.stage_bars:
        minutes = max(bar.minutes, MIN_BAR_MINUTES)
        lines.append(f"    {bar.stage} {short} :{tag}{_stamp(bar.started_at, zone)}, {minutes}m")
    return lines


class CycleSummary(BaseModel):
    """What the summarizer returns.

    One field, because prose is the whole job. A structured answer would invite the model
    to restate the row list, which the comment already prints.
    """

    body: str = Field(min_length=1, max_length=MAX_BODY)


def _now() -> dt.datetime:
    """Return the current time, with a zone attached.

    :returns: The current UTC time.
    """
    return dt.datetime.now(tz=dt.UTC)


def _bars(cycle: Cycle) -> list[StageBar]:
    """Copy the stage timings one cycle holds into chart bars.

    A stage with no finish time is skipped. A skipped stage never started, and a running
    stage has no end, so neither draws a bar.

    :param cycle: The finished cycle.
    :returns: One bar per stage that ran, in run order.
    """
    bars: list[StageBar] = []
    for record in cycle.stages:
        elapsed = record.elapsed_seconds()
        if record.started_at is None or elapsed is None:
            continue
        bars.append(
            StageBar(
                stage=str(record.stage),
                started_at=record.started_at,
                minutes=round(elapsed / 60),
            )
        )
    return bars


@dataclass(slots=True)
class SweepReport:
    """What one :meth:`SummaryChannel.sweep` did.

    :ivar gathered: The issues whose branches moved, so their commits were read.
    :ivar closed: ``(issue, week)`` pairs whose comment was posted again to close a day.
    :ivar errors: One sentence per issue the sweep could not finish.
    """

    gathered: list[str] = field(default_factory=list)
    closed: list[tuple[str, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def summarize(self) -> str:
        """Render the sweep as one line.

        :returns: The line.
        """
        parts = [f"gathered {len(self.gathered)}", f"closed {len(self.closed)}"]
        if self.errors:
            parts.append(f"{len(self.errors)} failed")
        return "summary sweep: " + ", ".join(parts)


@dataclass(slots=True)
class SummaryChannel:
    """Write one executive summary comment per ISO week of work.

    The record store is the required part. Every other collaborator is optional, and each
    absent one degrades the result rather than stopping it. No registry means no paragraph.
    No client means the record is written and nothing is posted, which is what a test and a
    dry run want. No git means the week holds the rows the worker wrote and no commit a
    person pushed.

    :ivar records: The record store that holds the week.
    :ivar client: The Jira client, or ``None`` for a process that cannot reach Jira.
    :ivar registry: The role to model mapping, or ``None`` to skip the model call.
    :ivar role: The ``[models]`` key the paragraph runs on.
    :ivar enabled: Write a summary at all. ``jira.comment_summary`` sets it.
    :ivar timezone: The IANA zone that names the week and the day.
    :ivar limits: The ceiling on one paragraph. ``None`` skips the model call, which is how
        ``budget.summary_run_usd = 0.0`` turns it off.
    :ivar commits_for: Reads every commit on every branch of one issue, normally
        :meth:`~sodbreak.forges.workspace.WorkspaceManager.issue_commits`.
    :ivar tips_for: Reads what every work branch on origin points at, normally
        :meth:`~sodbreak.forges.workspace.WorkspaceManager.branch_tips`.
    :ivar branch_url: Renders the forge page of one branch, for the Branches block.
    :ivar branch_prefix: ``forge.branch_prefix``, which the sweep reads issue keys under.
    :ivar own_email: ``forge.committer_email``. A commit with this author email is sodbreak's.
    :ivar clock: The time source, replaceable in a test.
    """

    records: RecordStore
    client: JiraClient | None = None
    registry: ModelRegistry | None = None
    role: str = SUMMARIZER_ROLE
    enabled: bool = True
    timezone: str = DEFAULT_TIMEZONE
    limits: UsageLimits | None = None
    commits_for: Callable[[str], list[Commit]] | None = None
    tips_for: Callable[[], dict[str, str]] | None = None
    branch_url: Callable[[str], str] | None = None
    branch_prefix: str = "sodbreak/"
    own_email: str = "sodbreak@sodbreak.invalid"
    clock: Callable[[], dt.datetime] = _now

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        records: RecordStore,
        client: JiraClient | None = None,
        registry: ModelRegistry | None = None,
        git: WorkspaceManager | None = None,
        test_models: bool = False,
    ) -> SummaryChannel:
        """Build the channel from the resolved settings.

        :param settings: The resolved settings.
        :param records: The record store.
        :param client: The Jira client. ``None`` builds a channel that never posts.
        :param registry: The role to model mapping. ``None`` skips the model call.
        :param git: The workspace manager. ``None`` gathers no commit from origin.
        :param test_models: Every model is a test model, so no cost ceiling applies.
        :returns: The channel.
        """
        return cls(
            records=records,
            client=client,
            registry=registry,
            enabled=settings.jira.comment_summary,
            timezone=settings.jira.summary_timezone,
            limits=summary_limits(settings, test_models=test_models),
            commits_for=None if git is None else git.issue_commits,
            tips_for=None if git is None else git.branch_tips,
            branch_url=None if git is None else git.ref.branch_url,
            branch_prefix=settings.forge.branch_prefix,
            own_email=settings.forge.committer_email,
        )

    # --- storage -----------------------------------------------------------------------

    def _record(self, summary: IssueSummary) -> Record:
        """Build the record that holds one week.

        :param summary: The week.
        :returns: The record.
        """
        pk, sk = summary_key(summary.issue_key, summary.week)
        return Record(pk=pk, sk=sk, kind=RecordKind.SUMMARY, data=summary.model_dump(mode="json"))

    def get(self, issue_key: str, week: str) -> IssueSummary | None:
        """Read one week of work on one issue.

        :param issue_key: The Jira issue key.
        :param week: The ISO week, such as ``2026-W52``.
        :returns: The week, or None when nothing is stored.
        """
        pk, sk = summary_key(issue_key, week)
        record = self.records.get(pk, sk)
        if record is None:
            return None
        return IssueSummary.model_validate(record.data)

    def weeks(self, issue_key: str) -> list[IssueSummary]:
        """Read every week of work on one issue, oldest first.

        :param issue_key: The Jira issue key.
        :returns: The weeks.
        """
        pk, _ = work_key(issue_key)
        return [
            IssueSummary.model_validate(record.data)
            for record in self.records.query(pk, sk_prefix=summary_prefix())
        ]

    def _item(self, issue_key: str) -> WorkItem | None:
        """Read the stored work item, for its title and its branch tips.

        :param issue_key: The Jira issue key.
        :returns: The item, or ``None`` when the store holds none.
        """
        record = self.records.get(*work_key(issue_key))
        if record is None or record.kind is not RecordKind.WORK:
            return None
        try:
            return WorkItem.model_validate(record.data)
        except ValueError:
            return None

    def _week_for(self, issue_key: str, moment: dt.datetime, now: dt.datetime) -> IssueSummary:
        """Read the week one moment falls in, or start it.

        A week this starts for a commit made long ago counts the cycles stored before it, so
        its header does not read as if no cycle had ever run.

        :param issue_key: The Jira issue key.
        :param moment: The moment.
        :param now: The time a new record carries.
        :returns: The week, stored or new.
        """
        week = week_of(moment, self.timezone)
        found = self.get(issue_key, week)
        if found is not None:
            return found
        earlier = sum(len(w.cycle_notes()) for w in self.weeks(issue_key) if w.week <= week)
        return IssueSummary(
            issue_key=issue_key,
            week=week,
            timezone=self.timezone,
            issue_cycles=earlier,
            created_at=now,
        )

    # --- rows ----------------------------------------------------------------------------

    def _store_row(
        self, summary: IssueSummary, note: CycleNote, now: dt.datetime, *, issue_cycles: int
    ) -> IssueSummary:
        """Add one row to a week and store it, without publishing.

        :param summary: The week.
        :param note: The row to add.
        :param now: The time the record carries.
        :param issue_cycles: The running count of delivered cycles on the issue.
        :returns: The stored week.
        """
        summary = summary.model_copy(
            update={
                "notes": [*summary.notes, note],
                "issue_cycles": issue_cycles,
                "updated_at": now,
            }
        )
        self.records.put(self._record(summary))
        return summary

    def _gather(self, issue_key: str, now: dt.datetime) -> set[str]:
        """Read every commit on every branch of the issue into its weeks.

        A commit the week already holds is left alone. One whose fingerprint the week holds
        under another sha was rebased, so the stored row takes the new sha and the week
        stays one row long. The Branches block of every week this touches is rebuilt.

        A read that fails logs and changes nothing, because the comment reports work that
        already happened and a git fault must not lose a cycle's row.

        :param issue_key: The Jira issue key.
        :param now: The time a new record carries.
        :returns: The weeks whose rows changed.
        """
        if self.commits_for is None:
            return set()
        try:
            commits = self.commits_for(issue_key)
        except Exception:
            LOGGER.exception(
                "the commits of %s could not be read, so the week keeps its rows", issue_key
            )
            return set()
        changed: set[str] = set()
        touched: dict[str, IssueSummary] = {}
        for commit in commits:
            if commit.authored_at is None:
                continue
            note = commit_note(commit, own_email=self.own_email)
            week = week_of(commit.authored_at, self.timezone)
            summary = touched.get(week) or self._week_for(issue_key, commit.authored_at, now)
            stored = summary.holds_commit(note)
            if stored is None:
                summary = summary.model_copy(update={"notes": [*summary.notes, note]})
                changed.add(week)
            elif stored.sha != note.sha or stored.branch != note.branch:
                notes = [
                    note.model_copy(update={"finished_at": s.finished_at}) if s is stored else s
                    for s in summary.notes
                ]
                summary = summary.model_copy(update={"notes": notes})
                changed.add(week)
            touched[week] = summary
        if not touched:
            return set()
        branches = self._branch_lines(issue_key, commits, touched.values())
        for week, summary in touched.items():
            if week in changed or summary.branches != branches:
                summary = summary.model_copy(update={"branches": branches, "updated_at": now})
                self.records.put(self._record(summary))
                changed.add(week)
        return changed

    def _branch_lines(
        self, issue_key: str, commits: list[Commit], weeks: Iterable[IssueSummary]
    ) -> list[BranchLine]:
        """Build the Branches block from the commits and the pull requests the weeks know.

        A commit counts on the first branch it was read from, so a branch that shares its
        history with ``/default`` counts its own commits alone.

        :param issue_key: The Jira issue key.
        :param commits: Every commit of the issue, each on its first branch.
        :param weeks: The weeks in hand, whose cycle rows name pull requests.
        :returns: The lines, sorted by branch name.
        """
        counts: dict[str, int] = {}
        alive: dict[str, bool] = {}
        for commit in commits:
            if commit.branch:
                counts[commit.branch] = counts.get(commit.branch, 0) + 1
                alive[commit.branch] = alive.get(commit.branch, False) or not commit.branch_deleted
        pulls: dict[str, str] = {}
        known = [*weeks, *self.weeks(issue_key)]
        for week in known:
            for note in week.notes:
                if note.kind is NoteKind.CYCLE and note.pull_request_url and note.branch:
                    pulls.setdefault(note.branch, note.pull_request_url)
        lines = [
            BranchLine(
                branch=branch,
                commits=count,
                pull_request_url=pulls.get(branch),
                url=self.branch_url(branch)
                if self.branch_url is not None and alive[branch]
                else "",
                deleted=not alive[branch],
            )
            for branch, count in counts.items()
        ]
        return sorted(lines, key=lambda line: line.branch)

    # --- the paragraphs --------------------------------------------------------------------

    async def _compose(self, summary: IssueSummary, now: dt.datetime) -> IssueSummary:
        """Write or rewrite the paragraph of every day that may still change.

        Today's paragraph is rewritten when its rows changed since it was written. A past
        day's is written once more, on the first publish after the day ended, and marked
        final. A final day is never touched again. A day after today, which a clock skew can
        produce, is treated as today.

        :param summary: The week.
        :param now: The current time.
        :returns: The week with its paragraphs brought up to date.
        """
        zone = summary.zone()
        today = _local_date(now, zone)
        paragraphs = dict(summary.paragraphs)
        for day, notes in summary.days():
            key = day.isoformat()
            current = paragraphs.get(key, DayParagraph())
            if current.final:
                continue
            digest = day_digest(notes)
            closing = day < today
            if not closing and digest == current.of:
                continue
            # A day that is closing is written once more whatever changed, so the final
            # words come from a model that saw the whole day. A day still running is
            # written when its rows changed.
            text = await self._paragraph(summary, day, notes)
            paragraphs[key] = DayParagraph(text=text or current.text, final=closing, of=digest)
        if paragraphs == summary.paragraphs:
            return summary
        return summary.model_copy(update={"paragraphs": paragraphs})

    def _role_for(self, registry: ModelRegistry) -> str:
        """Return the role the paragraph runs as.

        An unconfigured ``summarizer`` falls back to ``actor`` rather than raising. The
        summary is a report on work that already shipped, and a deployment that never heard
        of this feature should still get one.

        :param registry: The role to model mapping.
        :returns: The ``[models]`` key to build the agent from.
        """
        try:
            registry.resolve(self.role)
        except (UnknownRoleError, ValueError) as exc:
            LOGGER.info(
                "no usable model for role %r, so the summary runs as %r: %s",
                self.role,
                ACTOR_ROLE,
                exc,
            )
            return ACTOR_ROLE
        return self.role

    def prompt_for(self, summary: IssueSummary, day: dt.date, notes: list[CycleNote]) -> str:
        """Build the prompt one day's paragraph reads.

        It carries the rows of that day and the issue title, and nothing else. The
        summarizer reaches no repository and runs no tool, so this text is its whole world.

        :param summary: The week.
        :param day: The day.
        :param notes: The rows of that day, in order.
        :returns: The prompt.
        """
        item = self._item(summary.issue_key)
        rows = "\n".join(_prompt_row(note) for note in notes) or "- nothing"
        return render(
            "summary.day",
            issue=summary.issue_key,
            title=item.summary if item is not None else "",
            day=f"{day:%A} {day.day} {day:%B %Y}",
            rows=rows,
        )

    async def _paragraph(self, summary: IssueSummary, day: dt.date, notes: list[CycleNote]) -> str:
        """Ask the model for one day's paragraph, and fall back to nothing.

        :param summary: The week.
        :param day: The day.
        :param notes: The rows of that day.
        :returns: The paragraph, or empty when no model ran or the model failed.
        """
        registry = self.registry
        if registry is None or self.limits is None:
            return ""
        role = self._role_for(registry)
        try:
            agent = build_agent(
                role,
                output_type=CycleSummary,
                instructions=SUMMARIZER_INSTRUCTIONS,
                registry=registry,
                name="summarizer",
            )
            run = await run_agent(
                agent,
                self.prompt_for(summary, day, notes),
                role=role,
                registry=registry,
                usage_limits=self.limits,
            )
        except (AgentBuildError, UnknownRoleError) as exc:
            LOGGER.info("the summarizer could not start, so the day has no paragraph: %s", exc)
            return ""
        except Exception:
            LOGGER.exception("the summarizer failed, so the day has no paragraph")
            return ""
        return run.output.body.strip()

    # --- publishing ------------------------------------------------------------------------

    def _chart(self, summary: IssueSummary) -> bytes | None:
        """Render the Gantt chart for one week.

        :param summary: The week record, with its revision already set.
        :returns: The PNG bytes, or None when the chart could not be drawn.
        """
        try:
            source = gantt_source(summary)
            with tempfile.TemporaryDirectory(prefix="sodbreak-chart-") as scratch:
                out = render_chart(
                    source,
                    Path(scratch) / chart_name(summary),
                    width=CHART_WIDTH,
                )
                return out.read_bytes()
        except (MermaidError, OSError) as exc:
            LOGGER.warning("the summary chart did not render, so the comment goes bare: %s", exc)
            return None

    def _publish(self, summary: IssueSummary) -> IssueSummary:
        """Upload the chart and post or edit the comment.

        The order matters three ways. The upload runs first, so the comment never names a
        file that is not there yet. The removal of the old chart runs last, so a failed
        removal leaves a stale file rather than a broken image. An edit that reports a
        missing comment posts a new one, because a person may have deleted it.

        :param summary: The week record, with its rows and paragraphs in place.
        :returns: The record, with the comment id and the attachment id set.
        """
        if self.client is None:
            return summary
        staged = summary.model_copy(update={"revision": summary.revision + 1})
        png = self._chart(staged)
        name = ""
        attachment = ""
        if png is not None:
            name = chart_name(staged)
            attachment = self.client.attach(staged.issue_key, name, png)
            if not attachment:
                name = ""
        body = comment_body(staged, chart=name)
        comment_id = ""
        if staged.comment_id:
            kept = self.client.edit_comment(staged.issue_key, staged.comment_id, body)
            comment_id = staged.comment_id if kept else ""
        if not comment_id:
            comment_id = self.client.add_comment(staged.issue_key, body)
        if attachment and summary.attachment_id:
            self.client.remove_attachment(summary.attachment_id)
        return staged.model_copy(
            update={
                "comment_id": comment_id or staged.comment_id,
                "attachment_id": attachment or staged.attachment_id,
            }
        )

    async def _flush(
        self, issue_key: str, weeks: set[str], now: dt.datetime
    ) -> dict[str, IssueSummary]:
        """Gather the commits, bring the paragraphs up to date, and post every touched week.

        :param issue_key: The Jira issue key.
        :param weeks: The weeks the caller changed, which post whatever the gather found.
        :param now: The current time.
        :returns: The stored weeks after the post, by week.
        """
        weeks = set(weeks) | self._gather(issue_key, now)
        posted: dict[str, IssueSummary] = {}
        for week in sorted(weeks):
            summary = self.get(issue_key, week)
            if summary is None:
                continue
            summary = await self._compose(summary, now)
            summary = self._publish(summary.model_copy(update={"updated_at": now}))
            self.records.put(self._record(summary))
            posted[week] = summary
        return posted

    # --- the entry points --------------------------------------------------------------------

    async def record(
        self,
        cycle: Cycle,
        work_item: WorkItem,
        plan: Plan | None = None,
        *,
        headline: str = "",
    ) -> IssueSummary | None:
        """Add one successful cycle to its week, and post or edit the comment.

        The record is written before the comment goes out, and written again afterwards.
        That order mirrors :meth:`sodbreak.jira.feedback.FeedbackChannel.ask`. A stored
        week with no comment is a week a later cycle can still publish. A posted comment
        with no record is a comment the next cycle would duplicate.

        :param cycle: The finished cycle. Only ``CycleStatus.DONE`` writes anything.
        :param work_item: The Jira issue the cycle served.
        :param plan: The plan the cycle carried out, when one was stored. Unused since the
            day's paragraph replaced the cycle's; kept so callers need not change.
        :param headline: The commit subject. Empty falls back to the issue title.
        :raises ZoneInfoNotFoundError: The configured zone is not an IANA zone.
        :returns: The stored week, or None when nothing was written.
        """
        del plan
        if not self.enabled or cycle.status is not CycleStatus.DONE:
            return None
        now = self.clock()
        moment = cycle.finished_at or cycle.created_at or now
        summary = self._week_for(work_item.key, moment, now)
        if summary.holds(cycle.id):
            return summary
        line = headline or work_item.summary or cycle.id
        usage = cycle.usage()
        note = CycleNote(
            cycle_id=cycle.id,
            finished_at=moment,
            headline=line,
            pull_request_url=cycle.pull_request_url,
            stage_bars=_bars(cycle),
            usd=usage.usd,
            tokens=usage.total_tokens,
            branch=cycle.branch or work_item.branch or "",
        )
        # The work item is the authority on the running total, because it carries every
        # cycle id across every week. A stale item would undercount, so the week it holds
        # is the floor. Only delivered cycles count, so a failed row does not inflate it.
        cycles = max(len(work_item.cycle_ids), len(summary.cycle_notes()) + 1)
        summary = self._store_row(summary, note, now, issue_cycles=cycles)
        posted = await self._flush(work_item.key, {summary.week}, now)
        return posted.get(summary.week, summary)

    async def note(self, issue_key: str, note: CycleNote) -> IssueSummary | None:
        """Add one row that is not a delivered cycle to its week, and post or edit the comment.

        A failed cycle, a rejection, an ask, and a rebase all arrive here. The week is the
        one the row's moment falls in, the same way :meth:`record` picks it, and a row the
        week already holds is skipped, so a replay doubles nothing.

        :param issue_key: The Jira issue key.
        :param note: The row, with its kind set to something other than a cycle.
        :raises ZoneInfoNotFoundError: The configured zone is not an IANA zone.
        :returns: The stored week, or None when the channel is off.
        """
        if not self.enabled:
            return None
        now = self.clock()
        summary = self._week_for(issue_key, note.finished_at, now)
        if not summary.holds(note.cycle_id, kind=note.kind, sha=note.sha):
            summary = self._store_row(summary, note, now, issue_cycles=summary.issue_cycles)
        posted = await self._flush(issue_key, {summary.week}, now)
        return posted.get(summary.week, summary)

    async def republish(self, issue_key: str, week: str) -> IssueSummary | None:
        """Post or edit the comment for one stored week again.

        A person asks for this from the work page. Two reasons exist. Jira was down when a
        row landed, so the record holds rows the comment does not show. Or the week is
        still running and somebody wants the comment now rather than at the next cycle.
        The commits are gathered first, so a push nobody told sodbreak about lands too. A
        closed day keeps its paragraph.

        This ignores ``enabled``, because a person asked. A channel with no client writes
        the record again and posts nothing, which is what a dry run wants.

        :param issue_key: The Jira issue key.
        :param week: The ISO week, such as ``2026-W52``.
        :returns: The stored week after the post, or ``None`` when the store holds no
            such week, so there is nothing to say.
        """
        now = self.clock()
        posted = await self._flush(issue_key, {week}, now)
        return posted.get(week)

    async def sweep(self, items: Iterable[WorkItem]) -> SweepReport:
        """Read origin for every issue, post what moved, and close yesterday's paragraphs.

        One ``ls-remote`` lists every work branch and what it points at. An issue whose tips
        differ from the ones stored on its item has its commits gathered and its weeks
        posted, and the tips are written back. Then every week of the current or the
        previous ISO week with an open paragraph on a past day is posted once more, so a
        day closes even when nothing else happened to the issue.

        :param items: The work items to consider.
        :returns: What the sweep did.
        """
        report = SweepReport()
        if not self.enabled:
            return report
        now = self.clock()
        tips: dict[str, str] = {}
        if self.tips_for is not None:
            try:
                tips = self.tips_for()
            except Exception as exc:
                report.errors.append(f"origin could not be listed: {exc}")
                LOGGER.warning("the summary sweep could not list origin: %s", exc)
        by_issue: dict[str, dict[str, str]] = {}
        for branch, sha in tips.items():
            key = issue_key_of_branch(branch, self.branch_prefix)
            if key is not None:
                by_issue.setdefault(key, {})[branch] = sha
        this_week = week_of(now, self.timezone)
        last_week = week_of(now - dt.timedelta(days=7), self.timezone)
        today = _local_date(now, ZoneInfo(self.timezone))
        for item in items:
            mine = by_issue.get(item.key.upper(), {})
            try:
                if self.tips_for is not None and mine != item.branch_tips:
                    await self._flush(item.key, set(), now)
                    record_branch_tips(self.records, item.key, mine)
                    report.gathered.append(item.key)
                for summary in self.weeks(item.key):
                    if summary.week not in (this_week, last_week):
                        continue
                    if not _has_open_past_day(summary, today):
                        continue
                    composed = await self._compose(summary, now)
                    composed = self._publish(composed.model_copy(update={"updated_at": now}))
                    self.records.put(self._record(composed))
                    report.closed.append((item.key, summary.week))
            except Exception as exc:
                report.errors.append(f"{item.key}: {type(exc).__name__}: {exc}")
                LOGGER.exception("the summary sweep failed for %s", item.key)
        return report


def _has_open_past_day(summary: IssueSummary, today: dt.date) -> bool:
    """Report whether a week holds a day before today whose paragraph is not final.

    :param summary: The week.
    :param today: The local date now.
    :returns: True when a closing publish is due.
    """
    return any(day < today and not summary.paragraph_for(day).final for day, _ in summary.days())


def _prompt_row(note: CycleNote) -> str:
    """Render one row for the day paragraph's prompt.

    :param note: The row.
    :returns: One line, starting with a dash.
    """
    kind = note.kind
    if kind is NoteKind.CYCLE:
        line = f"- sodbreak cycle delivered: {note.headline}"
        if note.pull_request_url:
            line += f" (pull request {note.pull_request_url})"
        return line
    if kind is NoteKind.FAILED:
        return f"- sodbreak cycle failed: {note.headline}. Reason: {note.reason}"
    if kind is NoteKind.REJECTED:
        return f"- {note.author or 'a person'} rejected the work: {note.reason or note.headline}"
    if kind is NoteKind.ASK:
        who = note.author or "a person"
        return f"- {who} asked for a {note.ask_kind or 'turn'}: {note.headline}"
    if kind is NoteKind.COMMIT:
        who = "sodbreak" if note.own else (note.author or "a person")
        where = f" on {note.branch}" if note.branch else ""
        return f"- commit {note.sha[:7]} by {who}{where}: {note.headline}"
    return f"- sodbreak rebased the branch: {note.headline}"


# --- the rows the worker writes -----------------------------------------------------------------


def commit_note(commit: Commit, *, own_email: str) -> CycleNote:
    """Build the row one commit adds to its week.

    :param commit: The commit, with its author date and the branch it was read from.
    :param own_email: ``forge.committer_email``, which marks sodbreak's own commits.
    :returns: The row, at the moment the author made the commit.
    """
    moment = commit.authored_at or _now()
    return CycleNote(
        cycle_id=commit.branch or commit.sha[:7],
        kind=NoteKind.COMMIT,
        finished_at=moment,
        headline=commit.subject,
        sha=commit.sha,
        author=commit.author,
        email=commit.email,
        own=bool(commit.email) and commit.email.casefold() == own_email.casefold(),
        branch=commit.branch,
    )


def failed_note(cycle: Cycle, *, headline: str = "") -> CycleNote:
    """Build the row one failed cycle adds to its week.

    The reason is the error of the stage that failed, which the stage record already holds
    in one line. The bars are the stages that ran, so the chart shows where the cycle
    stopped.

    :param cycle: The failed cycle.
    :param headline: The one line, or empty for the cycle id.
    :returns: The row.
    """
    failed = next(
        (record for record in cycle.stages if record.status.value == "failed" and record.error),
        None,
    )
    reason = failed.error if failed is not None and failed.error else "the cycle failed"
    usage = cycle.usage()
    return CycleNote(
        cycle_id=cycle.id,
        kind=NoteKind.FAILED,
        finished_at=cycle.finished_at or cycle.created_at or _now(),
        headline=headline or cycle.id,
        stage_bars=_bars(cycle),
        usd=usage.usd,
        tokens=usage.total_tokens,
        reason=reason,
        branch=cycle.branch or "",
    )


def rejected_note(cycle_id: str, *, by: str, at: dt.datetime, note: str) -> CycleNote:
    """Build the row one rejection adds to its week.

    :param cycle_id: The cycle a person rejected.
    :param by: Who rejected it.
    :param at: When.
    :param note: What they wrote. The first line is the reason the comment shows.
    :returns: The row.
    """
    first = note.strip().splitlines()[0] if note.strip() else ""
    return CycleNote(
        cycle_id=cycle_id,
        kind=NoteKind.REJECTED,
        finished_at=at,
        headline=f"cycle {cycle_id} was sent back",
        author=by,
        reason=first,
    )


def ask_note(
    cycle_id: str,
    *,
    kind: str,
    by: str,
    started: dt.datetime,
    finished: dt.datetime,
    headline: str,
    reason: str = "",
    usd: float = 0.0,
) -> CycleNote:
    """Build the row one ask adds to its week, with one bar from its start to its end.

    :param cycle_id: The cycle the ask was made of.
    :param kind: What was asked for, as the ask kind value.
    :param by: Who asked.
    :param started: When the worker started it.
    :param finished: When it ended.
    :param headline: The one line, such as what the ask concluded.
    :param reason: Why it failed, when it did.
    :param usd: What it spent.
    :returns: The row.
    """
    minutes = max(0, round((finished - started).total_seconds() / 60))
    return CycleNote(
        cycle_id=cycle_id,
        kind=NoteKind.ASK,
        finished_at=finished,
        headline=headline,
        stage_bars=[StageBar(stage=f"ask-{kind}", started_at=started, minutes=minutes)],
        usd=usd,
        author=by,
        ask_kind=kind,
        reason=reason,
    )


def rebase_note(
    cycle_id: str,
    *,
    at: dt.datetime,
    headline: str,
    reason: str = "",
    usd: float = 0.0,
) -> CycleNote:
    """Build the row one rebase adds to its week.

    The commits a person pushed that the rebase carried along are not rows of the rebase.
    The gather that runs on every publish reads them off origin at the moment their author
    made them, which is where the week wants them.

    :param cycle_id: The cycle that was rebased.
    :param at: When the rebase finished.
    :param headline: The one line, from the run's summary.
    :param reason: Why the rebase was abandoned, when it was.
    :param usd: What the conflict rounds spent.
    :returns: The row.
    """
    return CycleNote(
        cycle_id=cycle_id,
        kind=NoteKind.REBASE,
        finished_at=at,
        headline=headline,
        usd=usd,
        reason=reason,
    )
