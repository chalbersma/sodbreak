"""Tests for the payloads a planning errand files.

Everything in :mod:`sodbreak.jira.links` is pure, so no test here reaches a board.

Two properties carry the weight. The link direction, because ``outwardIssue`` and
``inwardIssue`` read backwards from the relationship a person has in mind and a reversed pair
files a link that says the child caused the planning issue. And the child's own label,
because that label is the only trail left when the link itself is refused.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from sodbreak.jira.links import (
    PLAN_LABEL_PREFIX,
    LinkDraft,
    PlanningDraft,
    causes_link,
    child_draft,
    plan_label,
    source_of,
)


class TestTheLabel:
    def test_a_label_carries_the_source_key(self) -> None:
        assert plan_label("SOD-1") == "sbplan:SOD-1"

    def test_a_label_reads_back(self) -> None:
        assert source_of(plan_label("SOD-1")) == "SOD-1"

    def test_another_label_reads_back_as_nothing(self) -> None:
        """An issue carries many labels, so this has to say no about every other one."""
        assert source_of("sbstandard:zen-explicit") == ""
        assert source_of("sb:ticket") == ""

    def test_the_prefix_is_the_one_in_the_label(self) -> None:
        assert plan_label("SOD-1").startswith(PLAN_LABEL_PREFIX)


class TestTheChildDraft:
    def test_a_child_carries_the_plan_label_and_no_other(self) -> None:
        """A kind label would make the child another planning run rather than work."""
        draft = child_draft("SOD-1", "Parameterize the user lookup", "It formats SQL today.")
        assert draft.labels == ("sbplan:SOD-1",)

    def test_a_child_trims_what_the_model_wrote(self) -> None:
        draft = child_draft("SOD-1", "  A summary  ", "\nA description\n")
        assert draft.summary == "A summary"
        assert draft.description == "A description"

    def test_a_child_with_no_source_is_refused(self) -> None:
        """The source key is the label, so a child without one has no trail at all."""
        with pytest.raises(ValidationError):
            PlanningDraft(source_key="")

    def test_a_draft_is_frozen(self) -> None:
        draft = child_draft("SOD-1", "A summary", "A description")
        with pytest.raises(ValidationError):
            draft.summary = "something else"

    def test_the_fields_object_names_the_epic_as_the_parent(self) -> None:
        draft = child_draft(
            "SOD-1",
            "A summary",
            "A description",
            project_key="ABC",
            parent="ABC-12",
            issue_type="Task",
        )
        fields = draft.fields()
        assert fields["project"] == {"key": "ABC"}
        assert fields["parent"] == {"key": "ABC-12"}
        assert fields["issuetype"] == {"name": "Task"}
        assert fields["labels"] == ["sbplan:SOD-1"]

    def test_a_complete_draft_is_missing_nothing(self) -> None:
        draft = child_draft(
            "SOD-1", "A summary", "", project_key="ABC", parent="ABC-12", issue_type="Task"
        )
        assert draft.missing() == ""

    @pytest.mark.parametrize(
        ("absent", "named"),
        [
            ("project_key", "jira.project_key"),
            ("parent", "jira.epic"),
            ("issue_type", "jira.framework_type"),
        ],
    )
    def test_an_absent_setting_is_named(self, absent: str, named: str) -> None:
        """The three are private, so the tracked configuration file leaves each blank."""
        values = {"project_key": "ABC", "parent": "ABC-12", "issue_type": "Task"}
        values[absent] = ""
        draft = child_draft("SOD-1", "A summary", "", **values)
        assert named in draft.missing()


class TestTheLink:
    def test_the_cause_is_the_outward_issue(self) -> None:
        """Jira reads outwardIssue <description> inwardIssue, so the cause leads.

        A reversed pair files a link saying the child caused the planning issue, which is
        the one failure a reader of the board would never think to check.
        """
        link = causes_link("SOD-1", "SOD-9", "Causes")
        assert link.outward_key == "SOD-1"
        assert link.inward_key == "SOD-9"

    def test_the_payload_names_the_type_alone(self) -> None:
        """Only the type name reaches the API. Jira renders the two descriptions itself."""
        payload = causes_link("SOD-1", "SOD-9", "Problem/Incident").payload()
        assert payload == {
            "type": {"name": "Problem/Incident"},
            "outwardIssue": {"key": "SOD-1"},
            "inwardIssue": {"key": "SOD-9"},
        }

    @pytest.mark.parametrize("field", ["link_type", "outward_key", "inward_key"])
    def test_an_empty_end_is_refused(self, field: str) -> None:
        values = {"link_type": "Causes", "outward_key": "SOD-1", "inward_key": "SOD-9"}
        values[field] = ""
        with pytest.raises(ValidationError):
            LinkDraft(**values)
