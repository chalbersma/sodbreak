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
from sodbreak.models.work import CycleNote, IssueSummary, StageBar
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
    "chart_name",
    "comment_body",
    "gantt_source",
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
    cycles = sum(len(notes) for _, notes in days)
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
            lines.append(f"* {note.headline or note.cycle_id}")
            if note.body:
                lines.append(f"** {note.body}")
            if note.pull_request_url:
                lines.append(f"** [Pull request|{note.pull_request_url}]")
    lines += [
        "",
        "----",
        f"Written by sodbreak. It edits this comment on each cycle in week {summary.week}.",
        f"Days read in {summary.timezone}.",
    ]
    return "\n".join(lines)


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
            short = note.cycle_id[-4:]
            for bar in note.stage_bars:
                started = bar.started_at
                if started.tzinfo is None:
                    started = started.replace(tzinfo=dt.UTC)
                local = started.astimezone(zone)
                # The date is the constant. The day this bar belongs to is the section
                # above it, and a bar that runs past midnight rolls onto the next
                # reference day on its own.
                stamp = f"{CHART_DATE} {local:%H:%M}"
                minutes = max(bar.minutes, MIN_BAR_MINUTES)
                lines.append(f"    {bar.stage} {short} :{stamp}, {minutes}m")
    return "\n".join(lines) + "\n"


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
        # is the floor.
        cycles = max(len(work_item.cycle_ids), len(summary.notes) + 1)
        summary = summary.model_copy(
            update={
                "notes": [*summary.notes, note],
                "issue_cycles": cycles,
                "updated_at": now,
            }
        )
        self.records.put(self._record(summary))
        summary = self._publish(summary)
        self.records.put(self._record(summary))
        return summary
