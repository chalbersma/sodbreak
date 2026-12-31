"""The project settings page, where an owner configures one project.

Every write here goes through the catalog, so the tests read the record back rather than
the page, and read the page only for what it must and must not render.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from sodbreak.models.auth import Role
from sodbreak.projects.secrets import generate_key
from sodbreak.storage.memory import MemoryBlobStore, MemoryRecordStore
from sodbreak.web.context import EXTENSION_KEY
from test_web_api import DEV_USER, make_app
from test_web_reader import PROJECT_ID, TARGET_IDS, make_registry, seed

if TYPE_CHECKING:
    from pathlib import Path

    from flask import Flask
    from flask.testing import FlaskClient

SETTINGS = f"/p/{PROJECT_ID}/settings/"
SECRETS_KEY = generate_key()

TARGET_SOURCE = """---
id: {id}
title: House rule
description: A target the project supplied.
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

#: Every field the project form posts. A test changes one and keeps the rest.
PROJECT_FORM = {
    "name": "Sodbreak",
    "jira_url": "",
    "jira_project_key": "",
    "jira_epic": "",
    "jira_framework_type": "",
    "jira_cloud": "",
    "forge_kind": "github",
    "forge_base_url": "",
    "forge_org": "",
    "forge_repo": "",
    "forge_repo_url": "",
    "forge_default_branch": "main",
    "forge_branch_prefix": "sodbreak/",
    "pass_level": "4",
    "promote_quorum": "0.9",
    "promote_cycles": "2",
    "promote_blocking_fail": "0",
    "demote_cycles": "3",
}


@pytest.fixture
def records() -> MemoryRecordStore:
    return MemoryRecordStore()


@pytest.fixture
def app(records: MemoryRecordStore, no_config_file: Any) -> Flask:
    blobs = MemoryBlobStore()
    seed(records, blobs)
    return make_app(records, blobs, make_registry(), secrets_key=SECRETS_KEY)


@pytest.fixture
def client(app: Flask) -> FlaskClient:
    return app.test_client()


def catalog_of(app: Flask) -> Any:
    return app.extensions[EXTENSION_KEY].catalog


def models_card(body: str) -> str:
    """Return the Models section of the page alone.

    The budget table carries the same badges, so a count over the whole page would mix the
    two.

    :param body: The page.
    :returns: The markup between the Models heading and the Budget heading.
    """
    start = body.index("<h2>Models</h2>")
    return body[start : body.index("<h2>Budget</h2>", start)]


def post(client: FlaskClient, path: str, **data: str) -> Any:
    response = client.post(f"{SETTINGS}{path}", data=data)
    assert response.status_code == 302, response.text
    assert response.headers["Location"].endswith(SETTINGS)
    return response


class TestThePage:
    def test_it_renders_every_section(self, client: FlaskClient) -> None:
        body = client.get(SETTINGS).text
        for heading in ("The project", "Members", "Targets", "Models", "Budget", "Secrets"):
            assert heading in body

    def test_it_lists_the_shipped_targets(self, client: FlaskClient) -> None:
        body = client.get(SETTINGS).text
        for target_id in TARGET_IDS:
            assert target_id in body

    def test_it_renders_no_secret_value(self, app: Flask, client: FlaskClient) -> None:
        catalog_of(app).secrets(PROJECT_ID).set("JIRA_TOKEN", "not-a-real-token-value", by="t")
        body = client.get(SETTINGS).text
        assert "JIRA_TOKEN" in body
        assert "not-a-real-token-value" not in body


class TestTheProjectForm:
    def test_a_valid_post_saves_the_record(self, app: Flask, client: FlaskClient) -> None:
        post(
            client,
            "project",
            **{
                **PROJECT_FORM,
                "name": "Renamed",
                "jira_url": "https://x.atlassian.net",
                "jira_project_key": "SOD",
                "jira_epic": "SOD-9",
                "forge_org": "acme",
                "forge_repo": "widgets",
                "pass_level": "3",
            },
        )
        config = catalog_of(app).require(PROJECT_ID)
        assert config.name == "Renamed"
        assert config.jira.epic == "SOD-9"
        assert config.forge.repo == "widgets"
        assert config.rules.pass_level == 3
        assert config.updated_by == DEV_USER

    def test_an_epic_from_another_project_is_refused(self, app: Flask, client: FlaskClient) -> None:
        post(
            client, "project", **{**PROJECT_FORM, "jira_project_key": "SOD", "jira_epic": "OTHER-1"}
        )
        assert catalog_of(app).require(PROJECT_ID).jira.epic == ""
        assert "OTHER" in client.get(SETTINGS).text

    def test_a_runnable_project_needs_a_repository(self, app: Flask, client: FlaskClient) -> None:
        post(
            client,
            "project",
            **{
                **PROJECT_FORM,
                "jira_url": "https://x.atlassian.net",
                "jira_project_key": "SOD",
                "jira_epic": "SOD-9",
            },
        )
        assert catalog_of(app).require(PROJECT_ID).jira.epic == ""
        assert "names no repository" in client.get(SETTINGS).text

    def test_the_form_shows_the_stored_values(self, app: Flask, client: FlaskClient) -> None:
        catalog = catalog_of(app)
        held = catalog.require(PROJECT_ID)
        catalog.update(held.model_copy(update={"name": "Shown"}), by="t")
        assert 'value="Shown"' in client.get(SETTINGS).text


class TestMembers:
    def test_a_grant_writes_the_acl_and_the_user(self, app: Flask, client: FlaskClient) -> None:
        post(client, "members", user_id="You@Example.com", role="actor")
        assert catalog_of(app).require(PROJECT_ID).acl == {"you@example.com": Role.ACTOR}
        assert app.extensions[EXTENSION_KEY].users.get("you@example.com") is not None

    def test_a_revoke_removes_the_member(self, app: Flask, client: FlaskClient) -> None:
        post(client, "members", user_id="you@example.com", role="watcher")
        post(client, "members/revoke", user_id="you@example.com")
        assert catalog_of(app).require(PROJECT_ID).acl == {}

    def test_an_owner_cannot_revoke_themself(self, app: Flask, client: FlaskClient) -> None:
        catalog_of(app).grant(PROJECT_ID, DEV_USER, Role.OWNER, by="t")
        post(client, "members/revoke", user_id=DEV_USER)
        assert DEV_USER in catalog_of(app).require(PROJECT_ID).acl
        assert "cannot revoke your own role" in client.get(SETTINGS).text

    def test_a_bad_address_flashes_the_reason(self, client: FlaskClient) -> None:
        post(client, "members", user_id="nobody", role="watcher")
        assert "user id" in client.get(SETTINGS).text


class TestTargets:
    def test_a_pasted_target_overrides_the_library(self, app: Flask, client: FlaskClient) -> None:
        post(client, "targets", source=TARGET_SOURCE.format(id="house-rule"))
        registry = catalog_of(app).registry_for(PROJECT_ID)
        assert "house-rule" in registry
        assert "house-rule" in client.get(SETTINGS).text

    def test_a_bad_target_is_refused_with_the_loader_message(self, client: FlaskClient) -> None:
        post(client, "targets", source="---\nid: house-rule\ntitle: T\n---\nbody\n")
        assert "rubric" in client.get(SETTINGS).text

    def test_a_shipped_target_turns_off_and_on(self, app: Flask, client: FlaskClient) -> None:
        post(client, "targets/disable", target_id=TARGET_IDS[0])
        assert TARGET_IDS[0] not in catalog_of(app).registry_for(PROJECT_ID)
        post(client, "targets/disable", target_id=TARGET_IDS[0])
        assert TARGET_IDS[0] in catalog_of(app).registry_for(PROJECT_ID)

    def test_an_override_is_removed(self, app: Flask, client: FlaskClient) -> None:
        post(client, "targets", source=TARGET_SOURCE.format(id="house-rule"))
        post(client, "targets/remove", target_id="house-rule")
        assert "house-rule" not in catalog_of(app).registry_for(PROJECT_ID)


class TestModelsAndBudget:
    def test_every_platform_role_lists_as_a_platform_default(
        self, app: Flask, client: FlaskClient
    ) -> None:
        """An owner reads what the project will run without opening the platform page."""
        body = client.get(SETTINGS).text
        platform = catalog_of(app).settings_for(PROJECT_ID).models
        assert platform
        for role, model in platform.items():
            assert f"<td>{role}</td>" in body
            assert f"<code>{model}</code>" in body
        card = models_card(body)
        assert card.count("platform default</span>") == len(platform)
        assert "this project</span>" not in card

    def test_the_table_says_whether_each_seat_can_start(
        self, app: Flask, client: FlaskClient
    ) -> None:
        """The same columns the platform page shows, so an owner reads one shape."""
        body = client.get(SETTINGS).text
        for heading in ("<th>Backend</th>", "<th>State</th>", "<th>Unset and required</th>"):
            assert heading in body
        platform = catalog_of(app).settings_for(PROJECT_ID).models
        assert body.count('<tr class="status-') == len(platform)
        assert "<td>ready</td>" in body or "<td>cannot start</td>" in body

    def test_an_override_the_registry_cannot_read_says_so(self, client: FlaskClient) -> None:
        post(client, "models", role="actor", model="nowhere:model")
        body = client.get(SETTINGS).text
        assert "not in the registry" in body

    def test_an_override_reads_as_this_project_beside_the_default(
        self, app: Flask, client: FlaskClient
    ) -> None:
        platform = catalog_of(app).settings_for(PROJECT_ID).models
        role, default = next(iter(sorted(platform.items())))
        post(client, "models", role=role, model="test:override")
        body = client.get(SETTINGS).text
        card = models_card(body)
        assert "this project</span>" in card
        assert "<code>test:override</code>" in card
        assert f"platform default: <code>{default}</code>" in card
        assert card.count("platform default</span>") == len(platform) - 1

    def test_an_override_for_a_role_the_platform_lacks_still_lists(
        self, client: FlaskClient
    ) -> None:
        post(client, "models", role="house.role", model="test:house")
        body = client.get(SETTINGS).text
        assert "<td>house.role</td>" in body
        assert "<code>test:house</code>" in body
        assert "platform default: <code></code>" not in body

    def test_a_model_override_sets_and_removes(self, app: Flask, client: FlaskClient) -> None:
        post(client, "models", role="actor", model="test")
        assert catalog_of(app).require(PROJECT_ID).models == {"actor": "test"}
        assert catalog_of(app).settings_for(PROJECT_ID).models["actor"] == "test"
        post(client, "models/remove", key="actor")
        assert catalog_of(app).require(PROJECT_ID).models == {}

    def test_every_budget_field_lists_as_a_platform_default(
        self, app: Flask, client: FlaskClient
    ) -> None:
        """The same shape as the seats table, so an owner reads every ceiling in one place."""
        from sodbreak.config import BudgetSettings

        body = client.get(SETTINGS).text
        platform = catalog_of(app).settings_for(PROJECT_ID).budget
        for name in BudgetSettings.model_fields:
            assert f"<code>{name}</code>" in body
        assert str(platform.max_cycle_usd) in body
        assert "Tokens one Act turn a person asked for may use" in body
        assert body.count("platform default</span>") >= len(BudgetSettings.model_fields)

    def test_a_budget_override_reads_as_this_project_beside_the_default(
        self, app: Flask, client: FlaskClient
    ) -> None:
        default = catalog_of(app).settings_for(PROJECT_ID).budget.max_cycle_usd
        post(client, "budget", key="max_cycle_usd", value="3")
        body = client.get(SETTINGS).text
        assert "this project</span>" in body
        assert f"platform default: {default}" in body
        assert 'name="key" value="max_cycle_usd"' in body

    def test_a_budget_override_sets_and_removes(self, app: Flask, client: FlaskClient) -> None:
        post(client, "budget", key="max_cycle_usd", value="3")
        assert catalog_of(app).settings_for(PROJECT_ID).budget.max_cycle_usd == pytest.approx(3.0)
        post(client, "budget/remove", key="max_cycle_usd")
        assert catalog_of(app).require(PROJECT_ID).budget == {}

    def test_an_unknown_budget_field_is_refused(self, app: Flask, client: FlaskClient) -> None:
        post(client, "budget", key="max_cycle_dollars", value="3")
        assert catalog_of(app).require(PROJECT_ID).budget == {}
        assert "max_cycle_dollars" in client.get(SETTINGS).text

    def test_a_value_that_is_not_a_number_is_refused(self, app: Flask, client: FlaskClient) -> None:
        post(client, "budget", key="max_cycle_usd", value="lots")
        assert catalog_of(app).require(PROJECT_ID).budget == {}


class TestSecrets:
    def test_a_secret_is_set_and_never_shown(self, app: Flask, client: FlaskClient) -> None:
        post(
            client,
            "secrets",
            name="jira_token",
            value="not-a-real-token-value",
            kind="credential",
            note="the board",
        )
        store = catalog_of(app).secrets(PROJECT_ID)
        assert store.reveal("JIRA_TOKEN") == "not-a-real-token-value"
        body = client.get(SETTINGS).text
        assert "JIRA_TOKEN" in body
        assert "the board" in body
        assert "not-a-real-token-value" not in body

    def test_the_secret_reaches_the_project_settings(self, app: Flask, client: FlaskClient) -> None:
        post(
            client, "secrets", name="JIRA_TOKEN", value="not-a-real-token-value", kind="credential"
        )
        resolved = catalog_of(app).settings_for(PROJECT_ID)
        assert resolved.jira_token is not None
        assert resolved.jira_token.get_secret_value() == "not-a-real-token-value"

    def test_a_secret_is_deleted(self, app: Flask, client: FlaskClient) -> None:
        post(client, "secrets", name="X_KEY", value="v", kind="other")
        post(client, "secrets/delete", name="X_KEY")
        assert catalog_of(app).secrets(PROJECT_ID).get("X_KEY") is None

    def test_no_key_means_no_form_and_a_refusal(
        self, records: MemoryRecordStore, no_config_file: Any
    ) -> None:
        blobs = MemoryBlobStore()
        seed(records, blobs)
        app = make_app(records, blobs, make_registry(), secrets_key=None)
        client = app.test_client()
        assert "SODBREAK_SECRETS_KEY" in client.get(SETTINGS).text
        client.post(f"{SETTINGS}secrets", data={"name": "X", "value": "v", "kind": "other"})
        assert "SODBREAK_SECRETS_KEY" in client.get(SETTINGS).text
        assert catalog_of(app).secrets(PROJECT_ID).names() == []


class TestTheQueueSwitch:
    def test_the_page_carries_the_switch_and_returns_to_itself(self, client: FlaskClient) -> None:
        assert "Pause the queue" in client.get(SETTINGS).text
        response = client.post(
            f"/p/{PROJECT_ID}/project/pause", data={"pause": "Pause the queue", "back": "settings"}
        )
        assert response.headers["Location"].endswith(SETTINGS)
        assert "Resume the queue" in client.get(SETTINGS).text


class TestForgeAccess:
    """The card says which credential reaches the repository, and proves it on request."""

    @staticmethod
    def scratch(tmp_path: Path) -> Path:
        import subprocess

        repo = tmp_path / "upstream"
        repo.mkdir()
        for arguments in (
            ["init", "--quiet", "--initial-branch=main", "."],
            ["config", "user.email", "test@example.invalid"],
            ["config", "user.name", "sodbreak test"],
            ["config", "commit.gpgsign", "false"],
        ):
            subprocess.run(["git", *arguments], cwd=repo, check=True, capture_output=True)
        (repo / "README.md").write_text("# upstream\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "--quiet", "-m", "chore: first"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        return repo

    def test_the_card_names_both_rows_and_the_gap(self, client: FlaskClient) -> None:
        """The test platform holds no forge token, so both rows read none and the card says so."""
        body = client.get(SETTINGS).text
        assert "Forge access" in body
        assert "pull requests, through the github API" in body
        assert 'tag bad">cannot start' in body
        assert "Check access" in body
        assert 'name="value"' in body

    def test_the_token_form_fixes_the_name(self, app: Flask, client: FlaskClient) -> None:
        post(client, "forge/token", value="not-a-real-token-value")
        store = catalog_of(app).secrets(PROJECT_ID)
        assert store.reveal("GITHUB_TOKEN") == "not-a-real-token-value"
        body = client.get(SETTINGS).text
        assert "repository token, set on the page" in body
        assert "git over HTTPS and the GitHub API" in body
        assert "not-a-real-token-value" not in body
        assert body.count("this project</span>") >= 2

    def test_a_deploy_key_lands_and_picks_ssh(self, app: Flask, client: FlaskClient) -> None:
        post(client, "forge/token", value="not-a-real-token-value")
        post(client, "forge/key", value="-----BEGIN OPENSSH PRIVATE KEY-----\nnope\n-----END-----")
        assert catalog_of(app).secrets(PROJECT_ID).get("FORGE_DEPLOY_KEY") is not None
        body = client.get(SETTINGS).text
        assert "git, over ssh" in body
        assert "project deploy key" in body
        assert "git over SSH" in body

    def test_a_deploy_key_is_refused_on_bitbucket_cloud(
        self, app: Flask, client: FlaskClient
    ) -> None:
        catalog = catalog_of(app)
        config = catalog.require(PROJECT_ID)
        catalog.update(
            config.model_copy(
                update={"forge": config.forge.model_copy(update={"kind": "bitbucket"})}
            ),
            by="test",
        )
        body = client.get(SETTINGS).text
        assert "read only" in body
        assert 'action="/p/sodbreak/settings/forge/key"' not in body
        post(client, "forge/key", value="nope")
        assert catalog.secrets(PROJECT_ID).get("FORGE_DEPLOY_KEY") is None
        assert "cannot push" in client.get(SETTINGS).text

    def test_a_self_hosted_forge_offers_the_hosts_form(
        self, app: Flask, client: FlaskClient
    ) -> None:
        catalog = catalog_of(app)
        config = catalog.require(PROJECT_ID)
        catalog.update(
            config.model_copy(
                update={
                    "forge": config.forge.model_copy(
                        update={"base_url": "https://git.example.invalid"}
                    )
                }
            ),
            by="test",
        )
        assert "FORGE_KNOWN_HOSTS" in client.get(SETTINGS).text
        post(client, "forge/hosts", value="git.example.invalid ssh-ed25519 AAAA")
        assert catalog.secrets(PROJECT_ID).reveal("FORGE_KNOWN_HOSTS").startswith("git.example")

    def test_check_access_reaches_a_local_repository(
        self, app: Flask, client: FlaskClient, tmp_path: Path
    ) -> None:
        catalog = catalog_of(app)
        config = catalog.require(PROJECT_ID)
        catalog.update(
            config.model_copy(
                update={
                    "forge": config.forge.model_copy(
                        update={"repo_url": str(self.scratch(tmp_path))}
                    )
                }
            ),
            by="test",
        )
        body = client.get(SETTINGS).text
        assert "git, over local" in body
        assert 'tag bad">cannot start' not in body
        post(client, "forge/check", check="Check access")
        body = client.get(SETTINGS).text
        assert "git reached" in body
        assert "main is at" in body

    def test_check_access_refuses_a_broken_pairing_first(self, client: FlaskClient) -> None:
        """No probe runs against a credential the picture already says cannot work."""
        post(client, "forge/check", check="Check access")
        body = client.get(SETTINGS).text
        assert "No github token is set" in body
        assert "git reached" not in body


class TestTheSecretRunKinds:
    def test_the_form_narrows_the_runs(self, app: Flask, client: FlaskClient) -> None:
        from sodbreak.models.project import SecretUse

        post(
            client,
            "secrets",
            name="DASHBOARD_KEY",
            value="not-a-real-dashboard-key",
            kind="other",
            expose_to_sandbox="y",
            use_ops="y",
        )
        secret = catalog_of(app).secrets(PROJECT_ID).get("DASHBOARD_KEY")
        assert secret is not None
        assert secret.uses == [SecretUse.OPS]
        body = client.get(SETTINGS).text
        assert '<span class="tag ok">ops</span>' in body
        assert '<span class="tag ok">cycle</span>' not in body

    def test_a_sandbox_secret_with_no_run_is_flagged(self, client: FlaskClient) -> None:
        post(
            client,
            "secrets",
            name="LONELY_KEY",
            value="not-a-real-lonely-key",
            kind="other",
            expose_to_sandbox="y",
        )
        assert "no run may read it" in client.get(SETTINGS).text

    def test_a_host_secret_shows_no_runs(self, client: FlaskClient) -> None:
        post(
            client, "secrets", name="JIRA_TOKEN", value="not-a-real-token-value", kind="credential"
        )
        body = client.get(SETTINGS).text
        assert "every run" not in body


class TestTheJobsCap:
    """How many ephemeral Jobs a project may run at once, an admin's field."""

    def test_the_card_reads_the_platform_default(self, client: FlaskClient) -> None:
        body = client.get(SETTINGS).text
        assert "jobs at once" in body
        assert 'action="/p/sodbreak/settings/max-jobs"' in body

    def test_an_admin_sets_and_clears_it(self, app: Flask, client: FlaskClient) -> None:
        post(client, "max-jobs", max_jobs="3")
        assert catalog_of(app).require(PROJECT_ID).max_jobs == 3
        body = client.get(SETTINGS).text
        assert "may run 3 jobs at once" in body
        assert "platform default: 2" in body
        post(client, "max-jobs", max_jobs="")
        assert catalog_of(app).require(PROJECT_ID).max_jobs is None

    def test_a_bad_value_is_refused(self, app: Flask, client: FlaskClient) -> None:
        post(client, "max-jobs", max_jobs="0")
        assert catalog_of(app).require(PROJECT_ID).max_jobs is None
        assert "whole number" in client.get(SETTINGS).text
