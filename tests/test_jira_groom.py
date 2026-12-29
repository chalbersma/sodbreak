"""Tests for the issue sodbreak files against a failing maturity target.

Three properties carry the design, and each one gets its own class.

**The draft is pure.** :func:`~sodbreak.jira.groom.draft_for` reads a target and a verdict
and nothing else, so the preview on the targets page and the filed issue are the same bytes.
A test builds both by hand and reads the whole description.

**The flag is the gate.** ``jira.auto_file_framework`` is off by default, so a groom over a
failing scorecard writes drafts and makes no create call. That is the check the request asks
for most directly.

**A repeat files nothing.** The duplicate check runs on a label rather than on the record,
so a hand written ticket, a create whose answer was lost, and a closed issue all settle the
record without a second issue appearing.

:class:`~test_jira_client.FakeApi` arrives from the client tests rather than from a second
copy here, exactly as it does in ``tests/test_jira_queue.py``.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any

import pytest
import time_machine

from sodbreak.config import load_settings
from sodbreak.jira.client import JiraClient, JiraError
from sodbreak.jira.groom import MAX_SUMMARY, GroomChannel, TicketDraft, draft_for
from sodbreak.jira.queries import framework_label
from sodbreak.jira.queue import WorkQueue
from sodbreak.models.council import Citation, ComplianceStatus, Verdict
from sodbreak.models.score import ProjectState
from sodbreak.models.target import EvidenceSpec, Target
from sodbreak.models.work import FrameworkTicket, TicketState
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import project_key, target_state_key, ticket_key, work_key
from sodbreak.storage.memory import MemoryRecordStore
from sodbreak.targets.registry import TargetRegistry
from test_jira_client import FakeApi

if TYPE_CHECKING:
    from pathlib import Path

    from sodbreak.config import Settings

#: The project the tests score.
PROJECT_ID = "sodbreak"

#: The Jira coordinates every test uses. The epic is the documented example and no real one.
PROJECT_KEY = "ABC"
EPIC = "ABC-12"
FRAMEWORK_TYPE = "Task"

#: The target that fails in every test below.
TARGET_ID = "demo-logging"

#: A fixed moment, so a refile window has something to measure from.
NOW = dt.datetime(2026, 12, 28, 10, 0, tzinfo=dt.UTC)


def make_target(target_id: str = TARGET_ID, *, maturity: int = 1) -> Target:
    """Build one target with a readable rubric.

    :param target_id: The target id.
    :param maturity: The maturity that activates it.
    :returns: The target.
    """
    return Target(
        id=target_id,
        title=f"The {target_id} target",
        description="Every module reaches one configured logger.",
        maturity=maturity,
        evidence=EvidenceSpec(globs=["src/*.py"]),
        rubric={
            1: "no module logs at all",
            2: "one module logs",
            3: "some modules log",
            4: "most modules log through one logger",
            5: "every module logs through one logger",
        },
        body="## Intent\n\nLook for a configured logger.\n",
    )


def make_verdict(target_id: str = TARGET_ID, *, level: int = 2) -> Verdict:
    """Build one failing verdict with a reason, two recommendations, and two citations.

    :param target_id: The target the verdict covers.
    :param level: The rubric level the council landed on.
    :returns: The verdict.
    """
    return Verdict(
        target_id=target_id,
        council_id="council-1",
        cycle_id="cycle-1",
        level=level,
        status=ComplianceStatus.FAIL,
        reason="Two modules print to standard output rather than logging.",
        recommendations=["Build one logger in the package init.", "Replace every print call."],
        citations=[
            Citation(path="src/sodbreak/web/app.py", line=42, quote="print(found)"),
            Citation(path="src/sodbreak/cli/main.py"),
        ],
    )


def make_settings(no_config_file: Path, **jira: Any) -> Settings:
    """Build settings holding the Jira coordinates the groom needs.

    :param no_config_file: The fixture that stops a local file from leaking in.
    :param jira: Values that replace the defaults in the ``[jira]`` section.
    :returns: The settings.
    """
    del no_config_file
    section: dict[str, Any] = {
        "project_key": PROJECT_KEY,
        "epic": EPIC,
        "framework_type": FRAMEWORK_TYPE,
    }
    section.update(jira)
    return load_settings(None, jira=section, project={"id": PROJECT_ID, "maturity": 3})


def seed_failing(records: MemoryRecordStore, verdict: Verdict) -> None:
    """Write one failing verdict into the project partition.

    The loop writes the latest verdict into the target state record, so the groom reads it
    from there rather than from a cycle.

    :param records: The store.
    :param verdict: The verdict.
    """
    pk, sk = target_state_key(PROJECT_ID, verdict.target_id)
    records.put(
        Record(pk=pk, sk=sk, kind=RecordKind.TARGET_STATE, data=verdict.model_dump(mode="json"))
    )


def an_issue_with(key: str, *, label: str, category: str = "new", **fields: Any) -> dict[str, Any]:
    """Build one raw Jira issue carrying a framework label.

    :param key: The issue key.
    :param label: The label that binds it to a target.
    :param category: The status category key, which is ``new`` or ``done``.
    :param fields: Field values that replace the defaults.
    :returns: The issue object.
    """
    base: dict[str, Any] = {
        "summary": "The demo-logging target: raise level 2 to level 4",
        "description": "sodbreak filed this issue.",
        "issuetype": {"name": FRAMEWORK_TYPE},
        "labels": [label],
        "status": {"name": "To Do", "statusCategory": {"key": category}},
        "parent": {"key": EPIC},
    }
    base.update(fields)
    return {"key": key, "fields": base}


@pytest.fixture
def records() -> MemoryRecordStore:
    """Build an empty record store.

    :returns: The store.
    """
    return MemoryRecordStore()


@pytest.fixture
def api() -> FakeApi:
    """Build the fake Jira API.

    :returns: The fake.
    """
    return FakeApi()


@pytest.fixture
def registry() -> TargetRegistry:
    """Build a library holding the one failing target and one passing sibling.

    :returns: The registry.
    """
    return TargetRegistry([make_target(), make_target("demo-second", maturity=1)])


def build(
    records: MemoryRecordStore,
    api: FakeApi,
    registry: TargetRegistry | None,
    settings: Settings,
) -> GroomChannel:
    """Build a channel that reaches the fake Jira.

    :param records: The record store.
    :param api: The fake API.
    :param registry: The target library, or ``None``.
    :param settings: The resolved settings.
    :returns: The channel.
    """
    client = JiraClient(url="https://jira.example.invalid", api=api, _epic=EPIC)
    queue = WorkQueue(client=client, records=records)
    return GroomChannel.from_settings(settings, records=records, queue=queue, targets=registry)


class TestTheDraft:
    """The draft is composed from facts, so two calls return the same bytes."""

    def test_the_draft_carries_the_jira_coordinates(self, no_config_file: Path) -> None:
        draft = draft_for(
            make_target(), make_verdict(), settings=make_settings(no_config_file), pass_level=4
        )
        assert draft.project_key == PROJECT_KEY
        assert draft.parent == EPIC
        assert draft.issue_type == FRAMEWORK_TYPE
        assert draft.labels == (framework_label(TARGET_ID),)

    def test_the_summary_names_the_move(self, no_config_file: Path) -> None:
        draft = draft_for(
            make_target(), make_verdict(), settings=make_settings(no_config_file), pass_level=4
        )
        assert draft.summary == "The demo-logging target: raise level 2 to level 4"

    def test_a_long_title_is_cut_to_what_jira_takes(self, no_config_file: Path) -> None:
        """Jira refuses a longer summary, so the draft has to cut it rather than fail."""
        target = make_target()
        long_title = target.model_copy(update={"title": "x" * 400})
        draft = draft_for(
            long_title, make_verdict(), settings=make_settings(no_config_file), pass_level=4
        )
        assert len(draft.summary) == MAX_SUMMARY

    def test_the_description_holds_both_rubric_anchors(self, no_config_file: Path) -> None:
        """The current anchor says where the project stands and the pass anchor is the goal."""
        draft = draft_for(
            make_target(), make_verdict(), settings=make_settings(no_config_file), pass_level=4
        )
        assert "*Level 2:* one module logs" in draft.description
        assert "*Level 4:* most modules log through one logger" in draft.description

    def test_the_description_holds_the_whole_verdict(self, no_config_file: Path) -> None:
        verdict = make_verdict()
        draft = draft_for(
            make_target(), verdict, settings=make_settings(no_config_file), pass_level=4
        )
        assert verdict.reason in draft.description
        for text in verdict.recommendations:
            assert f"# {text}" in draft.description
        assert "{{src/sodbreak/web/app.py:42}}" in draft.description
        assert "print(found)" in draft.description
        assert "{{src/sodbreak/cli/main.py}}" in draft.description

    def test_the_footer_names_the_label(self, no_config_file: Path) -> None:
        """A person reading the issue has to learn what the label does."""
        draft = draft_for(
            make_target(), make_verdict(), settings=make_settings(no_config_file), pass_level=4
        )
        assert f"{{{{{framework_label(TARGET_ID)}}}}}" in draft.description

    def test_two_calls_return_the_same_bytes(self, no_config_file: Path) -> None:
        """The preview and the filed issue are one function of two records, or they differ."""
        settings = make_settings(no_config_file)
        first = draft_for(make_target(), make_verdict(), settings=settings, pass_level=4)
        second = draft_for(make_target(), make_verdict(), settings=settings, pass_level=4)
        assert first == second

    def test_the_draft_is_frozen(self, no_config_file: Path) -> None:
        draft = draft_for(
            make_target(), make_verdict(), settings=make_settings(no_config_file), pass_level=4
        )
        with pytest.raises(ValueError, match="frozen"):
            draft.summary = "something else"

    def test_the_fields_name_the_project_the_type_and_the_parent(
        self, no_config_file: Path
    ) -> None:
        draft = draft_for(
            make_target(), make_verdict(), settings=make_settings(no_config_file), pass_level=4
        )
        fields = draft.fields()
        assert fields["project"] == {"key": PROJECT_KEY}
        assert fields["issuetype"] == {"name": FRAMEWORK_TYPE}
        assert fields["parent"] == {"key": EPIC}
        assert fields["labels"] == [framework_label(TARGET_ID)]

    def test_a_complete_draft_is_missing_nothing(self, no_config_file: Path) -> None:
        draft = draft_for(
            make_target(), make_verdict(), settings=make_settings(no_config_file), pass_level=4
        )
        assert draft.missing() == ""

    @pytest.mark.parametrize(
        ("absent", "named"),
        [
            ("project_key", "jira.project_key"),
            ("epic", "jira.epic"),
            ("framework_type", "jira.framework_type"),
        ],
    )
    def test_an_absent_setting_is_named(
        self, absent: str, named: str, no_config_file: Path
    ) -> None:
        """An empty issue type files nothing, and the message has to say which one is empty."""
        settings = make_settings(no_config_file, **{absent: ""})
        draft = draft_for(make_target(), make_verdict(), settings=settings, pass_level=4)
        assert named in draft.missing()


class TestWhatFails:
    """The groom reads the scorecard, and only an active failing target reaches a draft."""

    def test_a_failing_target_is_found(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        no_config_file: Path,
    ) -> None:
        seed_failing(records, make_verdict())
        channel = build(records, api, registry, make_settings(no_config_file))
        assert [verdict.target_id for verdict in channel.failing()] == [TARGET_ID]

    def test_a_passing_target_is_not(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        no_config_file: Path,
    ) -> None:
        seed_failing(records, make_verdict(level=5))
        channel = build(records, api, registry, make_settings(no_config_file))
        assert channel.failing() == []

    def test_a_target_above_the_project_maturity_is_not(
        self, records: MemoryRecordStore, api: FakeApi, no_config_file: Path
    ) -> None:
        """A target the project has not reached is not yet work, whatever it scored."""
        seed_failing(records, make_verdict())
        registry = TargetRegistry([make_target(maturity=9)])
        channel = build(records, api, registry, make_settings(no_config_file))
        assert channel.failing() == []

    def test_the_stored_maturity_wins_over_the_configured_one(
        self, records: MemoryRecordStore, api: FakeApi, no_config_file: Path
    ) -> None:
        """The project record is what the loop promotes, so it is the live answer."""
        seed_failing(records, make_verdict())
        pk, sk = project_key(PROJECT_ID)
        state = ProjectState(project_id=PROJECT_ID, maturity=9)
        records.put(
            Record(pk=pk, sk=sk, kind=RecordKind.PROJECT, data=state.model_dump(mode="json"))
        )
        registry = TargetRegistry([make_target(maturity=9)])
        channel = build(records, api, registry, make_settings(no_config_file))
        assert channel.maturity() == 9
        assert [verdict.target_id for verdict in channel.failing()] == [TARGET_ID]

    def test_a_target_the_library_dropped_is_not(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        no_config_file: Path,
    ) -> None:
        """A retired target leaves a state record behind, and it is no longer work."""
        seed_failing(records, make_verdict("gone-target"))
        channel = build(records, api, registry, make_settings(no_config_file))
        assert channel.failing() == []

    def test_no_library_names_nothing(
        self, records: MemoryRecordStore, api: FakeApi, no_config_file: Path
    ) -> None:
        seed_failing(records, make_verdict())
        channel = build(records, api, None, make_settings(no_config_file))
        assert channel.failing() == []
        assert channel.run_once().notes == [
            "No target library is loaded, so sodbreak drafted nothing."
        ]


class TestTheFlagIsTheGate:
    """``jira.auto_file_framework`` is the whole difference between a draft and a filing."""

    def test_the_default_drafts_and_files_nothing(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        no_config_file: Path,
    ) -> None:
        seed_failing(records, make_verdict())
        channel = build(records, api, registry, make_settings(no_config_file))
        report = channel.run_once()
        assert report.failing == 1
        assert report.drafted == [TARGET_ID]
        assert report.filed == []
        assert api.created == []
        assert channel.get(TARGET_ID) is None

    def test_the_default_says_why_it_filed_nothing(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        no_config_file: Path,
    ) -> None:
        """A draft waiting on a setting and a draft waiting on a person read the same.

        That cost hours once. The flag was set in a shell, the host resolved it, and
        `compose.yaml` forwarded no such name, so every pass reported a draft and the log
        gave no reason to look at the container environment.
        """
        seed_failing(records, make_verdict())
        channel = build(records, api, registry, make_settings(no_config_file))
        report = channel.run_once()
        assert len(report.notes) == 1
        assert "jira.auto_file_framework is off" in report.notes[0]
        assert "SODBREAK_JIRA_AUTO_FILE_FRAMEWORK=true" in report.notes[0]

    def test_the_flag_leaves_the_note_out(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        no_config_file: Path,
    ) -> None:
        """A groom that files needs no explanation of why it did not."""
        seed_failing(records, make_verdict())
        settings = make_settings(no_config_file, auto_file_framework=True)
        report = build(records, api, registry, settings).run_once()
        assert report.notes == []

    def test_the_flag_files_the_issue(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        no_config_file: Path,
    ) -> None:
        seed_failing(records, make_verdict())
        settings = make_settings(no_config_file, auto_file_framework=True)
        channel = build(records, api, registry, settings)
        report = channel.run_once()
        assert len(api.created) == 1
        assert api.created[0]["labels"] == [framework_label(TARGET_ID)]
        assert report.filed == [f"{PROJECT_KEY}-401"]
        ticket = channel.get(TARGET_ID)
        assert ticket is not None
        assert ticket.state is TicketState.FILED
        assert ticket.issue_key == f"{PROJECT_KEY}-401"

    def test_a_requested_ticket_files_without_the_flag(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        no_config_file: Path,
    ) -> None:
        """The button is the other route in, and it needs no flag."""
        seed_failing(records, make_verdict())
        channel = build(records, api, registry, make_settings(no_config_file))
        channel.request(TARGET_ID, by="alex")
        report = channel.run_once()
        assert len(api.created) == 1
        assert report.filed == [f"{PROJECT_KEY}-401"]

    def test_a_dry_run_writes_nothing(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        no_config_file: Path,
    ) -> None:
        seed_failing(records, make_verdict())
        settings = make_settings(no_config_file, auto_file_framework=True)
        channel = build(records, api, registry, settings)
        report = channel.run_once(dry_run=True)
        assert report.would_file == [TARGET_ID]
        assert api.created == []
        assert channel.get(TARGET_ID) is None

    def test_a_filed_issue_starts_at_once(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        no_config_file: Path,
    ) -> None:
        """The start delay exists for an issue a person keeps editing, and sodbreak does not."""
        seed_failing(records, make_verdict())
        settings = make_settings(no_config_file, auto_file_framework=True)
        channel = build(records, api, registry, settings)
        channel.run_once()
        pk, sk = work_key(f"{PROJECT_KEY}-401")
        held = records.get(pk, sk)
        assert held is not None
        assert held.data["skip_start_delay"] is True


class TestTheCap:
    """A board with every slot filled is a board nobody reads."""

    def test_the_cap_stops_the_pass(
        self, records: MemoryRecordStore, api: FakeApi, no_config_file: Path
    ) -> None:
        targets = [make_target(f"demo-{index}") for index in range(5)]
        for target in targets:
            seed_failing(records, make_verdict(target.id))
        settings = make_settings(no_config_file, auto_file_framework=True, max_framework_issues=3)
        channel = build(records, api, TargetRegistry(targets), settings)
        report = channel.run_once()
        assert len(report.filed) == 3
        assert len(api.created) == 3
        assert any("open framework issues" in note for note in report.notes)

    def test_an_issue_somebody_else_filed_counts_toward_it(
        self, records: MemoryRecordStore, api: FakeApi, no_config_file: Path
    ) -> None:
        """A hand written ticket holds a slot, because the label is what binds it."""
        targets = [make_target(f"demo-{index}") for index in range(3)]
        for target in targets:
            seed_failing(records, make_verdict(target.id))
        api.pages = [
            {"issues": [an_issue_with("ABC-90", label=framework_label("demo-0"))], "total": 1},
            {"issues": [], "total": 0},
            {"issues": [], "total": 0},
        ]
        settings = make_settings(no_config_file, auto_file_framework=True, max_framework_issues=1)
        channel = build(records, api, TargetRegistry(targets), settings)
        report = channel.run_once()
        assert api.created == []
        assert report.filed == []
        assert any("open framework issues" in note for note in report.notes)


class TestARepeatFilesNothing:
    """The duplicate check runs on the label, so the record is never the only account."""

    def test_a_second_pass_files_no_second_issue(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        no_config_file: Path,
    ) -> None:
        seed_failing(records, make_verdict())
        settings = make_settings(no_config_file, auto_file_framework=True)
        channel = build(records, api, registry, settings)
        channel.run_once()
        api.pages = [
            {
                "issues": [an_issue_with(f"{PROJECT_KEY}-401", label=framework_label(TARGET_ID))],
                "total": 1,
            }
        ]
        channel.run_once()
        assert len(api.created) == 1

    def test_a_lost_answer_settles_the_record(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        no_config_file: Path,
    ) -> None:
        """The create landed and the answer did not, so the label is the only evidence left."""
        seed_failing(records, make_verdict())
        api.pages = [
            {"issues": [an_issue_with("ABC-77", label=framework_label(TARGET_ID))], "total": 1}
        ]
        settings = make_settings(no_config_file, auto_file_framework=True)
        channel = build(records, api, registry, settings)
        report = channel.run_once()
        assert api.created == []
        assert report.filed == []
        ticket = channel.get(TARGET_ID)
        assert ticket is not None
        assert ticket.state is TicketState.FILED
        assert ticket.issue_key == "ABC-77"

    def test_a_failed_duplicate_check_files_nothing(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        no_config_file: Path,
    ) -> None:
        """A create on an unreadable board could duplicate, so the pass reports and stops."""

        def refuse(*args: Any, **kwargs: Any) -> Any:
            raise JiraError("the search failed")

        seed_failing(records, make_verdict())
        settings = make_settings(no_config_file, auto_file_framework=True)
        channel = build(records, api, registry, settings)
        api.jql = refuse  # type: ignore[method-assign]
        report = channel.run_once()
        assert api.created == []
        assert any("duplicate check" in note for note in report.notes)


class TestTheRefileWindow:
    """A closed issue holds its slot, so a wrong verdict cannot refill the board."""

    @pytest.fixture
    def closed_pages(self) -> list[Any]:
        """Script one closed issue for the label query.

        :returns: The pages.
        """
        return [
            {
                "issues": [
                    an_issue_with(
                        "ABC-55",
                        label=framework_label(TARGET_ID),
                        category="done",
                        resolutiondate="2026-12-01T00:00:00+0000",
                    )
                ],
                "total": 1,
            }
        ]

    @time_machine.travel(NOW, tick=False)
    def test_a_recent_close_blocks_the_groom(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        closed_pages: list[Any],
        no_config_file: Path,
    ) -> None:
        seed_failing(records, make_verdict())
        api.pages = closed_pages
        settings = make_settings(no_config_file, auto_file_framework=True, refile_after_days=180)
        channel = build(records, api, registry, settings)
        report = channel.run_once()
        assert api.created == []
        ticket = channel.get(TARGET_ID)
        assert ticket is not None
        assert ticket.state is TicketState.CLOSED
        assert ticket.issue_key == "ABC-55"
        assert any("refile window" in note for note in report.notes)

    @time_machine.travel(NOW, tick=False)
    def test_an_old_close_lets_the_groom_file_again(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        closed_pages: list[Any],
        no_config_file: Path,
    ) -> None:
        seed_failing(records, make_verdict())
        api.pages = closed_pages
        settings = make_settings(no_config_file, auto_file_framework=True, refile_after_days=10)
        channel = build(records, api, registry, settings)
        report = channel.run_once()
        assert len(api.created) == 1
        assert report.filed == [f"{PROJECT_KEY}-401"]

    @time_machine.travel(NOW, tick=False)
    def test_zero_days_never_refiles_on_its_own(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        closed_pages: list[Any],
        no_config_file: Path,
    ) -> None:
        """``0`` makes the button the only route back, which is what it is documented to do."""
        seed_failing(records, make_verdict())
        api.pages = closed_pages
        settings = make_settings(no_config_file, auto_file_framework=True, refile_after_days=0)
        channel = build(records, api, registry, settings)
        channel.run_once()
        assert api.created == []

    @time_machine.travel(NOW, tick=False)
    def test_the_button_files_whatever_the_window_says(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        closed_pages: list[Any],
        no_config_file: Path,
    ) -> None:
        """A person is informed by the window rather than blocked by it."""
        seed_failing(records, make_verdict())
        settings = make_settings(no_config_file, refile_after_days=180)
        channel = build(records, api, registry, settings)
        channel.save(
            FrameworkTicket(
                project_id=PROJECT_ID,
                target_id=TARGET_ID,
                state=TicketState.CLOSED,
                issue_key="ABC-55",
                closed_at=NOW - dt.timedelta(days=30),
            )
        )
        channel.request(TARGET_ID, by="alex")
        api.pages = [{"issues": [], "total": 0}]
        report = channel.run_once()
        assert len(api.created) == 1
        assert report.filed == [f"{PROJECT_KEY}-401"]

    @time_machine.travel(NOW, tick=False)
    def test_a_close_with_no_resolution_date_falls_back_to_the_update(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        no_config_file: Path,
    ) -> None:
        """A workflow can close an issue without setting a resolution, and many do."""
        seed_failing(records, make_verdict())
        api.pages = [
            {
                "issues": [
                    an_issue_with(
                        "ABC-56",
                        label=framework_label(TARGET_ID),
                        category="done",
                        updated="2026-12-20T00:00:00+0000",
                    )
                ],
                "total": 1,
            }
        ]
        settings = make_settings(no_config_file, auto_file_framework=True, refile_after_days=180)
        channel = build(records, api, registry, settings)
        channel.run_once()
        ticket = channel.get(TARGET_ID)
        assert ticket is not None
        assert ticket.state is TicketState.CLOSED
        assert ticket.closed_at == dt.datetime(2026, 12, 20, tzinfo=dt.UTC)

    @time_machine.travel(NOW, tick=False)
    def test_the_days_left_count_up_to_a_whole_day(self) -> None:
        """The page prints this number, so half a day left has to read as one day."""
        ticket = FrameworkTicket(
            project_id=PROJECT_ID,
            target_id=TARGET_ID,
            closed_at=NOW - dt.timedelta(days=178, hours=12),
        )
        assert ticket.days_left(NOW, after_days=180) == 2
        assert ticket.refile_allowed(NOW, after_days=180) is False

    def test_an_elapsed_window_leaves_no_days(self) -> None:
        ticket = FrameworkTicket(
            project_id=PROJECT_ID, target_id=TARGET_ID, closed_at=NOW - dt.timedelta(days=200)
        )
        assert ticket.days_left(NOW, after_days=180) == 0
        assert ticket.refile_allowed(NOW, after_days=180) is True

    def test_an_unclosed_ticket_refiles_freely(self) -> None:
        ticket = FrameworkTicket(project_id=PROJECT_ID, target_id=TARGET_ID)
        assert ticket.days_left(NOW, after_days=180) == 0
        assert ticket.refile_allowed(NOW, after_days=180) is True


class TestAFailedCreate:
    """A groom failure is recorded, never raised. The worker has to keep polling."""

    def test_the_record_holds_the_whole_rejection(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        no_config_file: Path,
    ) -> None:
        seed_failing(records, make_verdict())
        settings = make_settings(no_config_file, auto_file_framework=True)
        channel = build(records, api, registry, settings)
        api.create_raises = JiraError("Jira refused: the field 'Component' is mandatory")
        report = channel.run_once()
        assert report.failed == [TARGET_ID]
        ticket = channel.get(TARGET_ID)
        assert ticket is not None
        assert ticket.state is TicketState.FAILED
        assert "Component" in ticket.error

    def test_an_absent_issue_type_files_nothing(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        no_config_file: Path,
    ) -> None:
        """An issue of the wrong type is worse than no issue, so an empty type refuses."""
        seed_failing(records, make_verdict())
        settings = make_settings(no_config_file, auto_file_framework=True, framework_type="")
        channel = build(records, api, registry, settings)
        report = channel.run_once()
        assert api.created == []
        assert report.failed == [TARGET_ID]
        ticket = channel.get(TARGET_ID)
        assert ticket is not None
        assert "jira.framework_type" in ticket.error


class TestTheRecord:
    """The record is what the page reads and the worker writes."""

    def test_the_state_reaches_the_status_index(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        no_config_file: Path,
    ) -> None:
        """The worker reads every requested ticket through the index rather than by scanning."""
        channel = build(records, api, registry, make_settings(no_config_file))
        channel.request(TARGET_ID, by="alex")
        pk, sk = ticket_key(PROJECT_ID, TARGET_ID)
        held = records.get(pk, sk)
        assert held is not None
        assert held.kind is RecordKind.TICKET
        assert held.status == "requested"
        assert [found.sk for found in records.query_status("requested")] == [sk]

    def test_a_ticket_sits_beside_the_target_state(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        no_config_file: Path,
    ) -> None:
        """One query returns the project, every target's state, and every ticket."""
        seed_failing(records, make_verdict())
        channel = build(records, api, registry, make_settings(no_config_file))
        channel.request(TARGET_ID, by="alex")
        pk, _ = project_key(PROJECT_ID)
        assert len(records.query(pk)) == 2

    def test_a_request_records_who_asked(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        no_config_file: Path,
    ) -> None:
        channel = build(records, api, registry, make_settings(no_config_file))
        ticket = channel.request(TARGET_ID, by="alex")
        assert ticket.requested_by == "alex"
        assert ticket.state is TicketState.REQUESTED
        assert ticket.created_at is not None

    def test_a_request_clears_an_earlier_failure(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        no_config_file: Path,
    ) -> None:
        """A person who presses the button again reads the new reason, not the old one."""
        channel = build(records, api, registry, make_settings(no_config_file))
        channel.save(
            FrameworkTicket(
                project_id=PROJECT_ID,
                target_id=TARGET_ID,
                state=TicketState.FAILED,
                error="the old reason",
            )
        )
        assert channel.request(TARGET_ID, by="alex").error == ""

    def test_reading_an_unknown_target_composes_a_draft(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        no_config_file: Path,
    ) -> None:
        """A page that wrote a record on every view would fill the table with noise."""
        channel = build(records, api, registry, make_settings(no_config_file))
        ticket = channel.ensure(TARGET_ID)
        assert ticket.state is TicketState.DRAFT
        assert channel.get(TARGET_ID) is None

    def test_every_ticket_reads_in_one_query(
        self,
        records: MemoryRecordStore,
        api: FakeApi,
        registry: TargetRegistry,
        no_config_file: Path,
    ) -> None:
        channel = build(records, api, registry, make_settings(no_config_file))
        channel.request(TARGET_ID, by="alex")
        channel.request("demo-second", by="alex")
        assert [ticket.target_id for ticket in channel.tickets()] == ["demo-logging", "demo-second"]


class TestTheWebSafeChannel:
    """The web process holds no Jira credential, so its channel files nothing."""

    def test_a_channel_with_no_queue_reaches_no_jira(
        self, records: MemoryRecordStore, registry: TargetRegistry, no_config_file: Path
    ) -> None:
        seed_failing(records, make_verdict())
        settings = make_settings(no_config_file, auto_file_framework=True)
        channel = GroomChannel.from_settings(settings, records=records, targets=registry)
        assert channel.client is None
        report = channel.run_once()
        assert report.would_file == [TARGET_ID]
        assert report.filed == []

    def test_it_still_composes_the_preview(
        self, records: MemoryRecordStore, registry: TargetRegistry, no_config_file: Path
    ) -> None:
        """The page shows the draft, so the channel has to compose one with no client."""
        channel = GroomChannel.from_settings(
            make_settings(no_config_file), records=records, targets=registry
        )
        draft = channel.draft(TARGET_ID, make_verdict())
        assert isinstance(draft, TicketDraft)
        assert draft.labels == (framework_label(TARGET_ID),)

    def test_an_unknown_target_composes_nothing(
        self, records: MemoryRecordStore, registry: TargetRegistry, no_config_file: Path
    ) -> None:
        channel = GroomChannel.from_settings(
            make_settings(no_config_file), records=records, targets=registry
        )
        assert channel.draft("gone-target", make_verdict("gone-target")) is None
