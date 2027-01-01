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

import datetime as dt
import logging
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import UsageLimits

from sodbreak.config import DEFAULT_TIMEZONE, load_settings
from sodbreak.forges.base import RepoRef
from sodbreak.forges.workspace import Commit
from sodbreak.jira.client import JiraClient, JiraError, JiraNotFoundError
from sodbreak.jira.summary import (
    CHART_DATE,
    CHART_WIDTH,
    MAX_MILESTONES,
    MIN_BAR_MINUTES,
    SUMMARIZER_ROLE,
    CycleSummary,
    SummaryChannel,
    ask_note,
    author_slug,
    chart_name,
    comment_body,
    commit_note,
    day_digest,
    failed_note,
    gantt_source,
    rebase_note,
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
from sodbreak.models.work import (
    BranchLine,
    CycleNote,
    DayParagraph,
    IssueSummary,
    NoteKind,
    StageBar,
    WorkItem,
)
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import summary_key, work_key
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


OWN_EMAIL = "sodbreak@sodbreak.invalid"
BRANCH = "sodbreak/sod-412/default"
SIBLING = "sodbreak/sod-412/jane"


def a_commit(
    sha: str = "0123456789abcdef0123456789abcdef01234567",
    *,
    author: str = "A Person",
    email: str = "a.person@example.invalid",
    at: dt.datetime = MONDAY,
    subject: str = "fix: by hand",
    branch: str = SIBLING,
) -> Commit:
    """Build one commit as :meth:`WorkspaceManager.issue_commits` would return it.

    :param sha: The full sha.
    :param author: The author name.
    :param email: The author email. sodbreak's own marks the row as sodbreak's.
    :param at: The author date.
    :param subject: The subject line.
    :param branch: The branch the commit was read from.
    :returns: The commit.
    """
    return Commit(
        sha=sha, author=author, email=email, authored_at=at, subject=subject, branch=branch
    )


def a_commit_note(**fields: Any) -> CycleNote:
    """Build one commit row the way the gather does.

    :param fields: Anything :func:`a_commit` takes.
    :returns: The row.
    """
    return commit_note(a_commit(**fields), own_email=OWN_EMAIL)


def store_item(records: MemoryRecordStore, item: WorkItem) -> None:
    """Put one work item in the store, so the channel can read its title and its tips.

    :param records: The store.
    :param item: The item.
    """
    pk, sk = work_key(item.key)
    records.put(
        Record(
            pk=pk, sk=sk, kind=RecordKind.WORK, data=item.model_dump(mode="json"), status="queued"
        )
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
        assert (
            "Week 2026-W52. 2 cycles and 0 commits this week, 11 cycles on this issue to date."
            in body
        )

    def test_one_cycle_reads_as_a_singular(self) -> None:
        assert "1 cycle and 0 commits this week" in comment_body(a_summary())

    def test_commits_are_counted_beside_the_cycles(self) -> None:
        body = comment_body(a_summary(a_note(), a_commit_note()))
        assert "1 cycle and 1 commit this week" in body

    def test_a_day_paragraph_sits_under_its_heading_before_the_rows(self) -> None:
        week = a_summary(paragraphs={"2026-12-21": DayParagraph(text="Monday went well.")})
        body = comment_body(week)
        heading = body.index("h4. Monday 21 December")
        assert heading < body.index("Monday went well.") < body.index("* feat(docs): tidy the page")

    def test_a_day_with_no_paragraph_prints_its_rows_alone(self) -> None:
        body = comment_body(a_summary())
        assert "h4. Monday 21 December\n\n* feat(docs): tidy the page" in body

    def test_the_branches_block_lists_every_branch_in_name_order(self) -> None:
        week = a_summary(
            branches=[
                BranchLine(branch=SIBLING, commits=2, url="https://forge.example.invalid/jane"),
                BranchLine(
                    branch=BRANCH,
                    commits=3,
                    pull_request_url="https://forge.example.invalid/pull/7",
                ),
            ]
        )
        body = comment_body(week)
        assert "*Branches:*" in body
        default = body.index(
            f"* {BRANCH}: 3 commits, [Pull request|https://forge.example.invalid/pull/7]"
        )
        jane = body.index(f"* [{SIBLING}|https://forge.example.invalid/jane]: 2 commits")
        assert default < jane

    def test_no_branches_prints_no_block(self) -> None:
        assert "Branches" not in comment_body(a_summary())

    def test_a_deleted_branch_is_named_without_a_link(self) -> None:
        week = a_summary(branches=[BranchLine(branch=SIBLING, commits=2, deleted=True)])
        assert f"* {SIBLING} (merged and deleted): 2 commits" in comment_body(week)

    def test_a_commit_row_names_the_person_and_the_branch(self) -> None:
        body = comment_body(a_summary(a_commit_note()))
        assert f"* (commit 0123456 by A Person on {SIBLING}) fix: by hand" in body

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
        assert "It edits this comment through week 2026-W52" in body
        assert "a day's paragraph is rewritten until the day closes" in body
        assert f"Days read in {PACIFIC}." in body

    def test_a_week_with_no_notes_still_renders(self) -> None:
        """A stored week with no comment is a week a later cycle can still publish."""
        body = comment_body(IssueSummary(issue_key="SOD-412", week=WEEK, issue_cycles=0))
        assert "0 cycles and 0 commits this week" in body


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

    def test_it_names_the_issue_the_title_and_the_day(
        self, channel: SummaryChannel, records: MemoryRecordStore
    ) -> None:
        store_item(records, an_item())
        found = channel.prompt_for(a_summary(), dt.date(2026, 12, 21), [a_note()])
        assert "Issue: SOD-412" in found
        assert "Title: Document the summary comment" in found
        assert "Day: Monday 21 December 2026" in found

    def test_an_unknown_item_leaves_the_title_empty(self, channel: SummaryChannel) -> None:
        found = channel.prompt_for(a_summary(), dt.date(2026, 12, 21), [a_note()])
        assert "Title: \n" in found

    def test_every_row_kind_reads_as_one_line(self, channel: SummaryChannel) -> None:
        found = channel.prompt_for(a_summary(), dt.date(2026, 12, 21), every_kind())
        assert "- sodbreak cycle delivered: feat(docs): tidy the page" in found
        assert "- sodbreak cycle failed: cy-0002. Reason: the cycle failed" in found
        assert "- you@example.com rejected the work: wrong file" in found
        assert "- you@example.com asked for a report: two issues cover the topic" in found
        assert f"- commit 0123456 by A Person on {SIBLING}: fix: by hand" in found
        assert "- sodbreak rebased the branch: rebased with no conflict, and pushed" in found

    def test_sodbreaks_own_commit_reads_as_sodbreak(self, channel: SummaryChannel) -> None:
        note = a_commit_note(email=OWN_EMAIL, author="sodbreak", branch=BRANCH)
        found = channel.prompt_for(a_summary(), dt.date(2026, 12, 21), [note])
        assert f"- commit 0123456 by sodbreak on {BRANCH}: fix: by hand" in found

    def test_a_pull_request_rides_on_the_cycle_line(self, channel: SummaryChannel) -> None:
        found = channel.prompt_for(
            a_summary(), dt.date(2026, 12, 21), [a_note(url="https://forge.example.invalid/pull/7")]
        )
        assert "(pull request https://forge.example.invalid/pull/7)" in found

    def test_a_day_with_no_rows_says_nothing(self, channel: SummaryChannel) -> None:
        assert "- nothing" in channel.prompt_for(a_summary(), dt.date(2026, 12, 21), [])


class TestTheRole:
    """A deployment that never heard of this feature still gets a summary."""

    async def test_the_configured_role_runs(self, channel: SummaryChannel) -> None:
        channel.limits = LIMITS
        found = await channel.record(a_cycle(), an_item("cy-0001"))
        assert found is not None
        assert found.paragraph_for(dt.date(2026, 12, 21)).text == "The agent rewrote the page."
        assert found.notes[0].body == ""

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
        assert found.paragraph_for(dt.date(2026, 12, 21)).text == "The actor wrote this."
        assert "so the summary runs as 'actor'" in caplog.text

    async def test_no_registry_leaves_no_paragraph_and_keeps_the_headline(
        self, records: MemoryRecordStore
    ) -> None:
        channel = SummaryChannel(records=records, timezone=PACIFIC, limits=LIMITS)
        found = await channel.record(a_cycle(), an_item("cy-0001"), headline="feat(x): a thing")
        assert found is not None
        assert found.paragraph_for(dt.date(2026, 12, 21)).text == ""
        assert found.notes[0].headline == "feat(x): a thing"

    async def test_an_agent_that_cannot_be_built_leaves_no_paragraph(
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
        assert found.paragraph_for(dt.date(2026, 12, 21)).text == ""
        assert "the summarizer could not start" in caplog.text

    async def test_a_raising_model_leaves_no_paragraph(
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
        assert found.paragraph_for(dt.date(2026, 12, 21)).text == ""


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
        assert "2 cycles and 0 commits this week" in body

    async def test_the_running_total_comes_from_the_work_item(
        self, channel: SummaryChannel, api: FakeApi
    ) -> None:
        """The item carries every cycle across every week, so it owns the total."""
        await channel.record(a_cycle(), an_item(*[f"cy-{n}" for n in range(11)]))
        assert "11 cycles on this issue to date" in _body(api)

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

        monkeypatch.setattr("sodbreak.jira.summary.render_chart", boom)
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

    def test_no_git_gathers_nothing(self, settings: Settings, records: MemoryRecordStore) -> None:
        channel = SummaryChannel.from_settings(settings, records=records)
        assert channel.commits_for is None
        assert channel.tips_for is None
        assert channel.branch_url is None

    def test_a_workspace_manager_wires_the_three_reads(
        self, settings: Settings, records: MemoryRecordStore, tmp_path: Path
    ) -> None:
        from sodbreak.forges.workspace import WorkspaceManager

        git = WorkspaceManager(
            ref=RepoRef(kind="github", org="acme", repo="widgets"),
            repo_url="https://github.com/acme/widgets.git",
            mirror_root=tmp_path / "m",
            worktree_root=tmp_path / "w",
        )
        channel = SummaryChannel.from_settings(settings, records=records, git=git)
        assert channel.commits_for == git.issue_commits
        assert channel.tips_for == git.branch_tips
        assert channel.branch_url is not None
        assert channel.branch_url(BRANCH) == f"https://github.com/acme/widgets/tree/{BRANCH}"
        assert channel.own_email == settings.forge.committer_email
        assert channel.branch_prefix == settings.forge.branch_prefix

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
        a_commit_note(at=moment + dt.timedelta(hours=3)),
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
        rebase_note(
            "cy-0003",
            at=moment + dt.timedelta(hours=3),
            headline="rebased with no conflict, and pushed",
        ),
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
        assert "1 cycle and 1 commit this week" in body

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

    def test_a_commit_row_carries_seven_characters_of_sha(self) -> None:
        body = comment_body(a_summary(*every_kind()))
        assert f"* (commit 0123456 by A Person on {SIBLING}) fix: by hand" in body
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
        assert f"    commit-0123456 a-person :milestone, {CHART_DATE} 12:30, 0m" in source
        assert f"    rebase 0003 :milestone, {CHART_DATE} 12:30, 0m" in source

    def test_the_chart_stops_drawing_commits_past_the_cap(self) -> None:
        """Mermaid stacks every milestone on its own line, so a busy week would run off the page."""
        notes = [
            a_commit_note(sha=f"{n:040x}", at=MONDAY + dt.timedelta(minutes=n))
            for n in range(MAX_MILESTONES + 5)
        ]
        source = gantt_source(a_summary(*notes))
        assert source.count(":milestone,") == MAX_MILESTONES
        assert f"commit-{0:07x}" in source
        assert f"commit-{MAX_MILESTONES + 4:07x}" not in source
        assert comment_body(a_summary(*notes)).count("* (commit ") == MAX_MILESTONES + 5

    def test_an_author_slug_is_a_safe_task_name(self) -> None:
        assert author_slug("A. Person (she/her)") == "a-person-she-her"
        assert author_slug("") == "someone"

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

    def test_a_rebase_note_is_one_row_and_carries_no_commit(self) -> None:
        """The gather reads the carried commits off origin at their own time."""
        note = rebase_note("cy-1", at=MONDAY, headline="rebased", reason="", usd=0.5)
        assert note.kind is NoteKind.REBASE
        assert note.sha == ""
        assert note.usd == 0.5

    def test_a_commit_note_sits_at_the_author_time_on_its_branch(self) -> None:
        note = a_commit_note(at=MONDAY + dt.timedelta(hours=2))
        assert note.kind is NoteKind.COMMIT
        assert note.finished_at == MONDAY + dt.timedelta(hours=2)
        assert note.branch == SIBLING
        assert note.cycle_id == SIBLING
        assert note.author == "A Person"
        assert note.own is False

    def test_sodbreaks_own_email_marks_the_row_as_its_own(self) -> None:
        assert a_commit_note(email=OWN_EMAIL.upper()).own is True
        assert a_commit_note(email="").own is False

    def test_a_fingerprint_survives_a_rebase_and_a_key_does_not(self) -> None:
        before = a_commit_note(sha="a" * 40)
        after = a_commit_note(sha="b" * 40)
        assert before.fingerprint() == after.fingerprint()
        assert before.key() != after.key()
        assert a_note().fingerprint() == ""

    def test_a_stored_foreign_commit_reads_as_a_commit(self) -> None:
        """A record from before every commit was gathered spelled the kind the old way."""
        note = CycleNote.model_validate(
            {"cycle_id": "cy-1", "kind": "foreign_commit", "finished_at": MONDAY.isoformat()}
        )
        assert note.kind is NoteKind.COMMIT

    def test_every_row_has_a_distinct_key(self) -> None:
        keys = [note.key() for note in every_kind()]
        assert len(set(keys)) == len(keys)


class TestNotingARow:
    """The channel stores a row the way it stores a cycle, with no model call."""

    async def test_a_row_lands_in_the_week_of_its_moment(self, channel: SummaryChannel) -> None:
        note = rejected_note("cy-0001", by="a@b.c", at=MONDAY, note="wrong")
        stored = await channel.note("SOD-412", note)
        assert stored is not None
        assert stored.week == WEEK
        assert [one.kind for one in stored.notes] == [NoteKind.REJECTED]
        assert channel.get("SOD-412", WEEK) == stored

    async def test_the_same_row_twice_lands_once(self, channel: SummaryChannel) -> None:
        note = rejected_note("cy-0001", by="a@b.c", at=MONDAY, note="wrong")
        await channel.note("SOD-412", note)
        stored = await channel.note("SOD-412", note)
        assert stored is not None
        assert len(stored.notes) == 1

    async def test_a_cycle_and_its_rejection_are_two_rows(
        self, channel: SummaryChannel, api: FakeApi
    ) -> None:
        await channel.record(a_cycle(), an_item("cy-0001"), a_plan(), headline="done")
        stored = await channel.note(
            "SOD-412", rejected_note("cy-0001", by="a@b.c", at=MONDAY, note="wrong")
        )
        assert stored is not None
        assert [one.kind for one in stored.notes] == [NoteKind.CYCLE, NoteKind.REJECTED]
        assert stored.issue_cycles == 1
        assert "(rejected by a@b.c)" in _body(api)

    async def test_two_commit_rows_are_two_rows(self, channel: SummaryChannel) -> None:
        stored = None
        for sha in ("a" * 40, "b" * 40):
            stored = await channel.note("SOD-412", a_commit_note(sha=sha, subject=sha[:1]))
        assert stored is not None
        assert len(stored.notes) == 2

    async def test_a_disabled_channel_writes_nothing(self, records: MemoryRecordStore) -> None:
        channel = SummaryChannel(records=records, enabled=False)
        note = rejected_note("cy-1", by="a", at=MONDAY, note="x")
        assert await channel.note("SOD-412", note) is None
        assert channel.weeks("SOD-412") == []


class TestRepublish:
    """A person asks for one stored week to be posted again."""

    async def test_a_stored_week_is_posted_from_its_rows(
        self, channel: SummaryChannel, records: MemoryRecordStore, api: FakeApi
    ) -> None:
        stored = a_summary(
            a_note("cy-0001"), a_note("cy-0002", finished_at=MONDAY + dt.timedelta(days=1))
        )
        records.put(channel._record(stored))
        posted = await channel.republish("SOD-412", WEEK)
        assert posted is not None
        assert posted.comment_id
        assert posted.revision == 1
        assert len(posted.notes) == 2
        body = _body(api)
        assert summary_marker("SOD-412", WEEK) in body
        assert "2 cycles and 0 commits this week" in body
        again = channel.get("SOD-412", WEEK)
        assert again is not None
        assert again.comment_id == posted.comment_id

    async def test_a_second_post_edits_the_same_comment(
        self, channel: SummaryChannel, records: MemoryRecordStore, api: FakeApi
    ) -> None:
        records.put(channel._record(a_summary()))
        first = await channel.republish("SOD-412", WEEK)
        second = await channel.republish("SOD-412", WEEK)
        assert first is not None and second is not None
        assert second.comment_id == first.comment_id
        assert second.revision == 2
        assert len(api.comments["SOD-412"]) == 1

    async def test_an_unknown_week_is_nothing(self, channel: SummaryChannel, api: FakeApi) -> None:
        assert await channel.republish("SOD-412", "2031-W01") is None
        assert "SOD-412" not in api.comments

    async def test_a_disabled_channel_still_posts_when_asked(
        self, channel: SummaryChannel, records: MemoryRecordStore, api: FakeApi
    ) -> None:
        """A person asked, so ``enabled`` does not apply."""
        channel.enabled = False
        records.put(channel._record(a_summary()))
        assert await channel.republish("SOD-412", WEEK) is not None
        assert len(api.comments["SOD-412"]) == 1

    async def test_no_client_steps_the_revision_and_posts_nothing(
        self, records: MemoryRecordStore
    ) -> None:
        channel = SummaryChannel(records=records, timezone=PACIFIC)
        records.put(channel._record(a_summary()))
        posted = await channel.republish("SOD-412", WEEK)
        assert posted is not None
        assert posted.comment_id == ""

    async def test_a_republish_gathers_the_commits_first(
        self, channel: SummaryChannel, records: MemoryRecordStore, api: FakeApi
    ) -> None:
        """A push nobody told sodbreak about lands on the republish too."""
        records.put(channel._record(a_summary()))
        channel.commits_for = lambda _key: [a_commit(at=MONDAY + dt.timedelta(hours=1))]
        posted = await channel.republish("SOD-412", WEEK)
        assert posted is not None
        assert [note.kind for note in posted.notes] == [NoteKind.CYCLE, NoteKind.COMMIT]
        assert f"(commit 0123456 by A Person on {SIBLING})" in _body(api)


# --- gathering every commit -----------------------------------------------------------------


def scripted_paragraphs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace the model call with one that records each prompt and answers with a count.

    :param monkeypatch: The pytest patcher.
    :returns: The prompts, appended to on every call. Its length is the call count.
    """
    prompts: list[str] = []

    class Run:
        def __init__(self, text: str) -> None:
            self.output = CycleSummary(body=text)

    async def fake(agent: Any, prompt: str, **_kwargs: Any) -> Any:
        prompts.append(prompt)
        return Run(f"Paragraph {len(prompts)}.")

    monkeypatch.setattr("sodbreak.jira.summary.run_agent", fake)
    return prompts


class TestGatheringCommits:
    """Every commit on every branch of the issue becomes a row at its own moment."""

    async def test_commits_land_in_the_week_and_day_of_their_author_time(
        self, channel: SummaryChannel
    ) -> None:
        channel.commits_for = lambda _key: [
            a_commit(sha="a" * 40, at=MONDAY, subject="one"),
            a_commit(sha="b" * 40, at=MONDAY + dt.timedelta(days=8), subject="two"),
        ]
        await channel.record(a_cycle(), an_item("cy-0001"))
        weeks = {week.week: week for week in channel.weeks("SOD-412")}
        assert set(weeks) == {WEEK, "2026-W53"}
        assert [note.headline for note in weeks[WEEK].notes if note.kind is NoteKind.COMMIT] == [
            "one"
        ]
        assert [note.headline for note in weeks["2026-W53"].notes] == ["two"]

    async def test_a_commit_the_week_holds_is_not_added_twice(
        self, channel: SummaryChannel
    ) -> None:
        channel.commits_for = lambda _key: [a_commit()]
        await channel.record(a_cycle("cy-0001"), an_item("cy-0001"))
        found = await channel.record(
            a_cycle("cy-0002", finished_at=MONDAY + dt.timedelta(hours=1)),
            an_item("cy-0001", "cy-0002"),
        )
        assert found is not None
        assert sum(1 for note in found.notes if note.kind is NoteKind.COMMIT) == 1

    async def test_a_rebased_commit_replaces_its_sha_rather_than_doubling(
        self, channel: SummaryChannel
    ) -> None:
        channel.commits_for = lambda _key: [a_commit(sha="a" * 40)]
        await channel.record(a_cycle("cy-0001"), an_item("cy-0001"))
        channel.commits_for = lambda _key: [a_commit(sha="b" * 40)]
        found = await channel.record(
            a_cycle("cy-0002", finished_at=MONDAY + dt.timedelta(hours=1)),
            an_item("cy-0001", "cy-0002"),
        )
        assert found is not None
        commits = [note for note in found.notes if note.kind is NoteKind.COMMIT]
        assert [note.sha for note in commits] == ["b" * 40]

    async def test_sodbreaks_own_commit_is_marked_and_a_persons_is_not(
        self, channel: SummaryChannel
    ) -> None:
        channel.own_email = OWN_EMAIL
        channel.commits_for = lambda _key: [
            a_commit(sha="a" * 40, email=OWN_EMAIL, author="sodbreak", branch=BRANCH),
            a_commit(sha="b" * 40),
        ]
        found = await channel.record(a_cycle(), an_item("cy-0001"))
        assert found is not None
        own = {note.sha[:1]: note.own for note in found.notes if note.kind is NoteKind.COMMIT}
        assert own == {"a": True, "b": False}

    async def test_the_branches_block_counts_each_branch_and_links_the_pull_request(
        self, channel: SummaryChannel, api: FakeApi
    ) -> None:
        channel.branch_url = lambda branch: f"https://forge.example.invalid/tree/{branch}"
        channel.commits_for = lambda _key: [
            a_commit(sha="a" * 40, branch=BRANCH, email=OWN_EMAIL),
            a_commit(sha="b" * 40, branch=BRANCH, email=OWN_EMAIL),
            a_commit(sha="c" * 40, branch=SIBLING),
        ]
        cycle = a_cycle(url="https://forge.example.invalid/pull/7")
        cycle.branch = BRANCH
        found = await channel.record(cycle, an_item("cy-0001"))
        assert found is not None
        assert [(line.branch, line.commits) for line in found.sorted_branches()] == [
            (BRANCH, 2),
            (SIBLING, 1),
        ]
        body = _body(api)
        assert (
            f"* [{BRANCH}|https://forge.example.invalid/tree/{BRANCH}]: 2 commits, "
            "[Pull request|https://forge.example.invalid/pull/7]"
        ) in body
        assert f"* [{SIBLING}|https://forge.example.invalid/tree/{SIBLING}]: 1 commit" in body

    async def test_a_deleted_branch_gets_no_forge_link(self, channel: SummaryChannel) -> None:
        channel.branch_url = lambda branch: f"https://forge.example.invalid/tree/{branch}"
        channel.commits_for = lambda _key: [
            a_commit(sha="a" * 40, branch=BRANCH, email=OWN_EMAIL),
            Commit(
                sha="b" * 40,
                author="A Person",
                email="a@example.invalid",
                authored_at=MONDAY,
                subject="fix: gone",
                branch="sodbreak/sod-412/gone",
                branch_deleted=True,
            ),
        ]
        found = await channel.record(a_cycle(), an_item("cy-0001"))
        assert found is not None
        lines = {line.branch: line for line in found.branches}
        assert lines[BRANCH].url and lines[BRANCH].deleted is False
        assert lines["sodbreak/sod-412/gone"].url == ""
        assert lines["sodbreak/sod-412/gone"].deleted is True

    async def test_a_week_started_for_an_old_commit_counts_the_cycles_before_it(
        self, channel: SummaryChannel
    ) -> None:
        """The header must not read as if no cycle had ever run."""
        await channel.record(a_cycle(), an_item("cy-0001"))
        channel.commits_for = lambda _key: [a_commit(at=MONDAY + dt.timedelta(days=8))]
        await channel.record(
            a_cycle("cy-0002", finished_at=MONDAY + dt.timedelta(days=15)),
            an_item("cy-0001", "cy-0002"),
        )
        between = channel.get("SOD-412", "2026-W53")
        assert between is not None
        assert between.issue_cycles == 1
        assert [note.kind for note in between.notes] == [NoteKind.COMMIT]

    async def test_a_commit_with_no_author_time_is_skipped(self, channel: SummaryChannel) -> None:
        channel.commits_for = lambda _key: [Commit(sha="a" * 40, subject="undated")]
        found = await channel.record(a_cycle(), an_item("cy-0001"))
        assert found is not None
        assert [note.kind for note in found.notes] == [NoteKind.CYCLE]

    async def test_a_git_fault_changes_nothing_and_the_row_still_posts(
        self, channel: SummaryChannel, api: FakeApi, caplog: pytest.LogCaptureFixture
    ) -> None:
        def boom(_key: str) -> list[Commit]:
            raise RuntimeError("the mirror is gone")

        channel.commits_for = boom
        with caplog.at_level(logging.ERROR, logger="sodbreak.jira.summary"):
            found = await channel.record(a_cycle(), an_item("cy-0001"))
        assert found is not None
        assert [note.kind for note in found.notes] == [NoteKind.CYCLE]
        assert len(api.added) == 1
        assert "could not be read" in caplog.text


class TestTheDayParagraph:
    """One paragraph per day, rewritten while the day runs, closed the day after."""

    async def test_todays_paragraph_is_rewritten_only_when_its_rows_change(
        self, channel: SummaryChannel, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        prompts = scripted_paragraphs(monkeypatch)
        channel.limits = LIMITS
        channel.clock = lambda: MONDAY + dt.timedelta(hours=1)
        first = await channel.record(a_cycle("cy-0001"), an_item("cy-0001"))
        assert first is not None
        assert first.paragraph_for(dt.date(2026, 12, 21)).text == "Paragraph 1."
        assert first.paragraph_for(dt.date(2026, 12, 21)).final is False
        # A republish with no new row pays nothing.
        again = await channel.republish("SOD-412", WEEK)
        assert again is not None
        assert again.paragraph_for(dt.date(2026, 12, 21)).text == "Paragraph 1."
        assert len(prompts) == 1
        # A new row on the same day rewrites it.
        second = await channel.record(
            a_cycle("cy-0002", finished_at=MONDAY + dt.timedelta(minutes=30)),
            an_item("cy-0001", "cy-0002"),
        )
        assert second is not None
        assert second.paragraph_for(dt.date(2026, 12, 21)).text == "Paragraph 2."
        assert len(prompts) == 2

    async def test_yesterday_closes_once_on_the_first_publish_after_midnight(
        self, channel: SummaryChannel, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        prompts = scripted_paragraphs(monkeypatch)
        channel.limits = LIMITS
        channel.clock = lambda: MONDAY + dt.timedelta(hours=1)
        await channel.record(a_cycle("cy-0001"), an_item("cy-0001"))
        # Tuesday. A row on Tuesday rewrites Monday once more and closes it.
        channel.clock = lambda: MONDAY + dt.timedelta(days=1, hours=1)
        tuesday = a_cycle("cy-0002", finished_at=MONDAY + dt.timedelta(days=1))
        found = await channel.record(tuesday, an_item("cy-0001", "cy-0002"))
        assert found is not None
        monday = found.paragraph_for(dt.date(2026, 12, 21))
        assert monday.final is True
        assert monday.text == "Paragraph 2."
        assert found.paragraph_for(dt.date(2026, 12, 22)).text == "Paragraph 3."
        assert len(prompts) == 3
        # Another Tuesday row touches Tuesday alone.
        later = a_cycle("cy-0003", finished_at=MONDAY + dt.timedelta(days=1, minutes=30))
        found = await channel.record(later, an_item("cy-0001", "cy-0002", "cy-0003"))
        assert found is not None
        assert found.paragraph_for(dt.date(2026, 12, 21)).text == "Paragraph 2."
        assert found.paragraph_for(dt.date(2026, 12, 22)).text == "Paragraph 4."
        assert len(prompts) == 4

    async def test_a_closed_day_still_takes_a_late_row_and_keeps_its_words(
        self, channel: SummaryChannel, monkeypatch: pytest.MonkeyPatch, api: FakeApi
    ) -> None:
        prompts = scripted_paragraphs(monkeypatch)
        channel.limits = LIMITS
        channel.clock = lambda: MONDAY + dt.timedelta(days=1, hours=1)
        await channel.record(a_cycle("cy-0001"), an_item("cy-0001"))
        assert len(prompts) == 1
        channel.commits_for = lambda _key: [a_commit(at=MONDAY + dt.timedelta(hours=2))]
        found = await channel.republish("SOD-412", WEEK)
        assert found is not None
        assert [note.kind for note in found.notes] == [NoteKind.CYCLE, NoteKind.COMMIT]
        assert found.paragraph_for(dt.date(2026, 12, 21)).text == "Paragraph 1."
        assert len(prompts) == 1
        assert "(commit 0123456 by A Person" in _body(api)

    async def test_a_republish_keeps_every_closed_paragraph(
        self, channel: SummaryChannel, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        prompts = scripted_paragraphs(monkeypatch)
        channel.limits = LIMITS
        channel.clock = lambda: MONDAY + dt.timedelta(days=9)
        await channel.record(a_cycle("cy-0001"), an_item("cy-0001"))
        assert len(prompts) == 1
        found = await channel.republish("SOD-412", WEEK)
        assert found is not None
        assert found.paragraph_for(dt.date(2026, 12, 21)).final is True
        assert len(prompts) == 1

    async def test_a_week_of_seven_days_carries_seven_paragraphs(
        self, channel: SummaryChannel, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scripted_paragraphs(monkeypatch)
        channel.limits = LIMITS
        channel.clock = lambda: MONDAY + dt.timedelta(days=9)
        notes = [
            rejected_note(f"cy-{n}", by="a@b.c", at=MONDAY + dt.timedelta(days=n), note=f"day {n}")
            for n in range(7)
        ]
        found = None
        for note in notes:
            found = await channel.note("SOD-412", note)
        assert found is not None
        assert len(found.paragraphs) == 7
        assert all(paragraph.final for paragraph in found.paragraphs.values())

    async def test_no_model_leaves_every_paragraph_empty_and_still_closes_the_day(
        self, channel: SummaryChannel
    ) -> None:
        channel.clock = lambda: MONDAY + dt.timedelta(days=1)
        found = await channel.record(a_cycle(), an_item("cy-0001"))
        assert found is not None
        monday = found.paragraph_for(dt.date(2026, 12, 21))
        assert monday.text == ""
        assert monday.final is True

    def test_the_digest_ignores_the_order_of_the_rows(self) -> None:
        rows = every_kind()
        assert day_digest(rows) == day_digest(list(reversed(rows)))
        assert day_digest(rows) != day_digest(rows[:-1])


class TestTheSweep:
    """The groom reads origin for every issue and closes yesterday's paragraphs."""

    @pytest.fixture
    def swept(self, channel: SummaryChannel, records: MemoryRecordStore) -> SummaryChannel:
        """Give the channel a git that answers with one sibling branch.

        :param channel: The channel under test.
        :param records: The store, which gets the work item.
        :returns: The channel.
        """
        store_item(records, an_item("cy-0001"))
        channel.tips_for = lambda: {SIBLING: "0123456789abcdef0123456789abcdef01234567"}
        channel.commits_for = lambda _key: [a_commit()]
        channel.clock = lambda: MONDAY + dt.timedelta(hours=1)
        return channel

    async def test_moved_tips_gather_the_issue_and_are_written_back(
        self, swept: SummaryChannel, records: MemoryRecordStore
    ) -> None:
        report = await swept.sweep([an_item("cy-0001")])
        assert report.gathered == ["SOD-412"]
        week = swept.get("SOD-412", WEEK)
        assert week is not None
        assert [note.kind for note in week.notes] == [NoteKind.COMMIT]
        stored = WorkItem.model_validate(records.get(*work_key("SOD-412")).data)
        assert stored.branch_tips == {SIBLING: "0123456789abcdef0123456789abcdef01234567"}

    async def test_unmoved_tips_read_no_log(self, swept: SummaryChannel) -> None:
        calls: list[str] = []

        def counting(key: str) -> list[Commit]:
            calls.append(key)
            return [a_commit()]

        swept.commits_for = counting
        item = an_item("cy-0001").model_copy(
            update={"branch_tips": {SIBLING: "0123456789abcdef0123456789abcdef01234567"}}
        )
        report = await swept.sweep([item])
        assert report.gathered == []
        assert calls == []

    async def test_a_branch_of_another_issue_is_not_this_issues(
        self, swept: SummaryChannel
    ) -> None:
        swept.tips_for = lambda: {"sodbreak/sod-999/default": "f" * 40}
        report = await swept.sweep([an_item("cy-0001")])
        assert report.gathered == []
        assert swept.weeks("SOD-412") == []

    async def test_yesterday_closes_even_when_nothing_else_happened(
        self, swept: SummaryChannel, monkeypatch: pytest.MonkeyPatch, api: FakeApi
    ) -> None:
        prompts = scripted_paragraphs(monkeypatch)
        swept.limits = LIMITS
        swept.tips_for = None
        swept.commits_for = None
        await swept.record(a_cycle(), an_item("cy-0001"))
        assert len(prompts) == 1
        swept.clock = lambda: MONDAY + dt.timedelta(days=1, hours=1)
        report = await swept.sweep([an_item("cy-0001")])
        assert report.closed == [("SOD-412", WEEK)]
        assert len(prompts) == 2
        week = swept.get("SOD-412", WEEK)
        assert week is not None
        assert week.paragraph_for(dt.date(2026, 12, 21)).final is True
        assert len(api.edited) == 1
        # Nothing is due the second time.
        again = await swept.sweep([an_item("cy-0001")])
        assert again.closed == []

    async def test_an_old_week_is_left_alone(self, swept: SummaryChannel) -> None:
        swept.tips_for = None
        swept.commits_for = None
        await swept.record(a_cycle(), an_item("cy-0001"))
        swept.clock = lambda: MONDAY + dt.timedelta(days=30)
        report = await swept.sweep([an_item("cy-0001")])
        assert report.closed == []

    async def test_a_disabled_channel_sweeps_nothing(self, swept: SummaryChannel) -> None:
        swept.enabled = False
        report = await swept.sweep([an_item("cy-0001")])
        assert report.gathered == [] and report.closed == []

    async def test_a_listing_fault_is_reported_and_the_closing_still_runs(
        self, swept: SummaryChannel
    ) -> None:
        def boom() -> dict[str, str]:
            raise RuntimeError("origin is down")

        swept.tips_for = boom
        report = await swept.sweep([an_item("cy-0001")])
        assert report.errors == ["origin could not be listed: origin is down"]
        assert "1 failed" in report.summarize()

    async def test_one_issues_fault_does_not_stop_the_next(self, swept: SummaryChannel) -> None:
        def boom(key: str) -> list[Commit]:
            if key == "SOD-412":
                raise RuntimeError("no")
            return [a_commit(branch="sodbreak/sod-7/jane")]

        swept.commits_for = boom
        swept.tips_for = lambda: {SIBLING: "a" * 40, "sodbreak/sod-7/jane": "b" * 40}
        other = WorkItem(key="SOD-7", summary="other")
        report = await swept.sweep([an_item("cy-0001"), other])
        # The gather logs its own fault and keeps the rows, so neither issue errors here.
        assert report.errors == []
        assert report.gathered == ["SOD-412", "SOD-7"]
