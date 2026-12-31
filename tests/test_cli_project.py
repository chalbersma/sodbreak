"""Tests for the ``sodbreak project`` command.

The command is the terminal side of the project settings page, so the tests check that each
action lands on the catalog the way the page would land it, and that every refusal is one
line and an exit code.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from sodbreak.cli import main, project_cmd
from sodbreak.cli.common import EXIT_OK, EXIT_USAGE
from sodbreak.config import load_settings
from sodbreak.models.auth import Role
from sodbreak.models.project import ProjectConfig
from sodbreak.projects.catalog import ProjectCatalog
from sodbreak.storage.memory import MemoryRecordStore
from test_projects_catalog import source

if TYPE_CHECKING:
    from pathlib import Path


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    """Run the project command and return what it printed.

    :param capsys: The pytest output capture.
    :param argv: The arguments after ``project``.
    :returns: The exit code, the standard output text, and the standard error text.
    """
    code = main.main(["project", *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch, no_config_file: Path) -> MemoryRecordStore:
    """Replace the record store factory with one memory store.

    :param monkeypatch: The pytest patcher.
    :param no_config_file: The temporary working directory.
    :returns: The store every command run reads.
    """
    store = MemoryRecordStore()
    monkeypatch.setattr("sodbreak.storage.record_store", lambda _: store)
    return store


@pytest.fixture
def catalog(records: MemoryRecordStore) -> ProjectCatalog:
    return ProjectCatalog(records=records, settings=load_settings(None))


@pytest.fixture
def payments(catalog: ProjectCatalog) -> ProjectConfig:
    return catalog.create(
        ProjectConfig(
            id="payments",
            jira={"url": "https://x.atlassian.net", "project_key": "PAY", "epic": "PAY-1"},
            forge={"org": "acme", "repo": "payments"},
        ),
        by="test",
    )


class TestTheArgparseContract:
    def test_the_action_defaults_to_list(self) -> None:
        assert project_cmd.get_argparse().parse_args([]).action == "list"

    def test_set_repeats(self) -> None:
        args = project_cmd.get_argparse().parse_args(
            ["create", "x", "--set", "a=1", "--set", "b=2"]
        )
        assert args.assignments == ["a=1", "b=2"]


class TestSetPath:
    def test_a_dotted_path_builds_the_tables(self) -> None:
        data: dict[str, Any] = {}
        project_cmd.set_path(data, "jira.url", "https://x")
        assert data == {"jira": {"url": "https://x"}}

    def test_json_values_are_parsed(self) -> None:
        data: dict[str, Any] = {}
        project_cmd.set_path(data, "rules.maturity", "3")
        project_cmd.set_path(data, "enabled", "false")
        assert data == {"rules": {"maturity": 3}, "enabled": False}

    def test_text_stays_text(self) -> None:
        data: dict[str, Any] = {}
        project_cmd.set_path(data, "name", "Payments team")
        assert data["name"] == "Payments team"

    def test_an_empty_path_is_refused(self) -> None:
        with pytest.raises(ValueError, match="field path"):
            project_cmd.set_path({}, "", "x")

    def test_a_path_through_a_value_is_refused(self) -> None:
        with pytest.raises(ValueError, match="holds a value"):
            project_cmd.set_path({"name": "x"}, "name.first", "y")


class TestTheRefusals:
    def test_an_action_without_an_id_is_refused(
        self, records: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "show")
        assert code == EXIT_USAGE
        assert "needs a project id" in err

    def test_the_wrong_number_of_words_is_refused(
        self, records: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "grant", "payments", "you@example.com")
        assert code == EXIT_USAGE
        assert "USER ROLE" in err

    def test_an_unknown_project_is_one_line(
        self, records: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "show", "ghost")
        assert code == EXIT_USAGE
        assert "no project" in err
        assert "Traceback" not in err

    def test_a_set_without_an_equals_sign_is_refused(
        self, records: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "create", "x", "--set", "jira.url")
        assert code == EXIT_USAGE
        assert "equals sign" in err

    def test_a_value_the_record_refuses_names_the_field(
        self, records: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "create", "x", "--set", "rules.maturity=99")
        assert code == EXIT_USAGE
        assert "rules.maturity" in err

    def test_a_duplicate_jira_key_is_refused_with_the_rule(
        self, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(
            capsys,
            "create",
            "second",
            "--set",
            "jira.url=https://x.atlassian.net",
            "--set",
            "jira.project_key=PAY",
            "--set",
            "jira.epic=PAY-1",
            "--set",
            "forge.org=acme",
            "--set",
            "forge.repo=second",
        )
        assert code == EXIT_USAGE
        assert "already uses the Jira project PAY" in err


class TestListingAndShowing:
    def test_an_empty_store_says_to_seed(
        self, records: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(capsys)
        assert code == EXIT_OK
        assert "sodbreak project seed" in out

    def test_seed_writes_the_toml_project(
        self, catalog: ProjectCatalog, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(capsys, "seed")
        assert code == EXIT_OK
        assert "the store holds project sodbreak" in out
        assert catalog.require("sodbreak").created_by.startswith("cli:")

    def test_the_table_lists_disabled_projects_too(
        self, catalog: ProjectCatalog, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        catalog.create(ProjectConfig(id="old", enabled=False), by="test")
        code, out, _ = run(capsys, "list")
        assert code == EXIT_OK
        assert "payments" in out
        assert "old" in out
        assert "disabled" in out
        assert "2 projects" in out

    def test_json_lists_the_records(
        self, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(capsys, "list", "--format", "json")
        assert code == EXIT_OK
        assert json.loads(out)[0]["id"] == "payments"

    def test_show_prints_the_project(
        self, catalog: ProjectCatalog, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        catalog.grant("payments", "you@example.com", Role.OWNER, by="test")
        code, out, _ = run(capsys, "show", "payments")
        assert code == EXIT_OK
        assert "epic            PAY-1" in out
        assert "you@example.com" in out
        assert "owner" in out
        assert "can run         yes" in out

    def test_show_as_json_carries_the_overrides(
        self, catalog: ProjectCatalog, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        catalog.set_target_override("payments", source("extra-target"), by="test")
        code, out, _ = run(capsys, "show", "payments", "--format", "json")
        assert code == EXIT_OK
        payload = json.loads(out)
        assert payload["project"]["id"] == "payments"
        assert payload["target_overrides"] == ["extra-target"]


class TestCreateAndUpdate:
    def test_create_writes_every_set_field(
        self, catalog: ProjectCatalog, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(
            capsys,
            "create",
            "payments",
            "--name",
            "Payments",
            "--set",
            "jira.url=https://x.atlassian.net",
            "--set",
            "jira.project_key=PAY",
            "--set",
            "jira.epic=PAY-1",
            "--set",
            "forge.org=acme",
            "--set",
            "forge.repo=payments",
            "--set",
            "rules.maturity=3",
        )
        assert code == EXIT_OK
        assert "created project payments" in out
        config = catalog.require("payments")
        assert config.name == "Payments"
        assert config.jira.epic == "PAY-1"
        assert config.forge.repo == "payments"
        assert config.rules.maturity == 3
        assert config.created_by.startswith("cli:")

    def test_update_changes_one_field_and_keeps_the_rest(
        self, catalog: ProjectCatalog, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(capsys, "update", "payments", "--set", "rules.maturity=4")
        assert code == EXIT_OK
        assert "updated project payments" in out
        config = catalog.require("payments")
        assert config.rules.maturity == 4
        assert config.jira.epic == "PAY-1"

    def test_update_can_rename(
        self, catalog: ProjectCatalog, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        run(capsys, "update", "payments", "--name", "Payments v2")
        assert catalog.require("payments").name == "Payments v2"

    def test_enable_and_disable_round_trip(
        self, catalog: ProjectCatalog, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(capsys, "disable", "payments")
        assert code == EXIT_OK
        assert "is disabled" in out
        assert not catalog.require("payments").enabled
        code, out, _ = run(capsys, "enable", "payments")
        assert "is enabled" in out
        assert catalog.require("payments").enabled


class TestMembers:
    def test_grant_and_revoke(
        self, catalog: ProjectCatalog, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(capsys, "grant", "payments", "You@Example.com", "actor")
        assert code == EXIT_OK
        assert "you@example.com is actor of payments" in out
        assert catalog.require("payments").acl == {"you@example.com": Role.ACTOR}
        code, out, _ = run(capsys, "revoke", "payments", "you@example.com")
        assert code == EXIT_OK
        assert catalog.require("payments").acl == {}

    def test_an_unknown_role_is_one_line(
        self, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "grant", "payments", "you@example.com", "king")
        assert code == EXIT_USAGE
        assert "project error" in err

    def test_revoking_a_stranger_is_one_line(
        self, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "revoke", "payments", "ghost@example.com")
        assert code == EXIT_USAGE
        assert "holds no role" in err


class TestTargets:
    def test_target_set_reads_the_file(
        self,
        catalog: ProjectCatalog,
        payments: ProjectConfig,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
    ) -> None:
        path = tmp_path / "extra.md"
        path.write_text(source("extra-target"), encoding="utf-8")
        code, out, _ = run(capsys, "target-set", "payments", str(path))
        assert code == EXIT_OK
        assert "overrides target extra-target" in out
        assert "extra-target" in catalog.registry_for("payments")

    def test_a_file_that_is_not_a_target_is_one_line(
        self,
        payments: ProjectConfig,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
    ) -> None:
        path = tmp_path / "bad.md"
        path.write_text("---\nid: bad\n---\nNo rubric.\n", encoding="utf-8")
        code, _, err = run(capsys, "target-set", "payments", str(path))
        assert code == EXIT_USAGE
        assert "project error" in err

    def test_target_remove(
        self, catalog: ProjectCatalog, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        catalog.set_target_override("payments", source("extra-target"), by="test")
        code, out, _ = run(capsys, "target-remove", "payments", "extra-target")
        assert code == EXIT_OK
        assert "no longer overrides" in out
        assert catalog.target_overrides("payments") == []

    def test_removing_a_missing_override_exits_two(
        self, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(capsys, "target-remove", "payments", "extra-target")
        assert code == EXIT_USAGE
        assert "holds no override" in out

    def test_target_disable_and_enable(
        self, catalog: ProjectCatalog, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(capsys, "target-disable", "payments", "api-authn-authz")
        assert code == EXIT_OK
        assert "disables target api-authn-authz" in out
        assert catalog.require("payments").disabled_targets == ["api-authn-authz"]
        # Twice is once. The list holds no duplicate.
        run(capsys, "target-disable", "payments", "api-authn-authz")
        assert catalog.require("payments").disabled_targets == ["api-authn-authz"]
        code, out, _ = run(capsys, "target-enable", "payments", "api-authn-authz")
        assert code == EXIT_OK
        assert catalog.require("payments").disabled_targets == []


class TestModels:
    def test_model_set_and_unset(
        self, catalog: ProjectCatalog, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(capsys, "model-set", "payments", "actor", "anthropic:claude-x")
        assert code == EXIT_OK
        assert "overrides 1 model roles" in out
        assert catalog.require("payments").models == {"actor": "anthropic:claude-x"}
        code, out, _ = run(capsys, "model-unset", "payments", "actor")
        assert code == EXIT_OK
        assert catalog.require("payments").models == {}

    def test_unsetting_a_role_with_no_override_is_one_line(
        self, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "model-unset", "payments", "actor")
        assert code == EXIT_USAGE
        assert "overrides no model" in err


class TestForgeAccess:
    def test_forge_access_prints_the_picture(
        self, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(capsys, "forge-access", "payments")
        assert code == EXIT_OK
        assert "over https to https://github.com/acme/payments.git" in out
        assert "pull requests  through the github API" in out
        assert "cannot start" in out

    def test_forge_access_prints_json(
        self, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(capsys, "forge-access", "payments", "--format", "json")
        assert code == EXIT_OK
        body = json.loads(out)
        assert body["transport"] == "https"
        assert body["git"]["credential"] == "none"
        assert body["warnings"]

    def test_forge_check_exits_three_on_a_broken_pairing(
        self, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from sodbreak.cli.common import EXIT_POLICY

        code, out, _ = run(capsys, "forge-check", "payments")
        assert code == EXIT_POLICY
        assert "git            FAILED" not in out

    def test_forge_check_reaches_a_local_repository(
        self, payments: ProjectConfig, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        import subprocess

        repo = tmp_path / "upstream"
        repo.mkdir()
        for arguments in (
            ["init", "--quiet", "--initial-branch=main", "."],
            ["config", "user.email", "test@example.invalid"],
            ["config", "user.name", "sodbreak test"],
            ["config", "commit.gpgsign", "false"],
            ["commit", "--quiet", "--allow-empty", "-m", "chore: first"],
        ):
            subprocess.run(["git", *arguments], cwd=repo, check=True, capture_output=True)
        code, _, _ = run(capsys, "update", "payments", "--set", f"forge.repo_url={repo}")
        assert code == EXIT_OK
        code, out, _ = run(capsys, "forge-check", "payments")
        assert code == EXIT_OK
        assert "git            ok, main is at" in out
        assert "api" not in out.splitlines()[-1]
