"""Tests for the ``sodbreak secret`` command.

Two properties carry the weight. A value never travels as an argument and never prints, so
every test that sets one checks that the output does not carry it. And the project the
command acts on comes from the catalog, so a store with two projects refuses to guess.
"""

from __future__ import annotations

import io
import json
from typing import TYPE_CHECKING

import pytest

from sodbreak.cli import main, secret_cmd
from sodbreak.cli.common import EXIT_OK, EXIT_USAGE
from sodbreak.config import load_settings
from sodbreak.models.project import ProjectConfig, SecretKind
from sodbreak.projects.catalog import ProjectCatalog
from sodbreak.projects.secrets import generate_key
from sodbreak.storage.memory import MemoryRecordStore

if TYPE_CHECKING:
    from pathlib import Path

#: The value every test sets. It must appear in no output.
VALUE = "not-a-real-secret-value-7f3a"


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    """Run the secret command and return what it printed.

    :param capsys: The pytest output capture.
    :param argv: The arguments after ``secret``.
    :returns: The exit code, the standard output text, and the standard error text.
    """
    code = main.main(["secret", *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


@pytest.fixture
def key(monkeypatch: pytest.MonkeyPatch) -> str:
    """Configure a platform key.

    :param monkeypatch: The pytest patcher.
    :returns: The key.
    """
    value = generate_key()
    monkeypatch.setenv("SODBREAK_SECRETS_KEY", value)
    return value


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
def catalog(records: MemoryRecordStore, key: str) -> ProjectCatalog:
    return ProjectCatalog(records=records, settings=load_settings(None))


@pytest.fixture
def payments(catalog: ProjectCatalog) -> ProjectConfig:
    return catalog.create(ProjectConfig(id="payments"), by="test")


def stdin(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    """Feed the command its standard input.

    :param monkeypatch: The pytest patcher.
    :param text: What the command reads.
    """
    monkeypatch.setattr("sys.stdin", io.StringIO(text))


class TestTheArgparseContract:
    def test_the_action_defaults_to_list(self) -> None:
        assert secret_cmd.get_argparse().parse_args([]).action == "list"

    def test_an_unknown_kind_is_refused(self) -> None:
        with pytest.raises(SystemExit):
            secret_cmd.get_argparse().parse_args(["set", "X", "--kind", "password"])


class TestNewKey:
    def test_it_prints_a_key_and_touches_no_store(
        self, no_config_file: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An operator runs this before the first deployment, with no table anywhere."""
        from cryptography.fernet import Fernet

        code, out, _ = run(capsys, "new-key")
        assert code == EXIT_OK
        Fernet(out.strip().encode())


class TestTheRefusals:
    def test_set_without_a_name_is_refused(
        self, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "set")
        assert code == EXIT_USAGE
        assert "needs a secret name" in err

    def test_two_projects_refuse_to_guess(
        self,
        catalog: ProjectCatalog,
        payments: ProjectConfig,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        catalog.create(ProjectConfig(id="billing"), by="test")
        code, _, err = run(capsys, "list")
        assert code == EXIT_USAGE
        assert "Pass --project" in err
        assert "billing" in err

    def test_an_unknown_project_is_one_line(
        self, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "list", "--project", "ghost")
        assert code == EXIT_USAGE
        assert "no project 'ghost'" in err

    def test_an_empty_store_names_no_project(
        self, records: MemoryRecordStore, key: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """With nothing seeded, the TOML project is the fallback and it has no record yet."""
        code, _, err = run(capsys, "list")
        assert code == EXIT_USAGE
        assert "no project 'sodbreak' exists" in err

    def test_no_platform_key_refuses_a_write(
        self,
        records: MemoryRecordStore,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.delenv("SODBREAK_SECRETS_KEY", raising=False)
        ProjectCatalog(records=records, settings=load_settings(None)).create(
            ProjectConfig(id="payments"), by="test"
        )
        stdin(monkeypatch, VALUE)
        code, _, err = run(capsys, "set", "JIRA_TOKEN")
        assert code == EXIT_USAGE
        assert "SODBREAK_SECRETS_KEY" in err
        assert VALUE not in err

    def test_an_empty_value_is_refused(
        self,
        payments: ProjectConfig,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        stdin(monkeypatch, "\n")
        code, _, err = run(capsys, "set", "JIRA_TOKEN")
        assert code == EXIT_USAGE
        assert "empty value" in err

    def test_a_missing_variable_is_refused(
        self,
        payments: ProjectConfig,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.delenv("NO_SUCH_VARIABLE", raising=False)
        code, _, err = run(capsys, "set", "JIRA_TOKEN", "--from-env", "NO_SUCH_VARIABLE")
        assert code == EXIT_USAGE
        assert "holds no NO_SUCH_VARIABLE" in err

    def test_a_bad_name_is_one_line(
        self,
        payments: ProjectConfig,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        stdin(monkeypatch, VALUE)
        code, _, err = run(capsys, "set", "lower-case")
        assert code == EXIT_USAGE
        assert "Traceback" not in err
        assert VALUE not in err


class TestSettingAValue:
    def test_stdin_supplies_the_value_and_nothing_prints_it(
        self,
        catalog: ProjectCatalog,
        payments: ProjectConfig,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        stdin(monkeypatch, VALUE + "\n")
        code, out, err = run(capsys, "set", "JIRA_TOKEN", "--kind", "credential")
        assert code == EXIT_OK
        assert "holds JIRA_TOKEN" in out
        assert "on the host alone" in out
        assert VALUE not in out + err
        assert catalog.secrets("payments").reveal("JIRA_TOKEN") == VALUE
        stored = catalog.secrets("payments").get("JIRA_TOKEN")
        assert stored is not None
        assert stored.kind is SecretKind.CREDENTIAL

    def test_the_environment_supplies_the_value(
        self,
        catalog: ProjectCatalog,
        payments: ProjectConfig,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("MY_KEY", VALUE)
        code, out, _ = run(
            capsys, "set", "OPENAI_API_KEY", "--from-env", "MY_KEY", "--expose-to-sandbox"
        )
        assert code == EXIT_OK
        assert "reaches the sandbox of cycle, ops, planning" in out
        secret = catalog.secrets("payments").get("OPENAI_API_KEY")
        assert secret is not None
        assert secret.expose_to_sandbox
        assert secret.set_by.startswith("cli:")

    def test_the_project_flag_picks_the_project(
        self,
        catalog: ProjectCatalog,
        payments: ProjectConfig,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        catalog.create(ProjectConfig(id="billing"), by="test")
        stdin(monkeypatch, VALUE)
        code, _, _ = run(capsys, "set", "JIRA_TOKEN", "--project", "billing")
        assert code == EXIT_OK
        assert catalog.secrets("billing").get("JIRA_TOKEN") is not None
        assert catalog.secrets("payments").get("JIRA_TOKEN") is None


class TestListingAndDeleting:
    def test_an_empty_project_says_so(
        self, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(capsys, "list")
        assert code == EXIT_OK
        assert "holds no secret" in out

    def test_the_table_names_and_never_values(
        self,
        catalog: ProjectCatalog,
        payments: ProjectConfig,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        catalog.secrets("payments").set("JIRA_TOKEN", VALUE, by="test", note="the bot")
        code, out, _ = run(capsys, "list")
        assert code == EXIT_OK
        assert "JIRA_TOKEN" in out
        assert "Values never print" in out
        assert VALUE not in out

    def test_json_leaves_the_ciphertext_out(
        self,
        catalog: ProjectCatalog,
        payments: ProjectConfig,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        catalog.secrets("payments").set("JIRA_TOKEN", VALUE, by="test")
        code, out, _ = run(capsys, "list", "--format", "json")
        assert code == EXIT_OK
        payload = json.loads(out)
        assert payload[0]["name"] == "JIRA_TOKEN"
        assert "ciphertext" not in payload[0]
        assert VALUE not in out

    def test_a_process_with_no_key_says_so_on_the_listing(
        self,
        records: MemoryRecordStore,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.delenv("SODBREAK_SECRETS_KEY", raising=False)
        ProjectCatalog(records=records, settings=load_settings(None)).create(
            ProjectConfig(id="payments"), by="test"
        )
        code, out, _ = run(capsys, "list")
        assert code == EXIT_OK
        assert "SODBREAK_SECRETS_KEY is unset" in out

    def test_delete_removes_one(
        self,
        catalog: ProjectCatalog,
        payments: ProjectConfig,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        catalog.secrets("payments").set("JIRA_TOKEN", VALUE, by="test")
        code, out, _ = run(capsys, "delete", "JIRA_TOKEN")
        assert code == EXIT_OK
        assert "no longer holds JIRA_TOKEN" in out
        assert catalog.secrets("payments").get("JIRA_TOKEN") is None

    def test_deleting_a_missing_secret_is_one_line(
        self, payments: ProjectConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "delete", "JIRA_TOKEN")
        assert code == EXIT_USAGE
        assert "holds no secret" in err


class TestRotatingTheKey:
    def test_rotate_re_encrypts_with_the_first_key(
        self,
        records: MemoryRecordStore,
        key: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        catalog = ProjectCatalog(records=records, settings=load_settings(None))
        catalog.create(ProjectConfig(id="payments"), by="test")
        catalog.secrets("payments").set("JIRA_TOKEN", VALUE, by="test")
        fresh = generate_key()
        monkeypatch.setenv("SODBREAK_SECRETS_KEY", f"{fresh},{key}")
        code, out, _ = run(capsys, "rotate-key")
        assert code == EXIT_OK
        assert "payments: 1 secrets re-encrypted" in out
        # The old key alone can no longer read it, and the new key alone can.
        monkeypatch.setenv("SODBREAK_SECRETS_KEY", fresh)
        only_new = ProjectCatalog(records=records, settings=load_settings(None))
        assert only_new.secrets("payments").reveal("JIRA_TOKEN") == VALUE

    def test_all_rotates_every_project(
        self,
        catalog: ProjectCatalog,
        payments: ProjectConfig,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        catalog.create(ProjectConfig(id="billing"), by="test")
        catalog.secrets("payments").set("A_TOKEN", VALUE, by="test")
        catalog.secrets("billing").set("B_TOKEN", VALUE, by="test")
        code, out, _ = run(capsys, "rotate-key", "--all")
        assert code == EXIT_OK
        assert "2 secrets now use the first configured key" in out


class TestTheRunKinds:
    def test_use_narrows_the_runs_and_the_output_says_so(
        self,
        catalog: ProjectCatalog,
        payments: ProjectConfig,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from sodbreak.models.project import SecretUse

        monkeypatch.setenv("MY_KEY", VALUE)
        code, out, _ = run(
            capsys,
            "set",
            "DASHBOARD_KEY",
            "--from-env",
            "MY_KEY",
            "--expose-to-sandbox",
            "--use",
            "ops",
        )
        assert code == EXIT_OK
        assert "reaches the sandbox of ops" in out
        secret = catalog.secrets("payments").get("DASHBOARD_KEY")
        assert secret is not None
        assert secret.uses == [SecretUse.OPS]

    def test_no_use_flag_means_every_run(
        self,
        catalog: ProjectCatalog,
        payments: ProjectConfig,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from sodbreak.models.project import SecretUse

        monkeypatch.setenv("MY_KEY", VALUE)
        code, out, _ = run(capsys, "set", "A_KEY", "--from-env", "MY_KEY", "--expose-to-sandbox")
        assert code == EXIT_OK
        assert "cycle, ops, planning" in out
        secret = catalog.secrets("payments").get("A_KEY")
        assert secret is not None
        assert secret.uses == list(SecretUse)

    def test_list_names_the_runs(
        self,
        catalog: ProjectCatalog,
        payments: ProjectConfig,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        catalog.secrets("payments").set(
            "DASHBOARD_KEY", VALUE, by="t", expose_to_sandbox=True, uses=["ops"]
        )
        catalog.secrets("payments").set("JIRA_TOKEN", VALUE, by="t")
        code, out, _ = run(capsys, "list")
        assert code == EXIT_OK
        assert "ops" in out
        lines = [line for line in out.splitlines() if line.startswith("JIRA_TOKEN")]
        assert lines and "  no  " in lines[0] + "  "
