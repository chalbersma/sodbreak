"""Tests for the ``sodbreak user`` command.

Three properties carry the weight. ``grant`` works before the first login, because that is
how the first admin of a fresh deployment gets named. A minted token prints once and the
store holds no copy of it. And every refusal is one line and an exit code rather than a
traceback.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from sodbreak.auth.tokens import read_token
from sodbreak.auth.users import UserDirectory
from sodbreak.cli import main
from sodbreak.cli.common import EXIT_OK, EXIT_USAGE
from sodbreak.models.auth import UserKind
from sodbreak.storage.memory import MemoryRecordStore
from test_auth_users import claims

if TYPE_CHECKING:
    from pathlib import Path

#: A signing key the tests set, and never a real one.
KEY = "not-a-real-signing-key-but-long-enough"


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    """Run the user command and return what it printed.

    :param capsys: The pytest output capture.
    :param argv: The arguments after ``user``.
    :returns: The exit code, the standard output text, and the standard error text.
    """
    code = main.main(["user", *argv])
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
def users(records: MemoryRecordStore) -> UserDirectory:
    return UserDirectory(records=records)


class TestTheArgparseContract:
    def test_the_action_defaults_to_list(self) -> None:
        from sodbreak.cli import user_cmd

        assert user_cmd.get_argparse().parse_args([]).action == "list"

    def test_an_unknown_action_is_refused(self) -> None:
        from sodbreak.cli import user_cmd

        with pytest.raises(SystemExit):
            user_cmd.get_argparse().parse_args(["promote"])


class TestTheRefusals:
    def test_an_action_without_a_user_is_refused(
        self, records: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "disable")
        assert code == EXIT_USAGE
        assert "needs a user id" in err

    def test_grant_needs_the_word_admin(
        self, records: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "grant", "you@example.com")
        assert code == EXIT_USAGE
        assert "word admin" in err

    def test_an_unknown_user_is_one_line(
        self, records: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "show", "ghost@example.com")
        assert code == EXIT_USAGE
        assert "no user" in err
        assert "Traceback" not in err

    def test_revoking_admin_from_nobody_is_one_line(
        self, records: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "revoke", "ghost@example.com", "admin")
        assert code == EXIT_USAGE
        assert "user error" in err

    def test_a_bad_user_id_is_one_line(
        self, records: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "grant", "not an email", "admin")
        assert code == EXIT_USAGE
        assert "user error" in err


class TestListing:
    def test_an_empty_store_says_so(
        self, records: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(capsys)
        assert code == EXIT_OK
        assert "no account" in out

    def test_the_table_names_every_account(
        self, users: UserDirectory, capsys: pytest.CaptureFixture[str]
    ) -> None:
        users.upsert_on_login(claims())
        users.ensure("svc:ci", by="test", kind=UserKind.SERVICE)
        code, out, _ = run(capsys, "list")
        assert code == EXIT_OK
        assert "you@example.com" in out
        assert "svc:ci" in out
        assert "2 accounts" in out

    def test_json_prints_the_stored_models(
        self, users: UserDirectory, capsys: pytest.CaptureFixture[str]
    ) -> None:
        users.upsert_on_login(claims())
        code, out, _ = run(capsys, "list", "--format", "json")
        assert code == EXIT_OK
        assert json.loads(out)[0]["id"] == "you@example.com"


class TestGrantingAdmin:
    def test_grant_works_before_the_first_login(
        self, users: UserDirectory, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The first admin of a fresh deployment is named here, before anyone logged in."""
        code, out, _ = run(capsys, "grant", "Admin@Example.com", "admin")
        assert code == EXIT_OK
        assert "admin@example.com is a platform admin" in out
        user = users.get("admin@example.com")
        assert user is not None
        assert user.is_admin

    def test_the_login_then_fills_in_the_placeholder(
        self, users: UserDirectory, capsys: pytest.CaptureFixture[str]
    ) -> None:
        run(capsys, "grant", "you@example.com", "admin")
        user = users.upsert_on_login(claims())
        assert user.is_admin
        assert user.subject == "sub-1"

    def test_revoke_takes_the_flag_away(
        self, users: UserDirectory, capsys: pytest.CaptureFixture[str]
    ) -> None:
        run(capsys, "grant", "you@example.com", "admin")
        code, out, _ = run(capsys, "revoke", "you@example.com", "admin")
        assert code == EXIT_OK
        assert "no longer" in out
        assert not users.require("you@example.com").is_admin

    def test_a_service_principal_is_created_as_one(
        self, users: UserDirectory, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, _ = run(capsys, "grant", "svc:deploy", "admin", "--service")
        assert code == EXIT_OK
        assert users.require("svc:deploy").is_service


class TestDisablingAndResetting:
    def test_disable_and_enable_round_trip(
        self, users: UserDirectory, capsys: pytest.CaptureFixture[str]
    ) -> None:
        users.upsert_on_login(claims())
        code, out, _ = run(capsys, "disable", "you@example.com")
        assert code == EXIT_OK
        assert "is disabled" in out
        assert users.require("you@example.com").disabled
        code, out, _ = run(capsys, "enable", "you@example.com")
        assert code == EXIT_OK
        assert not users.require("you@example.com").disabled

    def test_reset_subject_forgets_the_pin(
        self, users: UserDirectory, capsys: pytest.CaptureFixture[str]
    ) -> None:
        users.upsert_on_login(claims())
        code, out, _ = run(capsys, "reset-subject", "you@example.com")
        assert code == EXIT_OK
        assert "no pinned subject" in out
        assert users.require("you@example.com").subject is None

    def test_show_prints_the_account(
        self, users: UserDirectory, capsys: pytest.CaptureFixture[str]
    ) -> None:
        users.upsert_on_login(claims())
        code, out, _ = run(capsys, "show", "you@example.com")
        assert code == EXIT_OK
        assert "subject       sub-1" in out
        assert "(none)" in out  # no tokens

    def test_show_as_json_carries_the_tokens(
        self,
        users: UserDirectory,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("SODBREAK_WEB_SECRET_KEY", KEY)
        users.upsert_on_login(claims())
        run(capsys, "token", "you@example.com", "--name", "laptop")
        code, out, _ = run(capsys, "show", "you@example.com", "--format", "json")
        assert code == EXIT_OK
        payload = json.loads(out)
        assert payload["user"]["id"] == "you@example.com"
        assert payload["tokens"][0]["name"] == "laptop"


class TestTokens:
    @pytest.fixture
    def signing_key(self, monkeypatch: pytest.MonkeyPatch) -> str:
        monkeypatch.setenv("SODBREAK_WEB_SECRET_KEY", KEY)
        return KEY

    def test_a_minted_token_prints_once_and_verifies(
        self, users: UserDirectory, signing_key: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        users.upsert_on_login(claims())
        code, out, _ = run(capsys, "token", "you@example.com", "--name", "laptop")
        assert code == EXIT_OK
        assert "prints once" in out
        encoded = out.strip().splitlines()[-1]
        verified = read_token(encoded, key=signing_key)
        assert verified.user_id == "you@example.com"
        stored = users.tokens("you@example.com")
        assert len(stored) == 1
        assert stored[0].name == "laptop"
        assert encoded not in json.dumps([token.model_dump(mode="json") for token in stored])

    def test_json_output_carries_the_token_and_the_record(
        self, users: UserDirectory, signing_key: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        users.upsert_on_login(claims())
        code, out, _ = run(capsys, "token", "you@example.com", "--format", "json")
        assert code == EXIT_OK
        payload = json.loads(out)
        assert payload["token"]["user_id"] == "you@example.com"
        assert read_token(payload["jwt"], key=signing_key).jti == payload["token"]["jti"]

    def test_the_days_flag_is_capped_by_the_configured_ceiling(
        self, users: UserDirectory, signing_key: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        users.upsert_on_login(claims())
        code, out, _ = run(
            capsys, "token", "you@example.com", "--days", "100000", "--format", "json"
        )
        assert code == EXIT_OK
        token = json.loads(out)["token"]
        import datetime as dt

        created = dt.datetime.fromisoformat(token["created_at"])
        expires = dt.datetime.fromisoformat(token["expires_at"])
        assert (expires - created).days <= 90

    def test_no_signing_key_is_refused(
        self, users: UserDirectory, capsys: pytest.CaptureFixture[str]
    ) -> None:
        users.upsert_on_login(claims())
        code, _, err = run(capsys, "token", "you@example.com")
        assert code == EXIT_USAGE
        assert "SODBREAK_API_TOKEN_KEY" in err

    def test_tokens_lists_and_revoke_token_revokes(
        self, users: UserDirectory, signing_key: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        users.upsert_on_login(claims())
        run(capsys, "token", "you@example.com", "--name", "laptop")
        jti = users.tokens("you@example.com")[0].jti
        code, out, _ = run(capsys, "tokens", "you@example.com")
        assert code == EXIT_OK
        assert jti in out
        assert "expires" in out
        code, out, _ = run(capsys, "revoke-token", "you@example.com", jti)
        assert code == EXIT_OK
        assert "is revoked" in out
        _, out, _ = run(capsys, "tokens", "you@example.com")
        assert "revoked" in out

    def test_revoking_an_unknown_token_is_one_line(
        self, users: UserDirectory, capsys: pytest.CaptureFixture[str]
    ) -> None:
        users.upsert_on_login(claims())
        code, _, err = run(capsys, "revoke-token", "you@example.com", "nope")
        assert code == EXIT_USAGE
        assert "holds no token" in err

    def test_revoke_token_needs_the_id(
        self, users: UserDirectory, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "revoke-token", "you@example.com")
        assert code == EXIT_USAGE
        assert "needs the token id" in err

    def test_an_account_with_no_token_says_so(
        self, users: UserDirectory, capsys: pytest.CaptureFixture[str]
    ) -> None:
        users.upsert_on_login(claims())
        code, out, _ = run(capsys, "tokens", "you@example.com")
        assert code == EXIT_OK
        assert "holds no token" in out
