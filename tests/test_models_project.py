"""Tests for :mod:`sodbreak.models.project`.

The project record reuses the settings validators, so an epic from the wrong project fails
here the same way it fails at startup. The budget overlay refuses an unknown key, because a
typo there would read as a ceiling that applied.
"""

from __future__ import annotations

import datetime as dt

import pytest
from pydantic import ValidationError

from sodbreak.models.auth import Role
from sodbreak.models.project import (
    ProjectConfig,
    ProjectSecret,
    Rejection,
    SecretKind,
    TargetOverride,
)

NOW = dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.UTC)


class TestProjectConfig:
    def test_the_defaults_describe_an_empty_project(self) -> None:
        config = ProjectConfig(id="alpha")
        assert config.enabled
        assert config.title() == "alpha"
        assert config.acl == {}
        assert config.rules.maturity == 1
        assert not config.can_run()

    def test_the_name_wins_as_the_title(self) -> None:
        assert ProjectConfig(id="alpha", name="Alpha").title() == "Alpha"

    @pytest.mark.parametrize("bad", ["Alpha", "has space", "under_score", "-lead", ""])
    def test_the_id_takes_the_target_id_shape(self, bad: str) -> None:
        with pytest.raises(ValidationError):
            ProjectConfig(id=bad)

    def test_the_jira_validators_still_apply(self) -> None:
        """An epic from another project is a copy error, here as in the TOML file."""
        with pytest.raises(ValidationError, match="OTHER"):
            ProjectConfig(id="alpha", jira={"project_key": "SOD", "epic": "OTHER-1"})

    def test_a_project_with_a_site_and_an_epic_can_run(self) -> None:
        config = ProjectConfig(
            id="alpha",
            jira={"url": "https://x.atlassian.net", "project_key": "SOD", "epic": "SOD-1"},
        )
        assert config.can_run()

    def test_the_acl_normalizes_every_member(self) -> None:
        config = ProjectConfig(id="alpha", acl={"You@Example.com": Role.OWNER})
        assert config.acl == {"you@example.com": Role.OWNER}
        assert config.role_of("YOU@example.com") is Role.OWNER

    def test_an_unknown_member_holds_no_role(self) -> None:
        assert ProjectConfig(id="alpha").role_of("nobody@example.com") is None
        assert ProjectConfig(id="alpha").role_of("not an id") is None

    def test_the_status_follows_the_enabled_flag(self) -> None:
        assert ProjectConfig(id="alpha").status == "enabled"
        assert ProjectConfig(id="alpha", enabled=False).status == "disabled"

    def test_a_budget_overlay_names_real_fields(self) -> None:
        config = ProjectConfig(id="alpha", budget={"max_cycle_usd": 5.0})
        assert config.budget == {"max_cycle_usd": 5.0}

    def test_a_budget_overlay_with_a_typo_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="max_cycle_dollars"):
            ProjectConfig(id="alpha", budget={"max_cycle_dollars": 5.0})

    def test_a_budget_overlay_that_fails_the_budget_rules_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            ProjectConfig(id="alpha", budget={"max_cycle_usd": -1.0})

    def test_the_disabled_targets_are_sorted_and_unique(self) -> None:
        config = ProjectConfig(id="alpha", disabled_targets=["zen-b", "zen-a", "zen-b"])
        assert config.disabled_targets == ["zen-a", "zen-b"]

    def test_a_disabled_target_takes_the_target_id_shape(self) -> None:
        with pytest.raises(ValidationError, match="Not A Target"):
            ProjectConfig(id="alpha", disabled_targets=["Not A Target"])

    def test_the_record_round_trips_through_json(self) -> None:
        config = ProjectConfig(
            id="alpha",
            acl={"a@b.c": Role.ACTOR},
            models={"actor": "test"},
            budget={"max_act_runs": 1},
            created_at=NOW,
        )
        assert ProjectConfig.model_validate(config.model_dump(mode="json")) == config


class TestProjectSecret:
    def test_the_name_is_shaped_like_a_variable(self) -> None:
        secret = ProjectSecret(project_id="alpha", name="JIRA_TOKEN", ciphertext="c")
        assert secret.kind is SecretKind.OTHER
        assert not secret.expose_to_sandbox

    @pytest.mark.parametrize("bad", ["jira_token", "1KEY", "HAS-DASH", "HAS SPACE", ""])
    def test_a_name_that_is_not_a_variable_is_refused(self, bad: str) -> None:
        with pytest.raises(ValidationError):
            ProjectSecret(project_id="alpha", name=bad, ciphertext="c")

    def test_an_empty_ciphertext_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            ProjectSecret(project_id="alpha", name="X", ciphertext="")


class TestTargetOverrideAndRejection:
    def test_an_override_names_its_target(self) -> None:
        override = TargetOverride(project_id="alpha", target_id="zen-explicit", source="---\n")
        assert override.target_id == "zen-explicit"

    def test_an_override_target_id_takes_the_target_shape(self) -> None:
        with pytest.raises(ValidationError):
            TargetOverride(project_id="alpha", target_id="Zen", source="---\n")

    def test_a_rejection_needs_an_actor(self) -> None:
        with pytest.raises(ValidationError):
            Rejection(issue_key="SOD-1", cycle_id="cy-1", by="", at=NOW)

    def test_a_rejection_note_may_be_empty(self) -> None:
        assert Rejection(issue_key="SOD-1", cycle_id="cy-1", by="a@b.c", at=NOW).note == ""
