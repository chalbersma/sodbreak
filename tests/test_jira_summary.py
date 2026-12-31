"""Tests for the weekly executive summary comment.

Three properties carry most of this file.

The comment is a pure function of the record. :func:`comment_body` and :func:`gantt_source`
read one :class:`~sodbreak.models.work.IssueSummary` and nothing else, so most tests here
build that record by hand and assert on text. No Jira and no model takes part.

The zone decides the day. Every stored time is UTC. The display zone names the week and the
day heading, so a cycle near midnight lands differently under ``America/Los_Angeles`` than
under ``UTC``. Several tests pin that difference, because a bug there files work under the
wrong date and nothing else would notice.

Nothing here may fail a cycle. The work already shipped by the time a summary runs, so the
failure tests assert that a raising model, a raising Jira, and a failing render each leave
the caller with a result.

:class:`~test_jira_client.FakeApi` arrives from the client tests, as it does in
``test_jira_queue``. ``tests`` holds no ``__init__.py``, so pytest puts the directory on the
path and the module imports as a top level name.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import UsageLimits

from sodbreak.config import DEFAULT_TIMEZONE, load_settings
from sodbreak.jira.client import JiraClient, JiraError, JiraNotFoundError
from sodbreak.jira.summary import (
    CHART_DATE,
    CHART_WIDTH,
    MIN_BAR_MINUTES,
    SUMMARIZER_ROLE,
    CycleSummary,
    SummaryChannel,
    ask_note,
    chart_name,
    comment_body,
    failed_note,
    gantt_source,
    rebase_notes,
    rejected_note,
    summary_marker,
    week_of,
)
from sodbreak.llm.agents import AgentBuildError
from sodbreak.llm.registry import ModelRegistry
from sodbreak.mermaid import MermaidError, render
from sodbreak.models.cycle import STAGE_ORDER, Cycle, CycleStatus, StageRecord, StageStatus
from sodbreak.models.plan import Plan, PlanStep
from sodbreak.models.usage import Usage
from sodbreak.models.work import CycleNote, IssueSummary, NoteKind, StageBar, WorkItem
from sodbreak.storage.keys import summary_key
from sodbreak.storage.memory import MemoryRecordStore
from test_jira_client import FakeApi, an_issue

if TYPE_CHECKING:
    from pathlib import Path

    from sodbreak.config import Settings

#: A Monday morning in Los Angeles, which is still Monday in UTC.
MONDAY = dt.datetime(2026, 12, 21, 17, 30, tzinfo=dt.UTC)

#: The ISO week every fixture below belongs to.
WEEK = "2026-W52"

PACIFIC = "America/Los_Angeles"

#: A request only ceiling, which is what a test model may carry. pydantic-ai holds no price
#: for ``TestModel``, so a cost limit it cannot enforce warns on every call.
LIMITS = UsageLimits(request_limit=4)


# --- builders ---------------------------------------------------------------------------


def a_note(
    cycle_id: str = "cy-0001",
    *,
    finished_at: dt.datetime = MONDAY,
    headline: str = "feat(docs): tidy the page",
    body: str = "The agent rewrote the page and the build now passes.",
    url: str | None = None,
    minutes: tuple[int, ...] = (4, 11, 94, 0),
) -> CycleNote:
    """Build one cycle note with a bar per stage.

    :param cycle_id: The cycle this note reports.
    :param finished_at: When the cycle finished, in UTC.
    :param headline: The commit subject.
    :param body: The paragraph.
    :param url: The pull request, when the cycle opened one.
    :param minutes: How long each of the four stages ran.
    :returns: The note.
    """
    start = finished_at - dt.timedelta(minutes=sum(minutes))
    bars: list[StageBar] = []
    for stage, length in zip(("improve", "plan", "act", "observe"), minutes, strict=True):
        bars.append(StageBar(stage=stage, started_at=start, minutes=length))
        start += dt.timedelta(minutes=length)
    return CycleNote(
        cycle_id=cycle_id,
        finished_at=finished_at,
        headline=headline,
        body=body,
        pull_request_url=url,
        stage_bars=bars,
        usd=1.25,
        tokens=840000,
    )


def a_summary(*notes: CycleNote, timezone: str = PACIFIC, **fields: Any) -> IssueSummary:
    """Build one week record around the given notes.

    :param notes: The notes the week holds.
    :param timezone: The zone that names the day.
    :param fields: Anything else to override.
    :returns: The record.
    """
    return IssueSummary(
        issue_key=fields.pop("issue_key", "SOD-412"),
        week=fields.pop("week", WEEK),
        timezone=timezone,
        notes=list(notes or [a_note()]),
        issue_cycles=fields.pop("issue_cycles", 7),
        **fields,
    )


def a_cycle(
    cycle_id: str = "cy-0001",
    *,
    finished_at: dt.datetime = MONDAY,
    status: CycleStatus = CycleStatus.DONE,
    url: str | None = None,
    stages: bool = True,
) -> Cycle:
    """Build one finished cycle with four stage records.

    :param cycle_id: The cycle id.
    :param finished_at: When the cycle finished.
    :param status: How the cycle ended.
    :param url: The pull request the cycle opened.
    :param stages: Write the four stage records. ``False`` leaves the cycle bare, which is
        what a cycle that failed before its first stage looks like.
    :returns: The cycle.
    """
    records: list[StageRecord] = []
    if stages:
        start = finished_at - dt.timedelta(minutes=109)
        for index, (stage, length) in enumerate(
            zip(STAGE_ORDER, (4, 11, 94, 0), strict=True),
        ):
            records.append(
                StageRecord(
                    cycle_id=cycle_id,
                    index=index,
                    stage=stage,
                    status=StageStatus.DONE,
                    started_at=start,
                    finished_at=start + dt.timedelta(minutes=length),
                    usage=Usage(requests=2, input_tokens=1000, output_tokens=200, usd=0.25),
                )
            )
            start += dt.timedelta(minutes=length)
    return Cycle(
        id=cycle_id,
        project_id="sodbreak",
        maturity=1,
        status=status,
        work_item_key="SOD-412",
        stages=records,
        pull_request_url=url,
        created_at=finished_at - dt.timedelta(minutes=109),
        finished_at=finished_at,
    )


def a_plan(cycle_id: str = "cy-0001") -> Plan:
    """Build one plan with a rationale and two steps.

    :param cycle_id: The cycle the plan belongs to.
    :returns: The plan.
    """
    return Plan(
        cycle_id=cycle_id,
        steps=[
            PlanStep(id="step-1", intent="Rewrite the configuration page"),
            PlanStep(id="step-2", intent="Add the missing example"),
        ],
        rationale="The page documents three settings that no longer exist.",
    )


def _body(api: FakeApi, issue_key: str = "SOD-412") -> str:
    """Return the text of the one comment the fake holds.

    :param api: The fake API.
    :param issue_key: The issue the comment sits on.
    :raises AssertionError: The issue carries no comment, or more than one.
    :returns: The comment text, as the comment stands now. An edit replaces it in place, so
        this reads the latest version rather than the first.
    """
    held = api.comments.get(issue_key, [])
    assert len(held) == 1, f"expected one comment on {issue_key}, found {len(held)}"
    return str(held[0]["body"])


def an_item(*cycle_ids: str) -> WorkItem:
    """Build the work item the cycles ran for.

    :param cycle_ids: Every cycle that has run on the issue.
    :returns: The item.
    """
    return WorkItem(
        key="SOD-412",
        summary="Document the summary comment",
        description="The configuration page is out of date.",
        cycle_ids=list(cycle_ids),
    )


# --- fixtures ---------------------------------------------------------------------------


@pytest.fixture
def records() -> MemoryRecordStore:
    """Build an empty record store.

    :returns: The store.
    """
    return MemoryRecordStore()


@pytest.fixture
def api() -> FakeApi:
    """Build a Jira API fake.

    :returns: The fake.
    """
    return FakeApi([{"issues": [an_issue("SOD-412")], "total": 1}])


@pytest.fixture
def client(api: FakeApi) -> JiraClient:
    """Build a Jira client over the fake API.

    :param api: The fake API.
    :returns: The client.
    """
    return JiraClient(url="https://jira.example.invalid", api=api, _epic="SOD-1")


@pytest.fixture
def registry() -> ModelRegistry:
    """Build a registry that answers the summarizer role with a fixed paragraph.

    :returns: The registry. No key and no network are needed.
    """
    scripted = TestModel(custom_output_args={"body": "The agent rewrote the page."})
    return ModelRegistry(test_models={SUMMARIZER_ROLE: scripted})


@pytest.fixture
def settings(no_config_file: Path) -> Settings:
    """Load the defaults with no configuration file present.

    :param no_config_file: The temporary working directory.
    :returns: The resolved settings.
    """
    return load_settings(None)


@pytest.fixture
def channel(
    records: MemoryRecordStore, client: JiraClient, registry: ModelRegistry
) -> SummaryChannel:
    """Build a channel that posts to the fake Jira and runs the scripted model.

    :param records: The record store.
    :param client: The Jira client.
    :param registry: The role to model mapping.
    :returns: The channel.
    """
    return SummaryChannel(
        records=records,
        client=client,
        registry=registry,
        timezone=PACIFIC,
        limits=None,
    )


# --- the week key -------------------------------------------------------------------------


class TestTheWeekKey:
    """One comment covers one ISO week, so the key decides which comment a cycle joins."""

    def test_it_reads_the_year_and_the_week(self) -> None:
        assert week_of(MONDAY, "UTC") == "2026-W52"

    def test_a_single_digit_week_is_padded(self) -> None:
        """An unpadded week would sort 2027-W9 after 2027-W10."""
        assert week_of(dt.datetime(2027, 3, 1, 12, 0, tzinfo=dt.UTC), "UTC") == "2027-W09"

    def test_a_naive_moment_reads_as_utc(self) -> None:
        naive = dt.datetime(2026, 12, 21, 17, 30)  # the case under test
        assert week_of(naive, "UTC") == week_of(MONDAY, "UTC")

    def test_the_zone_moves_a_cycle_across_the_sunday_boundary(self) -> None:
        """17:00 Sunday Pacific is already Monday in UTC, and the two name different weeks."""
        sunday = dt.datetime(2026, 12, 28, 1, 0, tzinfo=dt.UTC)
        assert week_of(sunday, "UTC") == "2026-W53"
        assert week_of(sunday, PACIFIC) == "2026-W52"

    def test_two_cycles_either_side_of_the_boundary_land_in_two_weeks(self) -> None:
        before = dt.datetime(2026, 12, 27, 19, 0, tzinfo=dt.UTC)
        after = dt.datetime(2026, 12, 28, 19, 0, tzinfo=dt.UTC)
        assert week_of(before, PACIFIC) != week_of(after, PACIFIC)


class TestTheMarker:
    """The marker is how a reader recognises a sodbreak comment."""

    def test_it_names_the_issue_and_the_week(self) -> None:
        assert summary_marker("SOD-412", WEEK) == "[sodbreak:summary:SOD-412:2026-W52]"

    def test_two_weeks_carry_two_markers(self) -> None:
        assert summary_marker("SOD-1", "2026-W01") != summary_marker("SOD-1", "2026-W02")


class TestTheChartName:
    """Jira keeps two attachments of one name, so the comment has to name exactly one."""

    def test_it_carries_the_revision(self) -> None:
        found = chart_name(a_summary(revision=3))
        assert found == "sodbreak-SOD-412-2026-W52-3.png"

    def test_a_new_revision_gets_a_new_name(self) -> None:
        assert chart_name(a_summary(revision=1)) != chart_name(a_summary(revision=2))


# --- grouping by day -----------------------------------------------------------------------


class TestGroupingByDay:
    """The body and the chart both read one method, so the two cannot disagree."""

    def test_one_cycle_makes_one_day(self) -> None:
        assert len(a_summary().days()) == 1

    def test_two_cycles_on_one_day_share_an_entry(self) -> None:
        second = a_note("cy-0002", finished_at=MONDAY + dt.timedelta(hours=2))
        days = a_summary(a_note(), second).days()
        assert len(days) == 1
        assert len(days[0][1]) == 2

    def test_the_days_run_oldest_first(self) -> None:
        later = a_note("cy-0002", finished_at=MONDAY + dt.timedelta(days=1))
        days = a_summary(later, a_note()).days()
        assert [day.isoformat() for day, _ in days] == ["2026-12-21", "2026-12-22"]

    def test_the_notes_inside_one_day_run_oldest_first(self) -> None:
        late = a_note("cy-late", finished_at=MONDAY + dt.timedelta(hours=3))
        early = a_note("cy-early", finished_at=MONDAY)
        days = a_summary(late, early).days()
        assert [note.cycle_id for note in days[0][1]] == ["cy-early", "cy-late"]

    def test_the_zone_names_the_day(self) -> None:
        """03:00 UTC Tuesday is still Monday evening in Los Angeles."""
        tuesday = dt.datetime(2026, 12, 22, 3, 0, tzinfo=dt.UTC)
        note = a_note(finished_at=tuesday)
        pacific = a_summary(note, timezone=PACIFIC).days()
        utc = a_summary(note, timezone="UTC").days()
        assert pacific[0][0].isoformat() == "2026-12-21"
        assert utc[0][0].isoformat() == "2026-12-22"

    def test_a_naive_time_reads_as_utc(self) -> None:
        naive = dt.datetime(2026, 12, 22, 3, 0)  # the case under test
        days = a_summary(a_note(finished_at=naive), timezone="UTC").days()
        assert days[0][0].isoformat() == "2026-12-22"

    def test_a_daylight_saving_crossover_keeps_one_day_per_heading(self) -> None:
        """Pacific moves to summer time on 8 March 2026, so a fixed offset would misgroup."""
        before = a_note("cy-before", finished_at=dt.datetime(2026, 3, 7, 20, 0, tzinfo=dt.UTC))
        after = a_note("cy-after", finished_at=dt.datetime(2026, 3, 9, 20, 0, tzinfo=dt.UTC))
        days = a_summary(before, after, timezone=PACIFIC, week="2026-W10").days()
        assert [day.isoformat() for day, _ in days] == ["2026-03-07", "2026-03-09"]
        assert all(len(notes) == 1 for _, notes in days)


# --- the comment body -----------------------------------------------------------------------


class TestTheCommentBody:
    """Nothing in the body reads Jira, a model, or a cycle."""

    def test_the_marker_leads(self) -> None:
        body = comment_body(a_summary())
        assert body.splitlines()[0] == summary_marker("SOD-412", WEEK)

    def test_it_names_the_week_and_both_counts(self) -> None:
        body = comment_body(a_summary(a_note("cy-1"), a_note("cy-2"), issue_cycles=11))
        assert "Week 2026-W52. 2 cycles this week, 11 on this issue to date." in body

    def test_one_cycle_reads_as_a_singular(self) -> None:
        assert "1 cycle this week" in comment_body(a_summary())

    def test_a_day_heading_reads_as_prose(self) -> None:
        assert "h4. Monday 21 December" in comment_body(a_summary())

    def test_the_headings_run_in_order(self) -> None:
        later = a_note("cy-0002", finished_at=MONDAY + dt.timedelta(days=1))
        body = comment_body(a_summary(later, a_note()))
        assert body.index("Monday 21 December") < body.index("Tuesday 22 December")

    def test_the_headline_and_the_paragraph_both_appear(self) -> None:
        body = comment_body(a_summary())
        assert "* feat(docs): tidy the page" in body
        assert "** The agent rewrote the page and the build now passes." in body

    def test_a_pull_request_becomes_a_link(self) -> None:
        note = a_note(url="https://forge.example.invalid/pull/7")
        body = comment_body(a_summary(note))
        assert "** [Pull request|https://forge.example.invalid/pull/7]" in body

    def test_no_pull_request_prints_no_link(self) -> None:
        assert "Pull request" not in comment_body(a_summary())

    def test_an_empty_headline_falls_back_to_the_cycle_id(self) -> None:
        note = a_note(headline="", body="")
        assert "* cy-0001" in comment_body(a_summary(note))

    def test_the_chart_embeds_by_name(self) -> None:
        body = comment_body(a_summary(revision=3), chart="sodbreak-SOD-412-2026-W52-3.png")
        assert "!sodbreak-SOD-412-2026-W52-3.png|thumbnail!" in body

    def test_no_chart_leaves_the_image_out(self) -> None:
        """A failed render still posts the prose, which is the valuable part."""
        assert "|thumbnail!" not in comment_body(a_summary())

    def test_the_footer_names_the_week_and_the_zone(self) -> None:
        body = comment_body(a_summary())
        assert "It edits this comment on each cycle in week 2026-W52." in body
        assert f"Days read in {PACIFIC}." in body

    def test_a_week_with_no_notes_still_renders(self) -> None:
        """A stored week with no comment is a week a later cycle can still publish."""
        body = comment_body(IssueSummary(issue_key="SOD-412", week=WEEK, issue_cycles=0))
        assert "0 cycles this week" in body


# --- the chart source ------------------------------------------------------------------------


class TestTheChartSource:
    """The axis is the time of day, and the section names the real day."""

    def test_it_declares_a_gantt(self) -> None:
        assert gantt_source(a_summary()).startswith("gantt\n")

    def test_the_header_names_the_issue_and_the_week(self) -> None:
        assert "title SOD-412, week 2026-W52, by time of day" in gantt_source(a_summary())

    def test_the_axis_reads_hours(self) -> None:
        source = gantt_source(a_summary())
        assert "axisFormat %H:%M" in source
        assert "tickInterval 2hour" in source

    def test_a_comment_says_why_the_date_is_constant(self) -> None:
        assert "%% Every bar carries one reference date." in gantt_source(a_summary())

    def test_every_bar_carries_the_reference_date(self) -> None:
        """A date parsed from the render clock would split a render that straddled midnight."""
        bars = [line for line in gantt_source(a_summary()).splitlines() if " :" in line]
        assert bars
        assert all(CHART_DATE in line for line in bars)

    def test_one_section_names_each_day(self) -> None:
        later = a_note("cy-0002", finished_at=MONDAY + dt.timedelta(days=1))
        source = gantt_source(a_summary(later, a_note()))
        assert "    section Mon 21" in source
        assert "    section Tue 22" in source

    def test_a_bar_carries_the_stage_and_the_cycle_tail(self) -> None:
        """Two cycles in one day would otherwise draw two bars of one name, which merge."""
        source = gantt_source(a_summary(a_note("cy-0001"), a_note("cy-0002")))
        assert "act 0001 :" in source
        assert "act 0002 :" in source

    def test_the_bar_time_reads_in_the_display_zone(self) -> None:
        note = a_note(finished_at=dt.datetime(2026, 12, 21, 17, 30, tzinfo=dt.UTC))
        source = gantt_source(a_summary(note, timezone=PACIFIC))
        # 17:30 UTC is 09:30 Pacific, and the stages take 109 minutes before it.
        assert f"improve 0001 :{CHART_DATE} 07:41," in source
        assert f"observe 0001 :{CHART_DATE} 09:30," in source

    def test_a_naive_bar_time_reads_as_utc(self) -> None:
        """A record written before the time carried a zone must still draw."""
        naive = dt.datetime(2026, 12, 21, 17, 30)  # the case under test
        source = gantt_source(a_summary(a_note(finished_at=naive), timezone="UTC"))
        assert f"improve 0001 :{CHART_DATE} 15:41," in source

    def test_the_same_bar_moves_with_the_zone(self) -> None:
        note = a_note(finished_at=dt.datetime(2026, 12, 21, 17, 30, tzinfo=dt.UTC))
        assert f"improve 0001 :{CHART_DATE} 15:41," in gantt_source(a_summary(note, timezone="UTC"))

    def test_a_zero_length_stage_gets_a_visible_bar(self) -> None:
        """Mermaid draws nothing from no duration, so a fast stage needs a floor."""
        source = gantt_source(a_summary(a_note(minutes=(0, 0, 0, 0))))
        assert f", {MIN_BAR_MINUTES}m" in source
        assert ", 0m" not in source

    def test_a_long_stage_keeps_its_own_length(self) -> None:
        assert ", 94m" in gantt_source(a_summary())

    def test_a_week_with_no_notes_makes_a_header_alone(self) -> None:
        source = gantt_source(IssueSummary(issue_key="SOD-412", week=WEEK))
        assert "    section " not in source
        assert " :" not in source

    def test_the_source_renders_to_a_png(self, tmp_path: Path) -> None:
        """Merman is the renderer, so a shape Mermaid rejects fails here rather than in Jira.

        This needs the real binary, which ``make tools`` installs.

        :param tmp_path: Where the PNG lands.
        """
        later = a_note("cy-0002", finished_at=MONDAY + dt.timedelta(days=1))
        source = gantt_source(a_summary(later, a_note(minutes=(0, 11, 94, 0))))
        out = render(source, tmp_path / "chart.png", width=CHART_WIDTH)
        assert out.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


# --- the model call ---------------------------------------------------------------------------


class TestTheOutput:
    """The summarizer returns prose and nothing else."""

    def test_a_paragraph_validates(self) -> None:
        assert CycleSummary(body="The agent fixed the page.").body

    def test_an_empty_body_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            CycleSummary(body="")

    def test_an_essay_is_refused(self) -> None:
        """A model that ignores the word count still has to fit in a comment."""
        with pytest.raises(ValidationError):
            CycleSummary(body="x" * 601)


class TestThePrompt:
    """The prompt is the summarizer's whole world, because it reaches no repository."""

    def test_it_names_the_issue_and_the_subject(self) -> None:
        found = SummaryChannel.prompt_for(an_item(), a_cycle(), a_plan(), "feat(docs): tidy")
        assert "Issue: SOD-412" in found
        assert "Title: Document the summary comment" in found
        assert "Commit subject: feat(docs): tidy" in found

    def test_it_carries_the_rationale_and_every_step(self) -> None:
        found = SummaryChannel.prompt_for(an_item(), a_cycle(), a_plan(), "subject")
        assert "The page documents three settings that no longer exist." in found
        assert "- Rewrite the configuration page" in found
        assert "- Add the missing example" in found

    def test_it_reports_each_stage_and_its_time(self) -> None:
        found = SummaryChannel.prompt_for(an_item(), a_cycle(), a_plan(), "subject")
        assert "- act: done, 94 minutes" in found

    def test_an_unfinished_stage_says_so(self) -> None:
        cycle = a_cycle()
        cycle.stages[-1].finished_at = None
        found = SummaryChannel.prompt_for(an_item(), cycle, a_plan(), "subject")
        assert "unfinished" in found

    def test_a_pull_request_appears(self) -> None:
        cycle = a_cycle(url="https://forge.example.invalid/pull/7")
        found = SummaryChannel.prompt_for(an_item(), cycle, a_plan(), "subject")
        assert "Pull request: https://forge.example.invalid/pull/7" in found

    def test_no_plan_still_builds_a_prompt(self) -> None:
        found = SummaryChannel.prompt_for(an_item(), a_cycle(), None, "subject")
        assert "Issue: SOD-412" in found
        assert "Steps the agent carried out" not in found


class TestTheRole:
    """A deployment that never heard of this feature still gets a summary."""

    async def test_the_configured_role_runs(self, channel: SummaryChannel) -> None:
        channel.limits = LIMITS
        found = await channel.record(a_cycle(), an_item("cy-0001"))
        assert found is not None
        assert found.notes[0].body == "The agent rewrote the page."

    async def test_an_unknown_role_falls_back_to_the_actor(
        self, records: MemoryRecordStore, caplog: pytest.LogCaptureFixture
    ) -> None:
        scripted = TestModel(custom_output_args={"body": "The actor wrote this."})
        channel = SummaryChannel(
            records=records,
            registry=ModelRegistry(test_models={"actor": scripted}),
            timezone=PACIFIC,
            limits=LIMITS,
        )
        with caplog.at_level(logging.INFO, logger="sodbreak.jira.summary"):
            found = await channel.record(a_cycle(), an_item("cy-0001"))
        assert found is not None
        assert found.notes[0].body == "The actor wrote this."
        assert "so the summary runs as 'actor'" in caplog.text

    async def test_no_registry_falls_back_to_the_headline(self, records: MemoryRecordStore) -> None:
        channel = SummaryChannel(records=records, timezone=PACIFIC, limits=LIMITS)
        found = await channel.record(a_cycle(), an_item("cy-0001"), headline="feat(x): a thing")
        assert found is not None
        assert found.notes[0].body == "feat(x): a thing"

    async def test_an_agent_that_cannot_be_built_leaves_the_headline(
        self,
        records: MemoryRecordStore,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A provider this deployment cannot reach costs the paragraph and nothing else."""

        def boom(*_args: Any, **_kwargs: Any) -> Any:
            raise AgentBuildError("no provider for that model")

        monkeypatch.setattr("sodbreak.jira.summary.build_agent", boom)
        channel = SummaryChannel(
            records=records,
            registry=ModelRegistry(test_models={SUMMARIZER_ROLE: TestModel()}),
            timezone=PACIFIC,
            limits=LIMITS,
        )
        with caplog.at_level(logging.INFO, logger="sodbreak.jira.summary"):
            found = await channel.record(a_cycle(), an_item("cy-0001"), headline="feat(x): a thing")
        assert found is not None
        assert found.notes[0].body == "feat(x): a thing"
        assert "the summarizer could not start" in caplog.text

    async def test_a_raising_model_leaves_the_headline(
        self, records: MemoryRecordStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The work shipped, so a refusing model costs the paragraph and nothing else."""

        async def boom(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("the provider refused")

        monkeypatch.setattr("sodbreak.jira.summary.run_agent", boom)
        channel = SummaryChannel(
            records=records,
            registry=ModelRegistry(test_models={SUMMARIZER_ROLE: TestModel()}),
            timezone=PACIFIC,
            limits=LIMITS,
        )
        found = await channel.record(a_cycle(), an_item("cy-0001"), headline="feat(x): a thing")
        assert found is not None
        assert found.notes[0].body == "feat(x): a thing"


# --- storage ------------------------------------------------------------------------------------


class TestStorage:
    """One query over the work partition reads the issue and every week of it."""

    async def test_the_record_lands_under_the_work_partition(
        self, channel: SummaryChannel, records: MemoryRecordStore
    ) -> None:
        await channel.record(a_cycle(), an_item("cy-0001"))
        pk, sk = summary_key("SOD-412", WEEK)
        assert records.get(pk, sk) is not None

    async def test_get_reads_one_week_back(self, channel: SummaryChannel) -> None:
        await channel.record(a_cycle(), an_item("cy-0001"))
        found = channel.get("SOD-412", WEEK)
        assert found is not None
        assert found.notes[0].cycle_id == "cy-0001"

    def test_get_returns_none_for_an_unwritten_week(self, channel: SummaryChannel) -> None:
        assert channel.get("SOD-412", "2020-W01") is None

    async def test_weeks_reads_every_week_oldest_first(self, channel: SummaryChannel) -> None:
        await channel.record(a_cycle("cy-0001"), an_item("cy-0001"))
        later = a_cycle("cy-0002", finished_at=MONDAY + dt.timedelta(days=14))
        await channel.record(later, an_item("cy-0001", "cy-0002"))
        assert [week.week for week in channel.weeks("SOD-412")] == [WEEK, "2027-W01"]

    def test_weeks_is_empty_for_an_untouched_issue(self, channel: SummaryChannel) -> None:
        assert channel.weeks("SOD-999") == []

    async def test_the_record_keeps_the_zone_that_grouped_it(self, channel: SummaryChannel) -> None:
        """A later change to the setting must not regroup a week already written."""
        found = await channel.record(a_cycle(), an_item("cy-0001"))
        assert found is not None
        assert found.timezone == PACIFIC


# --- posting and editing -------------------------------------------------------------


class TestPosting:
    """One comment per week, edited in place while the week lasts."""

    async def test_the_first_cycle_posts_a_comment(
        self, channel: SummaryChannel, api: FakeApi
    ) -> None:
        await channel.record(a_cycle(), an_item("cy-0001"))
        assert len(api.added) == 1
        assert summary_marker("SOD-412", WEEK) in _body(api)

    async def test_the_comment_id_is_recorded(self, channel: SummaryChannel) -> None:
        found = await channel.record(a_cycle(), an_item("cy-0001"))
        assert found is not None
        assert found.comment_id

    async def test_a_second_cycle_in_the_week_edits_the_one_comment(
        self, channel: SummaryChannel, api: FakeApi
    ) -> None:
        await channel.record(a_cycle("cy-0001"), an_item("cy-0001"))
        second = a_cycle("cy-0002", finished_at=MONDAY + dt.timedelta(days=1))
        await channel.record(second, an_item("cy-0001", "cy-0002"))
        assert len(api.added) == 1
        assert len(api.edited) == 1
        assert len(channel.weeks("SOD-412")) == 1

    async def test_a_third_cycle_edits_again(self, channel: SummaryChannel, api: FakeApi) -> None:
        for index in range(3):
            cycle = a_cycle(f"cy-000{index}", finished_at=MONDAY + dt.timedelta(hours=index))
            await channel.record(cycle, an_item(*[f"cy-000{n}" for n in range(index + 1)]))
        assert len(api.added) == 1
        assert len(api.edited) == 2

    async def test_an_edit_never_notifies(self, channel: SummaryChannel, api: FakeApi) -> None:
        """A weekly comment must not email every watcher once per cycle."""
        await channel.record(a_cycle("cy-0001"), an_item("cy-0001"))
        second = a_cycle("cy-0002", finished_at=MONDAY + dt.timedelta(days=1))
        await channel.record(second, an_item("cy-0001", "cy-0002"))
        assert [entry[3] for entry in api.edited] == [False]

    async def test_a_new_week_posts_a_second_comment(
        self, channel: SummaryChannel, api: FakeApi
    ) -> None:
        await channel.record(a_cycle("cy-0001"), an_item("cy-0001"))
        later = a_cycle("cy-0002", finished_at=MONDAY + dt.timedelta(days=7))
        await channel.record(later, an_item("cy-0001", "cy-0002"))
        assert len(api.added) == 2
        assert api.edited == []
        assert len(channel.weeks("SOD-412")) == 2

    async def test_a_deleted_comment_is_replaced(
        self, channel: SummaryChannel, api: FakeApi, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A person may delete the comment, and the next cycle posts a fresh one."""
        first = await channel.record(a_cycle("cy-0001"), an_item("cy-0001"))
        assert first is not None
        api.comments.clear()

        def gone(*_args: Any, **_kwargs: Any) -> Any:
            raise JiraNotFoundError("that comment does not exist")

        monkeypatch.setattr(api, "issue_edit_comment", gone, raising=True)
        second = a_cycle("cy-0002", finished_at=MONDAY + dt.timedelta(days=1))
        found = await channel.record(second, an_item("cy-0001", "cy-0002"))
        assert found is not None
        assert len(api.added) == 2
        assert found.comment_id != first.comment_id
        assert "Tuesday 22 December" in _body(api)

    async def test_the_body_names_both_cycles(self, channel: SummaryChannel, api: FakeApi) -> None:
        await channel.record(a_cycle("cy-0001"), an_item("cy-0001"))
        second = a_cycle("cy-0002", finished_at=MONDAY + dt.timedelta(days=1))
        await channel.record(second, an_item("cy-0001", "cy-0002"))
        body = _body(api)
        assert "Monday 21 December" in body
        assert "Tuesday 22 December" in body
        assert "2 cycles this week" in body

    async def test_the_running_total_comes_from_the_work_item(
        self, channel: SummaryChannel, api: FakeApi
    ) -> None:
        """The item carries every cycle across every week, so it owns the total."""
        await channel.record(a_cycle(), an_item(*[f"cy-{n}" for n in range(11)]))
        assert "11 on this issue to date" in _body(api)

    async def test_a_stale_work_item_cannot_undercount(self, channel: SummaryChannel) -> None:
        """An item read before the report lacks this cycle, so the week is the floor."""
        found = await channel.record(a_cycle(), an_item())
        assert found is not None
        assert found.issue_cycles == 1


class TestTheAttachment:
    """The chart rotates with the comment, and the removal runs last."""

    async def test_the_first_cycle_uploads_a_chart(
        self, channel: SummaryChannel, api: FakeApi
    ) -> None:
        found = await channel.record(a_cycle(), an_item("cy-0001"))
        assert found is not None
        assert len(api.attached) == 1
        assert api.attached[0][2].startswith(b"\x89PNG\r\n\x1a\n")
        assert found.attachment_id

    async def test_the_comment_names_the_file_that_went_up(
        self, channel: SummaryChannel, api: FakeApi
    ) -> None:
        await channel.record(a_cycle(), an_item("cy-0001"))
        assert f"!{api.attached[0][1]}|thumbnail!" in _body(api)

    async def test_the_second_cycle_uploads_a_new_name(
        self, channel: SummaryChannel, api: FakeApi
    ) -> None:
        await channel.record(a_cycle("cy-0001"), an_item("cy-0001"))
        second = a_cycle("cy-0002", finished_at=MONDAY + dt.timedelta(days=1))
        await channel.record(second, an_item("cy-0001", "cy-0002"))
        names = [entry[1] for entry in api.attached]
        assert names == [
            "sodbreak-SOD-412-2026-W52-1.png",
            "sodbreak-SOD-412-2026-W52-2.png",
        ]

    async def test_the_old_chart_is_removed(self, channel: SummaryChannel, api: FakeApi) -> None:
        first = await channel.record(a_cycle("cy-0001"), an_item("cy-0001"))
        assert first is not None
        second = a_cycle("cy-0002", finished_at=MONDAY + dt.timedelta(days=1))
        await channel.record(second, an_item("cy-0001", "cy-0002"))
        assert api.removed == [first.attachment_id]

    async def test_the_three_calls_run_in_order(
        self, channel: SummaryChannel, api: FakeApi, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Upload first, so the comment never names a file that is not there yet.

        Remove last, so a failed removal leaves a stale file rather than a broken image.

        The fake records these three calls in three separate lists and not in ``calls``, so
        this test wraps each one to recover the order.
        """
        await channel.record(a_cycle("cy-0001"), an_item("cy-0001"))
        order: list[str] = []
        for name in ("add_attachment_object", "issue_edit_comment", "remove_attachment"):
            wrapped = getattr(api, name)

            def record(*args: Any, _name: str = name, _call: Any = wrapped, **kwargs: Any) -> Any:
                order.append(_name)
                return _call(*args, **kwargs)

            monkeypatch.setattr(api, name, record, raising=True)
        second = a_cycle("cy-0002", finished_at=MONDAY + dt.timedelta(days=1))
        await channel.record(second, an_item("cy-0001", "cy-0002"))
        assert order == ["add_attachment_object", "issue_edit_comment", "remove_attachment"]

    async def test_a_failed_render_still_posts_the_prose(
        self, channel: SummaryChannel, api: FakeApi, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The text is the valuable part, so a broken renderer costs the picture alone."""

        def boom(*_args: Any, **_kwargs: Any) -> Any:
            raise MermaidError("merman is missing")

        monkeypatch.setattr("sodbreak.jira.summary.render", boom)
        found = await channel.record(a_cycle(), an_item("cy-0001"))
        assert found is not None
        assert api.attached == []
        assert len(api.added) == 1
        assert "|thumbnail!" not in _body(api)

    async def test_an_unreadable_upload_drops_the_image(
        self, channel: SummaryChannel, api: FakeApi, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A comment must not name a file Jira never acknowledged."""
        monkeypatch.setattr(
            api, "add_attachment_object", lambda *_args, **_kwargs: {"no": "id"}, raising=True
        )
        found = await channel.record(a_cycle(), an_item("cy-0001"))
        assert found is not None
        assert "|thumbnail!" not in _body(api)


class TestWhatWritesNothing:
    """Only delivered work reaches the issue."""

    @pytest.mark.parametrize(
        "status", [CycleStatus.FAILED, CycleStatus.BLOCKED, CycleStatus.RUNNING]
    )
    async def test_an_unfinished_cycle_is_ignored(
        self, channel: SummaryChannel, api: FakeApi, status: CycleStatus
    ) -> None:
        found = await channel.record(a_cycle(status=status), an_item("cy-0001"))
        assert found is None
        assert api.added == []
        assert channel.weeks("SOD-412") == []

    async def test_a_disabled_channel_writes_nothing(
        self, channel: SummaryChannel, api: FakeApi
    ) -> None:
        channel.enabled = False
        assert await channel.record(a_cycle(), an_item("cy-0001")) is None
        assert api.added == []

    async def test_a_replayed_report_adds_no_second_note(
        self, channel: SummaryChannel, api: FakeApi
    ) -> None:
        """A report may replay, and a second note would double the day entry."""
        await channel.record(a_cycle(), an_item("cy-0001"))
        found = await channel.record(a_cycle(), an_item("cy-0001"))
        assert found is not None
        assert len(found.notes) == 1
        assert len(api.added) == 1
        assert api.edited == []

    async def test_no_client_stores_the_week_and_posts_nothing(
        self, records: MemoryRecordStore, registry: ModelRegistry
    ) -> None:
        channel = SummaryChannel(records=records, registry=registry, timezone=PACIFIC)
        found = await channel.record(a_cycle(), an_item("cy-0001"))
        assert found is not None
        assert found.comment_id == ""
        assert channel.get("SOD-412", WEEK) is not None


class TestTheCycleWithoutStages:
    """A cycle that recorded no stage still gets a note, with no bars."""

    async def test_the_note_lands_with_no_bars(self, channel: SummaryChannel) -> None:
        found = await channel.record(a_cycle(stages=False), an_item("cy-0001"))
        assert found is not None
        assert found.notes[0].stage_bars == []

    async def test_a_running_stage_draws_no_bar(self, channel: SummaryChannel) -> None:
        """A stage with no finish has no length, so it cannot be a bar."""
        cycle = a_cycle()
        cycle.stages[-1].finished_at = None
        found = await channel.record(cycle, an_item("cy-0001"))
        assert found is not None
        assert [bar.stage for bar in found.notes[0].stage_bars] == ["improve", "plan", "act"]

    async def test_a_cycle_with_no_finish_time_uses_its_start(
        self, channel: SummaryChannel
    ) -> None:
        cycle = a_cycle()
        cycle.finished_at = None
        found = await channel.record(cycle, an_item("cy-0001"))
        assert found is not None
        assert found.week == WEEK


class TestBuildingFromSettings:
    """The configuration decides whether this runs at all."""

    def test_the_defaults_turn_it_on(self, settings: Settings, records: MemoryRecordStore) -> None:
        channel = SummaryChannel.from_settings(settings, records=records)
        assert channel.enabled
        assert channel.timezone == DEFAULT_TIMEZONE

    def test_the_setting_turns_it_off(self, settings: Settings, records: MemoryRecordStore) -> None:
        off = settings.model_copy(
            update={"jira": settings.jira.model_copy(update={"comment_summary": False})}
        )
        assert not SummaryChannel.from_settings(off, records=records).enabled

    def test_the_zone_comes_from_the_settings(
        self, settings: Settings, records: MemoryRecordStore
    ) -> None:
        other = settings.model_copy(
            update={"jira": settings.jira.model_copy(update={"summary_timezone": "UTC"})}
        )
        assert SummaryChannel.from_settings(other, records=records).timezone == "UTC"

    def test_a_zero_dollar_budget_skips_the_model(
        self, settings: Settings, records: MemoryRecordStore
    ) -> None:
        """The comment still goes out, with the commit subject in place of the paragraph."""
        off = settings.model_copy(
            update={"budget": settings.budget.model_copy(update={"summary_run_usd": 0.0})}
        )
        assert SummaryChannel.from_settings(off, records=records).limits is None

    def test_a_test_model_carries_no_cost_ceiling(
        self, settings: Settings, records: MemoryRecordStore
    ) -> None:
        channel = SummaryChannel.from_settings(settings, records=records, test_models=True)
        assert channel.limits is not None
        assert channel.limits.cost_limit is None

    async def test_a_zero_dollar_budget_still_posts_the_headline(
        self, settings: Settings, records: MemoryRecordStore, client: JiraClient, api: FakeApi
    ) -> None:
        off = settings.model_copy(
            update={"budget": settings.budget.model_copy(update={"summary_run_usd": 0.0})}
        )
        channel = SummaryChannel.from_settings(off, records=records, client=client)
        await channel.record(a_cycle(), an_item("cy-0001"), headline="feat(x): a thing")
        assert "feat(x): a thing" in _body(api)


class TestARefusingJira:
    """A Jira that rejects the comment must still leave the week in storage."""

    async def test_the_week_survives_a_refused_comment(
        self, channel: SummaryChannel, api: FakeApi, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The record is written before the comment, so a later cycle can publish it."""

        def boom(*_args: Any, **_kwargs: Any) -> Any:
            raise JiraError("Jira said no")

        monkeypatch.setattr(api, "issue_add_comment", boom, raising=True)
        with pytest.raises(JiraError):
            await channel.record(a_cycle(), an_item("cy-0001"))
        stored = channel.get("SOD-412", WEEK)
        assert stored is not None
        assert stored.notes[0].cycle_id == "cy-0001"
        assert stored.comment_id == ""

    async def test_the_stored_week_publishes_on_the_next_cycle(
        self, channel: SummaryChannel, api: FakeApi, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(*_args: Any, **_kwargs: Any) -> Any:
            raise JiraError("Jira said no")

        monkeypatch.setattr(api, "issue_add_comment", boom, raising=True)
        with pytest.raises(JiraError):
            await channel.record(a_cycle("cy-0001"), an_item("cy-0001"))
        monkeypatch.undo()
        second = a_cycle("cy-0002", finished_at=MONDAY + dt.timedelta(days=1))
        found = await channel.record(second, an_item("cy-0001", "cy-0002"))
        assert found is not None
        assert found.comment_id
        assert len(found.notes) == 2
        assert "Monday 21 December" in _body(api)


# --- the other rows ---------------------------------------------------------------------------


def every_kind(moment: dt.datetime = MONDAY) -> list[CycleNote]:
    """Build one row of every kind, in a scrambled order.

    :param moment: The moment the rows sit around.
    :returns: Six rows, one per kind, none in time order.
    """
    return [
        rebase_notes(
            "cy-0003",
            at=moment + dt.timedelta(hours=3),
            headline="rebased with no conflict, and pushed",
            foreign=[("0123456789abcdef0123456789abcdef01234567", "A Person", "fix: by hand")],
        )[1],
        a_note("cy-0001", finished_at=moment),
        failed_note(
            a_cycle(
                "cy-0002", finished_at=moment + dt.timedelta(hours=1), status=CycleStatus.FAILED
            )
        ),
        rejected_note(
            "cy-0001",
            by="you@example.com",
            at=moment + dt.timedelta(hours=2),
            note="wrong file\nmore",
        ),
        ask_note(
            "cy-0001",
            kind="report",
            by="you@example.com",
            started=moment + dt.timedelta(hours=2, minutes=10),
            finished=moment + dt.timedelta(hours=2, minutes=25),
            headline="two issues cover the topic",
        ),
        rebase_notes(
            "cy-0003",
            at=moment + dt.timedelta(hours=3),
            headline="rebased with no conflict, and pushed",
            foreign=[],
        )[0],
    ]


class TestTheOtherRows:
    """Every kind renders, the output is deterministic, and the chart marks what matters."""

    def test_two_renders_of_one_record_are_one_byte_sequence(self) -> None:
        """Rows sorted by moment, kind, cycle, and sha leave nothing to the store's order."""
        first = a_summary(*every_kind())
        second = a_summary(*reversed(every_kind()))
        assert comment_body(first) == comment_body(second)
        assert gantt_source(first) == gantt_source(second)
        assert comment_body(first).encode() == comment_body(first).encode()

    def test_the_header_counts_delivered_cycles_alone(self) -> None:
        body = comment_body(a_summary(*every_kind()))
        assert "1 cycle this week" in body

    def test_a_failed_row_reads_failed_with_its_reason(self) -> None:
        body = comment_body(a_summary(*every_kind()))
        assert "* (failed) cy-0002" in body
        assert "** the cycle failed" in body

    def test_a_rejected_row_names_the_person_and_the_first_line(self) -> None:
        body = comment_body(a_summary(*every_kind()))
        assert "* (rejected by you@example.com) cycle cy-0001 was sent back" in body
        assert "** wrong file" in body
        assert "more" not in body.split("** wrong file")[1].splitlines()[0]

    def test_an_ask_row_names_its_kind(self) -> None:
        body = comment_body(a_summary(*every_kind()))
        assert "* (report ask by you@example.com) two issues cover the topic" in body

    def test_a_foreign_commit_row_carries_seven_characters_of_sha(self) -> None:
        body = comment_body(a_summary(*every_kind()))
        assert "* (commit 0123456 by A Person) fix: by hand" in body
        assert "0123456789abcdef" not in body

    def test_a_rebase_row_reads_rebased(self) -> None:
        assert "* (rebased) rebased with no conflict, and pushed" in comment_body(
            a_summary(*every_kind())
        )

    def test_failed_and_rejected_rows_are_critical_on_the_chart(self) -> None:
        source = gantt_source(a_summary(*every_kind()))
        failed = [line for line in source.splitlines() if " 0002 :" in line]
        assert failed
        assert all(":crit, " in line for line in failed)
        rejected = [
            line for line in source.splitlines() if line.strip().startswith("rejected 0001")
        ]
        assert rejected == [f"    rejected 0001 :crit, {CHART_DATE} 11:30, {MIN_BAR_MINUTES}m"]

    def test_a_delivered_cycle_is_not_critical(self) -> None:
        source = gantt_source(a_summary(*every_kind()))
        assert "act 0001 :" in source
        assert "act 0001 :crit" not in source

    def test_a_commit_and_a_rebase_are_milestones(self) -> None:
        source = gantt_source(a_summary(*every_kind()))
        assert f"    commit-0123456 0003 :milestone, {CHART_DATE} 12:30, 0m" in source
        assert f"    rebase 0003 :milestone, {CHART_DATE} 12:30, 0m" in source

    def test_an_ask_draws_one_bar_from_its_start(self) -> None:
        source = gantt_source(a_summary(*every_kind()))
        assert f"    ask-report 0001 :{CHART_DATE} 11:40, 15m" in source

    def test_the_milestone_and_critical_shapes_render(self, tmp_path: Path) -> None:
        """Mermaid has to accept every shape this draws, so the real renderer judges it."""
        out = render(
            gantt_source(a_summary(*every_kind())), tmp_path / "chart.png", width=CHART_WIDTH
        )
        assert out.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


class TestTheRowBuilders:
    def test_a_failed_note_carries_the_failing_stage_error(self) -> None:
        cycle = a_cycle("cy-0002", status=CycleStatus.FAILED)
        cycle.stages[2] = cycle.stages[2].model_copy(
            update={"status": StageStatus.FAILED, "error": "git refused the worktree"}
        )
        note = failed_note(cycle, headline="Add the logger")
        assert note.kind is NoteKind.FAILED
        assert note.reason == "git refused the worktree"
        assert note.headline == "Add the logger"
        assert len(note.stage_bars) == 4

    def test_a_failed_note_with_no_stage_reads_a_plain_reason(self) -> None:
        note = failed_note(a_cycle("cy-0002", status=CycleStatus.FAILED, stages=False))
        assert note.reason == "the cycle failed"
        assert note.stage_bars == []

    def test_an_ask_note_rounds_its_minutes(self) -> None:
        note = ask_note(
            "cy-1",
            kind="turn",
            by="a@b.c",
            started=MONDAY,
            finished=MONDAY + dt.timedelta(seconds=100),
            headline="fix it",
        )
        assert note.stage_bars[0].minutes == 2
        assert note.stage_bars[0].stage == "ask-turn"
        assert note.ask_kind == "turn"

    def test_rebase_notes_put_the_rebase_first(self) -> None:
        notes = rebase_notes(
            "cy-1",
            at=MONDAY,
            headline="rebased",
            foreign=[("a" * 40, "A Person", "fix: one"), ("b" * 40, "B Person", "fix: two")],
        )
        assert [note.kind for note in notes] == [
            NoteKind.REBASE,
            NoteKind.FOREIGN_COMMIT,
            NoteKind.FOREIGN_COMMIT,
        ]
        assert [note.sha[:1] for note in notes[1:]] == ["a", "b"]
        assert notes[1].author == "A Person"

    def test_every_row_has_a_distinct_key(self) -> None:
        keys = [note.key() for note in every_kind()]
        assert len(set(keys)) == len(keys)


class TestNotingARow:
    """The channel stores a row the way it stores a cycle, with no model call."""

    def test_a_row_lands_in_the_week_of_its_moment(self, channel: SummaryChannel) -> None:
        note = rejected_note("cy-0001", by="a@b.c", at=MONDAY, note="wrong")
        stored = channel.note("SOD-412", note)
        assert stored is not None
        assert stored.week == WEEK
        assert [one.kind for one in stored.notes] == [NoteKind.REJECTED]
        assert channel.get("SOD-412", WEEK) == stored

    def test_the_same_row_twice_lands_once(self, channel: SummaryChannel) -> None:
        note = rejected_note("cy-0001", by="a@b.c", at=MONDAY, note="wrong")
        channel.note("SOD-412", note)
        stored = channel.note("SOD-412", note)
        assert stored is not None
        assert len(stored.notes) == 1

    def test_a_cycle_and_its_rejection_are_two_rows(
        self, channel: SummaryChannel, api: FakeApi
    ) -> None:
        asyncio.run(channel.record(a_cycle(), an_item("cy-0001"), a_plan(), headline="done"))
        stored = channel.note(
            "SOD-412", rejected_note("cy-0001", by="a@b.c", at=MONDAY, note="wrong")
        )
        assert stored is not None
        assert [one.kind for one in stored.notes] == [NoteKind.CYCLE, NoteKind.REJECTED]
        assert stored.issue_cycles == 1
        assert "(rejected by a@b.c)" in _body(api)

    def test_two_foreign_commits_are_two_rows(self, channel: SummaryChannel) -> None:
        notes = rebase_notes(
            "cy-1",
            at=MONDAY,
            headline="rebased",
            foreign=[("a" * 40, "A", "one"), ("b" * 40, "B", "two")],
        )
        stored = None
        for note in notes:
            stored = channel.note("SOD-412", note)
        assert stored is not None
        assert len(stored.notes) == 3

    def test_a_disabled_channel_writes_nothing(self, records: MemoryRecordStore) -> None:
        channel = SummaryChannel(records=records, enabled=False)
        assert channel.note("SOD-412", rejected_note("cy-1", by="a", at=MONDAY, note="x")) is None
        assert channel.weeks("SOD-412") == []


class TestRepublish:
    """A person asks for one stored week to be posted again, and nothing is added to it."""

    def test_a_stored_week_is_posted_from_its_rows(
        self, channel: SummaryChannel, records: MemoryRecordStore, api: FakeApi
    ) -> None:
        stored = a_summary(
            a_note("cy-0001"), a_note("cy-0002", finished_at=MONDAY + dt.timedelta(days=1))
        )
        records.put(channel._record(stored))
        posted = channel.republish("SOD-412", WEEK)
        assert posted is not None
        assert posted.comment_id
        assert posted.revision == 1
        assert len(posted.notes) == 2
        body = _body(api)
        assert summary_marker("SOD-412", WEEK) in body
        assert "2 cycles this week" in body
        again = channel.get("SOD-412", WEEK)
        assert again is not None
        assert again.comment_id == posted.comment_id

    def test_a_second_post_edits_the_same_comment(
        self, channel: SummaryChannel, records: MemoryRecordStore, api: FakeApi
    ) -> None:
        records.put(channel._record(a_summary()))
        first = channel.republish("SOD-412", WEEK)
        second = channel.republish("SOD-412", WEEK)
        assert first is not None and second is not None
        assert second.comment_id == first.comment_id
        assert second.revision == 2
        assert len(api.comments["SOD-412"]) == 1

    def test_an_unknown_week_is_nothing(self, channel: SummaryChannel, api: FakeApi) -> None:
        assert channel.republish("SOD-412", "2031-W01") is None
        assert "SOD-412" not in api.comments

    def test_a_disabled_channel_still_posts_when_asked(
        self, channel: SummaryChannel, records: MemoryRecordStore, api: FakeApi
    ) -> None:
        """A person asked, so ``enabled`` does not apply."""
        channel.enabled = False
        records.put(channel._record(a_summary()))
        assert channel.republish("SOD-412", WEEK) is not None
        assert len(api.comments["SOD-412"]) == 1

    def test_no_client_steps_the_revision_and_posts_nothing(
        self, records: MemoryRecordStore
    ) -> None:
        channel = SummaryChannel(records=records, timezone=PACIFIC)
        records.put(channel._record(a_summary()))
        posted = channel.republish("SOD-412", WEEK)
        assert posted is not None
        assert posted.comment_id == ""
