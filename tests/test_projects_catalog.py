"""Tests for :mod:`sodbreak.projects.catalog`.

Four things carry the weight. Seeding writes once whatever the race. The two uniqueness
rules refuse with a sentence. A project's secrets replace the global credentials in the
settings it runs under, and nothing else. A project's target overrides lay over the shipped
library and its disabled list wins over an override.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from sodbreak.config import Settings
from sodbreak.models.auth import Role
from sodbreak.models.project import ProjectConfig
from sodbreak.projects.catalog import ProjectCatalog, ProjectError
from sodbreak.projects.secrets import generate_key
from sodbreak.storage.base import RecordKind
from sodbreak.storage.keys import project_config_key
from sodbreak.storage.memory import MemoryRecordStore
from sodbreak.targets.registry import TargetRegistry, load_registry

SECRETS_KEY = generate_key()

JIRA = {"url": "https://x.atlassian.net", "project_key": "SOD", "epic": "SOD-1"}
FORGE = {"org": "acme", "repo": "widgets"}

TARGET_SOURCE = """---
id: {id}
title: {title}
description: A target a project supplied.
maturity: 1
rubric:
  1: nothing
  2: a little
  3: some
  4: most
  5: all
---

Read the code.
"""


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "project": {"id": "alpha", "maturity": 2},
        "jira": JIRA,
        "forge": FORGE,
        "storage": {"backend": "memory"},
        "models": {"actor": "test", "councilor.fast": "test"},
        "secrets_key": SECRETS_KEY,
    }
    values.update(overrides)
    return Settings(**values)


@pytest.fixture
def records() -> MemoryRecordStore:
    return MemoryRecordStore()


@pytest.fixture
def library() -> TargetRegistry:
    return load_registry()


@pytest.fixture
def catalog(
    records: MemoryRecordStore, library: TargetRegistry, no_config_file: Path
) -> ProjectCatalog:
    return ProjectCatalog(records=records, settings=settings(), library=library)


def source(target_id: str, title: str = "Supplied") -> str:
    return TARGET_SOURCE.format(id=target_id, title=title)


class TestSeeding:
    def test_a_fresh_store_gets_the_toml_project(self, catalog: ProjectCatalog) -> None:
        seeded = catalog.seed_from_settings()
        assert seeded.id == "alpha"
        assert seeded.jira.url == JIRA["url"]
        assert seeded.forge.org == "acme"
        assert seeded.rules.maturity == 2
        assert seeded.created_by == "seed"

    def test_seeding_twice_writes_once(self, catalog: ProjectCatalog) -> None:
        first = catalog.seed_from_settings()
        catalog.update(first.model_copy(update={"name": "Renamed"}), by="a@b.c")
        again = catalog.seed_from_settings()
        assert again.name == "Renamed"

    def test_the_record_carries_the_enabled_status(
        self, catalog: ProjectCatalog, records: MemoryRecordStore
    ) -> None:
        catalog.seed_from_settings()
        pk, sk = project_config_key("alpha")
        found = records.get(pk, sk)
        assert found is not None
        assert found.kind is RecordKind.PROJECT_CONFIG
        assert found.status == "enabled"


class TestCreateAndUpdate:
    def test_a_created_project_lists_and_reads(self, catalog: ProjectCatalog) -> None:
        catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        assert [config.id for config in catalog.list()] == ["beta"]
        assert catalog.get("beta") is not None
        assert catalog.require("beta").created_by == "a@b.c"

    def test_a_duplicate_id_is_refused(self, catalog: ProjectCatalog) -> None:
        catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        with pytest.raises(ProjectError, match="already exists"):
            catalog.create(ProjectConfig(id="beta"), by="a@b.c")

    def test_an_update_keeps_the_creator_and_stamps_the_editor(
        self, catalog: ProjectCatalog
    ) -> None:
        created = catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        updated = catalog.update(created.model_copy(update={"name": "Beta"}), by="o@b.c")
        assert updated.created_by == "a@b.c"
        assert updated.updated_by == "o@b.c"
        assert catalog.require("beta").name == "Beta"

    def test_an_update_of_an_unknown_project_is_refused(self, catalog: ProjectCatalog) -> None:
        with pytest.raises(ProjectError, match="no project"):
            catalog.update(ProjectConfig(id="ghost"), by="a@b.c")

    def test_two_writers_cannot_both_win(
        self, catalog: ProjectCatalog, records: MemoryRecordStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A write that lands between the read and the conditional write is refused."""
        created = catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        pk, sk = project_config_key("beta")
        real_get = records.get

        def stale_get(read_pk: str, read_sk: str):
            found = real_get(read_pk, read_sk)
            if (read_pk, read_sk) == (pk, sk) and found is not None:
                # Somebody else writes after this reader took its copy.
                records.put(found.bumped())
            return found

        monkeypatch.setattr(records, "get", stale_get)
        with pytest.raises(ProjectError, match="another writer"):
            catalog.update(created.model_copy(update={"name": "three"}), by="a@b.c")

    def test_disabled_projects_list_only_on_request(self, catalog: ProjectCatalog) -> None:
        catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        catalog.set_enabled("beta", False, by="a@b.c")
        assert catalog.list() == []
        assert [config.id for config in catalog.list(enabled_only=False)] == ["beta"]
        catalog.set_enabled("beta", True, by="a@b.c")
        assert [config.id for config in catalog.list()] == ["beta"]


class TestUniqueness:
    def test_two_enabled_projects_cannot_share_a_jira_project(
        self, catalog: ProjectCatalog
    ) -> None:
        catalog.seed_from_settings()
        with pytest.raises(ProjectError, match="already uses the Jira project SOD"):
            catalog.create(
                ProjectConfig(id="beta", jira=JIRA, forge={"org": "acme", "repo": "other"}),
                by="a@b.c",
            )

    def test_a_disabled_project_releases_its_jira_project(self, catalog: ProjectCatalog) -> None:
        catalog.seed_from_settings()
        catalog.set_enabled("alpha", False, by="a@b.c")
        beta = ProjectConfig(id="beta", jira=JIRA, forge={"org": "acme", "repo": "other"})
        assert catalog.create(beta, by="a@b.c").id == "beta"

    def test_a_runnable_project_names_a_repository(self, catalog: ProjectCatalog) -> None:
        with pytest.raises(ProjectError, match="names no repository"):
            catalog.create(ProjectConfig(id="beta", jira=JIRA), by="a@b.c")

    def test_a_repo_url_satisfies_the_repository_rule(self, catalog: ProjectCatalog) -> None:
        beta = ProjectConfig(id="beta", jira=JIRA, forge={"repo_url": "/tmp/scratch.git"})
        assert catalog.create(beta, by="a@b.c").id == "beta"

    def test_a_project_that_cannot_run_needs_no_repository(self, catalog: ProjectCatalog) -> None:
        """A person setting a project up has nothing yet, and the page still has to render."""
        assert catalog.create(ProjectConfig(id="beta"), by="a@b.c").id == "beta"


class TestMembership:
    def test_a_grant_normalizes_the_address(self, catalog: ProjectCatalog) -> None:
        catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        catalog.grant("beta", "You@Example.com", Role.ACTOR, by="a@b.c")
        assert catalog.require("beta").acl == {"you@example.com": Role.ACTOR}

    def test_a_second_grant_replaces_the_role(self, catalog: ProjectCatalog) -> None:
        catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        catalog.grant("beta", "you@example.com", Role.WATCHER, by="a@b.c")
        catalog.grant("beta", "you@example.com", Role.OWNER, by="a@b.c")
        assert catalog.require("beta").acl["you@example.com"] is Role.OWNER

    def test_a_revoke_removes_the_member(self, catalog: ProjectCatalog) -> None:
        catalog.create(ProjectConfig(id="beta", acl={"you@example.com": Role.OWNER}), by="a@b.c")
        catalog.revoke("beta", "YOU@example.com", by="a@b.c")
        assert catalog.require("beta").acl == {}

    def test_a_revoke_of_a_non_member_is_refused(self, catalog: ProjectCatalog) -> None:
        catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        with pytest.raises(ProjectError, match="holds no role"):
            catalog.revoke("beta", "you@example.com", by="a@b.c")

    def test_roles_for_reads_every_enabled_project(self, catalog: ProjectCatalog) -> None:
        catalog.create(ProjectConfig(id="beta", acl={"you@example.com": Role.OWNER}), by="a@b.c")
        catalog.create(ProjectConfig(id="gamma", acl={"you@example.com": Role.WATCHER}), by="a@b.c")
        catalog.create(ProjectConfig(id="delta", acl={"you@example.com": Role.ACTOR}), by="a@b.c")
        catalog.set_enabled("delta", False, by="a@b.c")
        assert catalog.roles_for("You@Example.com") == {
            "beta": Role.OWNER,
            "gamma": Role.WATCHER,
        }


class TestTargetOverrides:
    def test_an_override_adds_a_target(
        self, catalog: ProjectCatalog, library: TargetRegistry
    ) -> None:
        catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        catalog.set_target_override("beta", source("beta-house-rule"), by="a@b.c")
        registry = catalog.registry_for("beta")
        assert "beta-house-rule" in registry
        assert "beta-house-rule" not in library
        assert len(registry) == len(library) + 1

    def test_an_override_replaces_a_shipped_target(
        self, catalog: ProjectCatalog, library: TargetRegistry
    ) -> None:
        shipped = library.ids()[0]
        catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        catalog.set_target_override("beta", source(shipped, title="Replaced"), by="a@b.c")
        assert catalog.registry_for("beta").get(shipped).title == "Replaced"
        assert library.get(shipped).title != "Replaced"

    def test_a_disabled_target_drops_out_and_beats_an_override(
        self, catalog: ProjectCatalog, library: TargetRegistry
    ) -> None:
        shipped = library.ids()[0]
        catalog.create(ProjectConfig(id="beta", disabled_targets=[shipped]), by="a@b.c")
        catalog.set_target_override("beta", source(shipped), by="a@b.c")
        assert shipped not in catalog.registry_for("beta")

    def test_a_bad_override_is_refused_with_the_loader_message(
        self, catalog: ProjectCatalog
    ) -> None:
        catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        with pytest.raises(ProjectError, match="rubric"):
            catalog.set_target_override(
                "beta", "---\nid: beta-x\ntitle: T\n---\nbody\n", by="a@b.c"
            )

    def test_an_override_for_an_unknown_project_is_refused(self, catalog: ProjectCatalog) -> None:
        with pytest.raises(ProjectError, match="no project"):
            catalog.set_target_override("ghost", source("ghost-x"), by="a@b.c")

    def test_an_override_lists_and_removes(self, catalog: ProjectCatalog) -> None:
        catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        catalog.set_target_override("beta", source("beta-x"), by="a@b.c")
        assert [override.target_id for override in catalog.target_overrides("beta")] == ["beta-x"]
        assert catalog.remove_target_override("beta", "beta-x", by="a@b.c")
        assert not catalog.remove_target_override("beta", "beta-x", by="a@b.c")
        assert "beta-x" not in catalog.registry_for("beta")

    def test_the_shipped_library_is_untouched(
        self, catalog: ProjectCatalog, library: TargetRegistry
    ) -> None:
        before = library.ids()
        catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        catalog.set_target_override("beta", source("beta-x"), by="a@b.c")
        catalog.registry_for("beta")
        assert library.ids() == before


class TestSettingsFor:
    def test_the_project_tables_come_from_the_record(self, catalog: ProjectCatalog) -> None:
        beta = ProjectConfig(
            id="beta",
            jira={"url": "https://y.atlassian.net", "project_key": "BETA", "epic": "BETA-9"},
            forge={"org": "acme", "repo": "beta"},
            rules={"maturity": 7, "pass_level": 3},
            models={"actor": "fireworks:other"},
            budget={"max_cycle_usd": 3.0},
        )
        catalog.create(beta, by="a@b.c")
        resolved = catalog.settings_for("beta")
        assert resolved.project.id == "beta"
        assert resolved.project.maturity == 7
        assert resolved.project.pass_level == 3
        assert resolved.jira.epic == "BETA-9"
        assert resolved.forge.repo == "beta"
        assert resolved.models["actor"] == "fireworks:other"
        assert resolved.models["councilor.fast"] == "test"
        assert resolved.budget.max_cycle_usd == pytest.approx(3.0)
        assert resolved.budget.max_act_runs == 3
        assert resolved.storage.backend == "memory"

    def test_a_project_secret_replaces_the_global_credential(
        self, catalog: ProjectCatalog, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SODBREAK_JIRA_TOKEN", "not-a-real-global-token")
        monkeypatch.setenv("SODBREAK_GITHUB_TOKEN", "not-a-real-global-github")
        catalog.settings = settings()
        catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        catalog.secrets("beta").set("JIRA_TOKEN", "not-a-real-project-token", by="a@b.c")
        resolved = catalog.settings_for("beta")
        assert resolved.jira_token is not None
        assert resolved.jira_token.get_secret_value() == "not-a-real-project-token"
        assert resolved.github_token is not None
        assert resolved.github_token.get_secret_value() == "not-a-real-global-github"

    def test_unreadable_secrets_fall_back_to_the_global_credentials(
        self, catalog: ProjectCatalog, records: MemoryRecordStore, library: TargetRegistry
    ) -> None:
        catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        catalog.secrets("beta").set("JIRA_TOKEN", "not-a-real-project-token", by="a@b.c")
        other_key = ProjectCatalog(
            records=records, settings=settings(secrets_key=generate_key()), library=library
        )
        resolved = other_key.settings_for("beta")
        assert resolved.jira_token is None

    def test_no_key_means_the_global_credentials(
        self, records: MemoryRecordStore, library: TargetRegistry, no_config_file: Path
    ) -> None:
        catalog = ProjectCatalog(
            records=records, settings=settings(secrets_key=None), library=library
        )
        catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        assert not catalog.secrets("beta").has_key()
        assert catalog.settings_for("beta").project.id == "beta"

    def test_an_unknown_project_is_refused(self, catalog: ProjectCatalog) -> None:
        with pytest.raises(ProjectError, match="no project"):
            catalog.settings_for("ghost")


class TestConfigFromSettings:
    def test_it_describes_the_toml_project_without_writing(self, catalog: ProjectCatalog) -> None:
        config = catalog.config_from_settings()
        assert config.id == "alpha"
        assert config.jira.url == JIRA["url"]
        assert config.rules.maturity == 2
        assert catalog.get("alpha") is None

    def test_the_record_leaves_the_process_paths_at_their_defaults(
        self, catalog: ProjectCatalog
    ) -> None:
        """A laptop's mirror path on the record would send every Job to a path it lacks."""
        catalog.settings.forge.mirror_root = Path("/Users/somebody/var/mirrors")
        catalog.settings.forge.worktree_root = Path("/Users/somebody/var/worktrees")
        config = catalog.config_from_settings()
        assert str(config.forge.mirror_root) == "var/mirrors"
        assert str(config.forge.worktree_root) == "var/worktrees"


class TestTheFingerprint:
    """The fleet rebuilds a project when this changes and leaves it alone when it does not."""

    def test_it_is_stable_while_nothing_changes(self, catalog: ProjectCatalog) -> None:
        catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        assert catalog.fingerprint("beta") == catalog.fingerprint("beta")
        assert len(catalog.fingerprint("beta")) == 16

    def test_a_configuration_change_moves_it(self, catalog: ProjectCatalog) -> None:
        created = catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        before = catalog.fingerprint("beta")
        catalog.update(created.model_copy(update={"name": "Renamed"}), by="a@b.c")
        assert catalog.fingerprint("beta") != before

    def test_a_secret_write_moves_it_without_naming_the_value(
        self, catalog: ProjectCatalog
    ) -> None:
        catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        before = catalog.fingerprint("beta")
        catalog.secrets("beta").set("JIRA_TOKEN", "not-a-real-token-value", by="a@b.c")
        after = catalog.fingerprint("beta")
        assert after != before
        assert "not-a-real-token-value" not in after

    def test_a_target_override_moves_it(self, catalog: ProjectCatalog) -> None:
        catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        before = catalog.fingerprint("beta")
        catalog.set_target_override("beta", source("extra-target"), by="a@b.c")
        assert catalog.fingerprint("beta") != before

    def test_an_unknown_project_is_refused(self, catalog: ProjectCatalog) -> None:
        with pytest.raises(ProjectError, match="no project"):
            catalog.fingerprint("ghost")


class TestSeedingARefusedProject:
    def test_the_rule_is_the_message(
        self, records: MemoryRecordStore, library: TargetRegistry, no_config_file: Path
    ) -> None:
        """A TOML with a Jira site and no repository has to say so, not "no project"."""
        catalog = ProjectCatalog(records=records, settings=settings(forge={}), library=library)
        with pytest.raises(ProjectError, match="names no repository"):
            catalog.seed_from_settings()


class TestTheSandboxSecrets:
    """The sandbox sees what the owner marked for it and nothing else."""

    def test_only_a_marked_secret_reaches_the_sandbox(self, catalog: ProjectCatalog) -> None:
        catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        store = catalog.secrets("beta")
        store.set("JIRA_TOKEN", "not-a-real-jira-token", by="a@b.c")
        store.set("OPENAI_API_KEY", "not-a-real-openai-key", by="a@b.c", expose_to_sandbox=True)
        resolved = catalog.settings_for("beta")
        assert resolved.sandbox_values() == {"OPENAI_API_KEY": "not-a-real-openai-key"}
        assert resolved.jira_token is not None
        assert resolved.jira_token.get_secret_value() == "not-a-real-jira-token"

    def test_no_marked_secret_means_an_empty_sandbox(self, catalog: ProjectCatalog) -> None:
        catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        catalog.secrets("beta").set("JIRA_TOKEN", "not-a-real-jira-token", by="a@b.c")
        assert catalog.settings_for("beta").sandbox_values() == {}


class TestTheSandboxUsesReachTheSettings:
    def test_an_ops_only_key_stays_out_of_a_cycle(self, catalog: ProjectCatalog) -> None:
        catalog.create(ProjectConfig(id="beta"), by="a@b.c")
        store = catalog.secrets("beta")
        store.set(
            "DASH_KEY", "not-a-real-dash-key", by="a@b.c", expose_to_sandbox=True, uses=["ops"]
        )
        store.set("SHARED_KEY", "not-a-real-shared-key", by="a@b.c", expose_to_sandbox=True)
        resolved = catalog.settings_for("beta")
        assert resolved.sandbox_values("ops") == {
            "DASH_KEY": "not-a-real-dash-key",
            "SHARED_KEY": "not-a-real-shared-key",
        }
        assert resolved.sandbox_values("cycle") == {"SHARED_KEY": "not-a-real-shared-key"}
        assert set(resolved.sandbox_values()) == {"DASH_KEY", "SHARED_KEY"}
