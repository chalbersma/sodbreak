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

**A model writes one paragraph, once.** The paragraph is stored and never rewritten, so a
cycle on Friday does not pay a model to restate Monday's work. sodbreak then assembles the
whole comment from the stored paragraphs, which makes :func:`comment_body` a pure function
of the record. A test reads it with no Jira and no model.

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
import logging
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from sodbreak.act.protocol import ACTOR_ROLE
from sodbreak.config import DEFAULT_TIMEZONE
from sodbreak.llm.agents import AgentBuildError, build_agent, run_agent
from sodbreak.llm.registry import UnknownRoleError
from sodbreak.loop.budget import summary_limits
from sodbreak.mermaid import MermaidError, render
from sodbreak.models.cycle import CycleStatus
from sodbreak.models.work import CycleNote, IssueSummary, NoteKind, StageBar
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import summary_key, summary_prefix, work_key

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from pydantic_ai.usage import UsageLimits

    from sodbreak.config import Settings
    from sodbreak.jira.client import JiraClient
    from sodbreak.llm.registry import ModelRegistry
    from sodbreak.models.cycle import Cycle
    from sodbreak.models.plan import Plan
    from sodbreak.models.work import WorkItem
    from sodbreak.storage.base import RecordStore

__all__ = [
    "CHART_DATE",
    "CHART_WIDTH",
    "MAX_BODY",
    "MIN_BAR_MINUTES",
    "SUMMARIZER_INSTRUCTIONS",
    "SUMMARIZER_ROLE",
    "CycleSummary",
    "SummaryChannel",
    "ask_note",
    "chart_name",
    "comment_body",
    "failed_note",
    "gantt_source",
    "rebase_notes",
    "rejected_note",
    "summary_marker",
    "week_of",
]

LOGGER = logging.getLogger(__name__)

#: The ``[models]`` key the paragraph runs on. An absent key falls back to ``actor``.
SUMMARIZER_ROLE = "summarizer"

#: How many characters the paragraph may hold. The persona asks for under 80 words, and
#: this is the ceiling that makes a model which ignores that still fit in a comment.
MAX_BODY = 600

#: The shortest bar the chart draws, in minutes. Mermaid draws nothing from no duration, so
#: a stage that rounded to zero minutes needs a floor. Five minutes is a mark a reader can
#: see on a working day, rather than one that is technically correct and invisible.
MIN_BAR_MINUTES = 5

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

They read the board, not the code. Tell them what changed and what it means for the ticket.

Rules:
1. Write one paragraph. Stay under 80 words.
2. Report only what the input states. Invent nothing. Name no file the input does not name.
3. Write active voice and plain words. Use no marketing adjective.
4. Do not repeat the commit subject word for word. Say what it leaves out.
5. Do not greet, do not sign off, and do not offer to help.
""".strip()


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


def chart_name(summary: IssueSummary) -> str:
    """Return the file name the chart goes up under.

    The revision is in the name because Jira keeps two attachments of the same name, and
    the comment has to embed exactly one of them.

    :param summary: The week record, with its revision already set.
    :returns: The file name.
    """
    return f"sodbreak-{summary.issue_key}-{summary.week}-{summary.revision}.png"


def _plural(count: int, word: str) -> str:
    """Return a count and its noun, with the noun pluralised.

    :param count: How many.
    :param word: The singular noun.
    :returns: The phrase, such as ``3 cycles``.
    """
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def comment_body(summary: IssueSummary, *, chart: str = "") -> str:
    """Render the wiki markup comment that carries one week of work.

    This reads the record alone. Nothing here calls Jira, calls a model, or reads a cycle,
    which is what makes the comment reproducible from storage.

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
    lines = [
        summary_marker(summary.issue_key, summary.week),
        "",
        f"h3. sodbreak worked on {summary.issue_key} this week",
        "",
        f"Week {summary.week}. {_plural(cycles, 'cycle')} this week, "
        f"{summary.issue_cycles} on this issue to date.",
    ]
    if chart:
        lines += ["", f"!{chart}|thumbnail!"]
    for day, notes in days:
        lines += ["", f"h4. {day:%A} {day.day} {day:%B}", ""]
        for note in notes:
            lines += _note_lines(note)
    lines += [
        "",
        "----",
        f"Written by sodbreak. It edits this comment on each cycle in week {summary.week}.",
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
    if kind is NoteKind.FOREIGN_COMMIT:
        who = f" by {note.author}" if note.author else ""
        return [f"* (commit {note.sha[:7]}{who}) {note.headline}"]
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
    if kind is NoteKind.FOREIGN_COMMIT:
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
    moment. A foreign commit and a rebase draw as a milestone at their moment, labelled by
    the seven character sha or the word.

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
    for day, notes in summary.days():
        lines.append(f"    section {day:%a} {day.day}")
        for note in notes:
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
    short = note.cycle_id[-4:]
    kind = note.kind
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
    to restate the stage list, which the chart already draws.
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
class SummaryChannel:
    """Write one executive summary comment per ISO week of delivered work.

    The record store is the required part. Every other collaborator is optional, and each
    absent one degrades the result rather than stopping it. No registry means the comment
    carries the commit subject alone. No client means the record is written and nothing is
    posted, which is what a test and a dry run want.

    :ivar records: The record store that holds the week.
    :ivar client: The Jira client, or ``None`` for a process that cannot reach Jira.
    :ivar registry: The role to model mapping, or ``None`` to skip the model call.
    :ivar role: The ``[models]`` key the paragraph runs on.
    :ivar enabled: Write a summary at all. ``jira.comment_summary`` sets it.
    :ivar timezone: The IANA zone that names the week and the day.
    :ivar limits: The ceiling on one paragraph. ``None`` skips the model call, which is how
        ``budget.summary_run_usd = 0.0`` turns it off.
    """

    records: RecordStore
    client: JiraClient | None = None
    registry: ModelRegistry | None = None
    role: str = SUMMARIZER_ROLE
    enabled: bool = True
    timezone: str = DEFAULT_TIMEZONE
    limits: UsageLimits | None = None

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        records: RecordStore,
        client: JiraClient | None = None,
        registry: ModelRegistry | None = None,
        test_models: bool = False,
    ) -> SummaryChannel:
        """Build the channel from the resolved settings.

        :param settings: The resolved settings.
        :param records: The record store.
        :param client: The Jira client. ``None`` builds a channel that never posts.
        :param registry: The role to model mapping. ``None`` skips the model call.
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

    def republish(self, issue_key: str, week: str) -> IssueSummary | None:
        """Post or edit the comment for one stored week again, adding nothing to it.

        A person asks for this from the work page. Two reasons exist. Jira was down when a
        row landed, so the record holds rows the comment does not show. Or the week is
        still running and somebody wants the comment now rather than at the next cycle.
        Either way the record is the truth and the comment is rebuilt from it, with the
        revision stepped so the chart file gets a new name.

        This ignores ``enabled``, because a person asked. A channel with no client writes
        the record again and posts nothing, which is what a dry run wants.

        :param issue_key: The Jira issue key.
        :param week: The ISO week, such as ``2026-W52``.
        :returns: The stored week after the post, or ``None`` when the store holds no
            such week, so there is nothing to say.
        """
        summary = self.get(issue_key, week)
        if summary is None:
            return None
        summary = self._publish(summary.model_copy(update={"updated_at": _now()}))
        self.records.put(self._record(summary))
        return summary

    # --- the model call ------------------------------------------------------------------

    def _role_for(self, registry: ModelRegistry) -> str:
        """Return the role the paragraph runs as.

        An unconfigured ``summarizer`` falls back to ``actor`` rather than raising. The
        summary is a report on work that already shipped, and a deployment that never heard
        of this feature should still get one.

        The registry arrives as an argument rather than off the instance, because the only
        caller already proved there is one.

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

    @staticmethod
    def prompt_for(work_item: WorkItem, cycle: Cycle, plan: Plan | None, headline: str) -> str:
        """Build the prompt one paragraph reads.

        It carries what the cycle already wrote and nothing else. The summarizer reaches no
        repository and runs no tool, so this text is its whole world.

        :param work_item: The Jira issue the cycle served.
        :param cycle: The finished cycle.
        :param plan: The plan the cycle carried out, when one was stored.
        :param headline: The commit subject.
        :returns: The prompt.
        """
        lines = [
            f"Issue: {work_item.key}",
            f"Title: {work_item.summary}",
            f"Commit subject: {headline}",
        ]
        if plan is not None and plan.rationale:
            lines += ["", f"Why this plan: {plan.rationale}"]
        if plan is not None and plan.steps:
            lines += ["", "Steps the agent carried out:"]
            lines += [f"- {step.intent}" for step in plan.steps]
        lines += ["", "Stages:"]
        for record in cycle.stages:
            elapsed = record.elapsed_seconds()
            took = "unfinished" if elapsed is None else f"{round(elapsed / 60)} minutes"
            lines.append(f"- {record.stage}: {record.status}, {took}")
        if cycle.pull_request_url:
            lines += ["", f"Pull request: {cycle.pull_request_url}"]
        return "\n".join(lines)

    async def _paragraph(self, prompt: str, *, headline: str) -> str:
        """Ask the model for one paragraph, and fall back to the headline.

        :param prompt: What :meth:`prompt_for` built.
        :param headline: The commit subject, which carries the day when no model answers.
        :returns: The paragraph.
        """
        registry = self.registry
        if registry is None or self.limits is None:
            return headline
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
                prompt,
                role=role,
                registry=registry,
                usage_limits=self.limits,
            )
        except (AgentBuildError, UnknownRoleError) as exc:
            LOGGER.info("the summarizer could not start, so the headline carries it: %s", exc)
            return headline
        except Exception:
            LOGGER.exception("the summarizer failed, so the headline carries it")
            return headline
        return run.output.body.strip() or headline

    # --- publishing ------------------------------------------------------------------------

    def _chart(self, summary: IssueSummary) -> bytes | None:
        """Render the Gantt chart for one week.

        :param summary: The week record, with its revision already set.
        :returns: The PNG bytes, or None when the chart could not be drawn.
        """
        try:
            source = gantt_source(summary)
            with tempfile.TemporaryDirectory(prefix="sodbreak-chart-") as scratch:
                out = render(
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

        :param summary: The week record, with the new note already appended.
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

    # --- the entry point ---------------------------------------------------------------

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
        :param plan: The plan the cycle carried out, when one was stored.
        :param headline: The commit subject. Empty falls back to the issue title.
        :raises ZoneInfoNotFoundError: The configured zone is not an IANA zone.
        :returns: The stored week, or None when nothing was written.
        """
        if not self.enabled or cycle.status is not CycleStatus.DONE:
            return None
        now = _now()
        moment = cycle.finished_at or cycle.created_at or now
        week = week_of(moment, self.timezone)
        summary = self.get(work_item.key, week) or IssueSummary(
            issue_key=work_item.key,
            week=week,
            timezone=self.timezone,
            created_at=now,
        )
        if summary.holds(cycle.id):
            return summary
        line = headline or work_item.summary or cycle.id
        body = await self._paragraph(self.prompt_for(work_item, cycle, plan, line), headline=line)
        usage = cycle.usage()
        note = CycleNote(
            cycle_id=cycle.id,
            finished_at=moment,
            headline=line,
            body=body,
            pull_request_url=cycle.pull_request_url,
            stage_bars=_bars(cycle),
            usd=usage.usd,
            tokens=usage.total_tokens,
        )
        # The work item is the authority on the running total, because it carries every
        # cycle id across every week. A stale item would undercount, so the week it holds
        # is the floor. Only delivered cycles count, so a failed row does not inflate it.
        cycles = max(len(work_item.cycle_ids), len(summary.cycle_notes()) + 1)
        return self._append(summary, note, now, issue_cycles=cycles)

    def note(self, issue_key: str, note: CycleNote) -> IssueSummary | None:
        """Add one row that is not a delivered cycle to its week, and post or edit the comment.

        A failed cycle, a rejection, an ask, a foreign commit, and a rebase all arrive here.
        No model runs, because each row already has its one line. The week is the one the
        row's moment falls in, the same way :meth:`record` picks it, and a row the week
        already holds is skipped, so a replay doubles nothing.

        :param issue_key: The Jira issue key.
        :param note: The row, with its kind set to something other than a cycle.
        :raises ZoneInfoNotFoundError: The configured zone is not an IANA zone.
        :returns: The stored week, or None when the channel is off.
        """
        if not self.enabled:
            return None
        now = _now()
        week = week_of(note.finished_at, self.timezone)
        summary = self.get(issue_key, week) or IssueSummary(
            issue_key=issue_key,
            week=week,
            timezone=self.timezone,
            created_at=now,
        )
        if summary.holds(note.cycle_id, kind=note.kind, sha=note.sha):
            return summary
        return self._append(summary, note, now, issue_cycles=summary.issue_cycles)

    def _append(
        self,
        summary: IssueSummary,
        note: CycleNote,
        now: dt.datetime,
        *,
        issue_cycles: int,
    ) -> IssueSummary:
        """Add one row to a week, store it, publish it, and store the published form.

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
        summary = self._publish(summary)
        self.records.put(self._record(summary))
        return summary


# --- the rows the worker writes -----------------------------------------------------------------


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


def rebase_notes(
    cycle_id: str,
    *,
    at: dt.datetime,
    headline: str,
    foreign: list[tuple[str, str, str]],
    reason: str = "",
    usd: float = 0.0,
) -> list[CycleNote]:
    """Build the rows one rebase adds to its week.

    One ``rebase`` row says what happened, and one ``foreign_commit`` row per commit a
    person pushed by hand says that their work rode along. Each foreign commit row carries
    the sha and the author, and the chart draws it as a milestone.

    :param cycle_id: The cycle that was rebased.
    :param at: When the rebase finished.
    :param headline: The one line, from the run's summary.
    :param foreign: ``(sha, author, subject)`` per commit a person pushed by hand.
    :param reason: Why the rebase was abandoned, when it was.
    :param usd: What the conflict rounds spent.
    :returns: The rows, the rebase row first.
    """
    rows = [
        CycleNote(
            cycle_id=cycle_id,
            kind=NoteKind.REBASE,
            finished_at=at,
            headline=headline,
            usd=usd,
            reason=reason,
        )
    ]
    rows += [
        CycleNote(
            cycle_id=cycle_id,
            kind=NoteKind.FOREIGN_COMMIT,
            finished_at=at,
            headline=subject,
            sha=sha,
            author=author,
        )
        for sha, author, subject in foreign
    ]
    return rows
