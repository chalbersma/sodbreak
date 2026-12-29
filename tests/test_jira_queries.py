"""Tests for the composed queries and the target label.

Every function under test is pure. So these tests load no Jira, no credential, and no
private value. That is the reason the composition sits in its own module.
"""

from __future__ import annotations

import re

import pytest

from sodbreak.jira.queries import (
    FRAMEWORK_LABEL_PREFIX,
    active_sprint_query,
    epic_queue,
    framework_label,
    label_query,
    target_of,
    target_slugs,
)
from sodbreak.models.target import TARGET_ID_PATTERN

EPIC = "ABC-12"


class TestTheLabel:
    """One label binds one issue to one target, with no mapping table between them."""

    def test_the_label_carries_the_prefix_and_the_slug(self) -> None:
        assert framework_label("owasp-a05-injection") == "sbstandard:owasp-a05-injection"

    def test_the_round_trip_returns_the_slug(self) -> None:
        assert target_of(framework_label("zen-refuse-ambiguity")) == "zen-refuse-ambiguity"

    @pytest.mark.parametrize("label", ["security", "agent-ready", "", "sbstandard"])
    def test_another_label_binds_nothing(self, label: str) -> None:
        """Every issue carries labels for other reasons, and the caller reads a whole list."""
        assert target_of(label) == ""

    @pytest.mark.parametrize(
        "slug",
        ["../../etc/passwd", "Owasp-A05", "has space", "trailing-", "двойной"],
    )
    def test_a_slug_that_is_not_a_target_id_is_refused(self, slug: str) -> None:
        """Anyone who can edit an issue writes a label, and the id reaches a registry lookup."""
        assert target_of(f"{FRAMEWORK_LABEL_PREFIX}{slug}") == ""

    def test_the_slug_test_is_the_model_pattern(self) -> None:
        """One expression governs both, so a label cannot pass here and fail the model."""
        slug = "owasp-a05-injection"
        assert re.match(TARGET_ID_PATTERN, slug)
        assert target_of(framework_label(slug)) == slug

    def test_every_binding_label_reads_out_of_a_list(self) -> None:
        labels = ["security", framework_label("a"), "release", framework_label("b-c")]
        assert target_slugs(labels) == ["a", "b-c"]

    def test_a_list_with_no_binding_reads_empty(self) -> None:
        assert target_slugs(["security", "sbstandard:NOT A SLUG"]) == []


class TestTheWorkQueue:
    """The composed query is the whole gate on what the agent touches."""

    def test_the_query_reads_as_written(self) -> None:
        assert epic_queue(EPIC) == (
            'parent = "ABC-12" AND statusCategory != Done ORDER BY priority DESC, created ASC'
        )

    def test_the_key_is_quoted(self) -> None:
        """A Jira key is free text, so a reserved word would otherwise break the parse."""
        assert '"ABC-12"' in epic_queue(EPIC)

    def test_the_query_reads_the_status_category(self) -> None:
        """A workflow can close an issue with no resolution, so a resolution test has a hole.

        A person can rename a status and cannot rename a category, so the category is the
        durable test. See :func:`~sodbreak.jira.queries.epic_queue`.
        """
        assert "statusCategory != Done" in epic_queue(EPIC)
        assert "resolution" not in epic_queue(EPIC)

    def test_the_order_is_the_priority_rule(self) -> None:
        """``next_item`` takes the first claimable issue, so ORDER BY decides what runs."""
        assert epic_queue(EPIC).endswith("ORDER BY priority DESC, created ASC")

    def test_no_epic_composes_nothing(self) -> None:
        """The caller reports the missing epic, because it names the setting and the variable."""
        assert epic_queue("") == ""


class TestTheDuplicateCheck:
    """The groom asks whether an issue for one target exists already."""

    def test_the_query_names_the_epic_and_the_label(self) -> None:
        query = label_query(EPIC, framework_label("owasp-a05-injection"))
        assert query == (
            'parent = "ABC-12" AND labels = "sbstandard:owasp-a05-injection" ORDER BY created DESC'
        )

    def test_the_query_carries_no_status_clause(self) -> None:
        """The groom needs the closed issue too, because a closed issue holds a window open."""
        assert "statusCategory" not in label_query(EPIC, framework_label("a"))

    def test_no_epic_composes_nothing(self) -> None:
        assert label_query("", framework_label("a")) == ""


class TestTheActiveSprint:
    """The work page filters on sprint membership, and this query answers it."""

    def test_the_query_names_the_epic_and_the_open_sprints(self) -> None:
        assert active_sprint_query(EPIC) == 'parent = "ABC-12" AND sprint in openSprints()'

    def test_the_query_calls_the_built_in_function(self) -> None:
        """``openSprints()`` needs no field id, so this works on Cloud and on Data Center.

        The sprint field carries a different custom field id on every instance. Naming the
        id would mean one discovery call per instance and a stored mapping to keep. See
        :func:`~sodbreak.jira.queries.active_sprint_query`.
        """
        query = active_sprint_query(EPIC)
        assert "openSprints()" in query
        assert "customfield" not in query

    def test_the_query_carries_no_status_clause(self) -> None:
        """This query answers membership alone. The work query answers what is open."""
        assert "statusCategory" not in active_sprint_query(EPIC)

    def test_the_query_carries_no_ordering(self) -> None:
        """The caller reads the keys into a set, so an order would buy nothing."""
        assert "ORDER BY" not in active_sprint_query(EPIC)

    def test_no_epic_composes_nothing(self) -> None:
        """A filter with no epic reports no membership rather than reading the whole board."""
        assert active_sprint_query("") == ""
