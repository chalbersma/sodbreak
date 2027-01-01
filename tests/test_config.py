"""Tests for :mod:`sodbreak.config`.

Six behaviours matter more than the rest, so each one gets its own test class.

1. Precedence. A keyword argument beats the environment, and the environment beats the
   TOML file.
2. Secret handling. A TOML file cannot supply a secret, and a loaded secret never prints.
3. Private handling. This repository is public, so the tracked configuration file must hold
   no Jira site, no JQL query, and no forge coordinate. An ignored overlay file holds those.
4. Council shape. The member count, the mix cycling, and the control member rule drive
   the central experiment, so a silent change to any of them would corrupt a sweep.
5. Lookup errors. A missing role or a missing shape must name what does exist.
6. Variable names. A nested field accepts one underscore or two. ``extra="ignore"`` drops
   an unknown name in silence, so a resolver that got one name wrong would look exactly
   like a person who typed it wrong.
"""

from __future__ import annotations

import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
from pydantic import BaseModel, Field, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

from sodbreak.config import (
    DEFAULT_CONFIG_PATHS,
    DEFAULT_TIMEZONE,
    PROCESS_FORGE_FIELDS,
    PROJECT_SECRET_FIELDS,
    SECRET_FIELD_NAMES,
    ActSettings,
    Aggregator,
    AuthSettings,
    BudgetSettings,
    CouncilShape,
    ElectionStrategy,
    ForgeSettings,
    JiraSettings,
    ProjectRules,
    ProjectSettings,
    ProviderKind,
    ProviderSettings,
    Sandbox,
    Settings,
    WebSettings,
    WorkerSettings,
    default_config_paths,
    load_settings,
    single_underscore_aliases,
)
from sodbreak.models.project import ProjectConfig

#: The checkout this test file sits in. Three tests read a tracked file and ask git about an
#: ignore rule, so they need the real repository rather than a temporary directory.
REPO_ROOT = Path(__file__).resolve().parent.parent

#: Keys that must stay empty in the tracked configuration file. This repository is public, so
#: a value here would publish the Jira site, the work queue, or the repository coordinates.
PRIVATE_KEYS: tuple[tuple[str, str], ...] = (
    ("jira", "url"),
    ("jira", "project_key"),
    ("jira", "epic"),
    ("forge", "base_url"),
    ("forge", "org"),
    ("forge", "repo"),
    ("forge", "repo_url"),
    ("auth", "issuer"),
    ("auth", "client_id"),
)

requires_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def blank_exports() -> list[str]:
    """Read every ``SODBREAK_`` name that `.envrc.example` exports with no value.

    A commented line is not an export, so the parser skips one. That is the whole point of
    commenting a line out: direnv reads nothing, and the shipped default applies.

    :returns: The variable names, in file order.
    """
    text = (REPO_ROOT / ".envrc.example").read_text(encoding="utf-8")
    found = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("export SODBREAK_") or not stripped.endswith("="):
            continue
        found.append(stripped.removeprefix("export ").removesuffix("="))
    return found


class TestDefaults:
    """Every field carries a default, so sodbreak runs with no configuration file."""

    def test_load_settings_needs_no_file(self, no_config_file: Path) -> None:
        settings = load_settings()
        assert settings.project.id == "sodbreak"
        assert settings.project.maturity == 1
        assert settings.storage.table_name == "sodbreak"
        assert settings.logs.json_output is True

    def test_the_two_shipped_council_shapes_exist(self, no_config_file: Path) -> None:
        settings = load_settings()
        assert settings.council_shape("default").members == 5
        assert settings.council_shape("meta").aggregator is Aggregator.PRESIDENT

    def test_the_meta_council_holds_no_control_member(self, no_config_file: Path) -> None:
        """A plan is prose, so the meta council merges rather than measures a spread."""
        assert load_settings().council_shape("meta").control_member is False

    def test_a_missing_named_file_is_not_an_error(self, tmp_path: Path) -> None:
        settings = load_settings(tmp_path / "absent.toml")
        assert settings.project.id == "sodbreak"


class TestPrecedence:
    """A keyword argument beats the environment. The environment beats the file."""

    def test_the_file_supplies_values(self, config_file: Path) -> None:
        settings = load_settings(config_file)
        assert settings.project.id == "fixture"
        assert settings.project.maturity == 5
        assert settings.storage.table_name == "fixture-table"
        assert settings.logs.level == "WARNING"
        assert settings.logs.json_output is False

    def test_the_environment_beats_the_file(
        self, config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SODBREAK_PROJECT__MATURITY", "7")
        settings = load_settings(config_file)
        assert settings.project.maturity == 7
        assert settings.project.id == "fixture"

    def test_a_keyword_argument_beats_the_environment(
        self, config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SODBREAK_PROJECT__MATURITY", "7")
        settings = load_settings(config_file, project={"id": "override", "maturity": 2})
        assert settings.project.maturity == 2
        assert settings.project.id == "override"

    def test_a_nested_environment_variable_updates_one_field_only(
        self, no_config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``nested_model_default_partial_update`` keeps the other fields of the model.

        Without that setting, naming one nested field would reset every sibling field to
        the model default. The promotion rule would then quietly change.
        """
        monkeypatch.setenv("SODBREAK_PROJECT__MATURITY", "4")
        settings = load_settings()
        assert settings.project.maturity == 4
        assert settings.project.promote_quorum == 0.9
        assert settings.project.promote_cycles == 2

    def test_an_unknown_key_in_the_file_is_ignored(self, tmp_path: Path) -> None:
        """``extra="ignore"`` means a stale key does not stop a process from starting."""
        path = tmp_path / "sodbreak.toml"
        path.write_text('retired_option = true\n[project]\nid = "x"\n', encoding="utf-8")
        assert load_settings(path).project.id == "x"


class TestConfigPaths:
    """``SODBREAK_CONFIG_FILE`` gives the Helm chart one variable to point at a ConfigMap."""

    def test_the_default_list_is_the_shipped_one(self, no_config_file: Path) -> None:
        assert default_config_paths() == DEFAULT_CONFIG_PATHS

    def test_the_environment_replaces_the_list(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SODBREAK_CONFIG_FILE", "/etc/sodbreak/config.toml")
        assert default_config_paths() == (Path("/etc/sodbreak/config.toml"),)

    def test_load_settings_reads_the_named_file(
        self, config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SODBREAK_CONFIG_FILE", str(config_file))
        assert load_settings().project.id == "fixture"


class TestSecrets:
    """A configuration file belongs in git. A credential does not."""

    def test_a_toml_file_cannot_supply_a_secret(self, tmp_path: Path) -> None:
        """This is the guard that matters most in this module.

        A reviewer may miss a credential in a configuration file. The settings source
        drops it, so the file cannot deliver one even when someone commits one.
        """
        path = tmp_path / "sodbreak.toml"
        path.write_text(
            'jira_token = "not-a-real-token"\n'
            'github_token = "not-a-real-token"\n'
            '[project]\nid = "guarded"\n',
            encoding="utf-8",
        )
        settings = load_settings(path)
        assert settings.project.id == "guarded"
        assert settings.jira_token is None
        assert settings.github_token is None

    def test_every_named_secret_field_exists_on_the_model(self) -> None:
        """A renamed field would silently leave the denylist pointing at nothing."""
        assert set(Settings.model_fields) >= SECRET_FIELD_NAMES

    def test_the_environment_supplies_a_secret(
        self, no_config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SODBREAK_JIRA_TOKEN", "not-a-real-token")
        settings = load_settings()
        assert settings.jira_token is not None
        assert settings.jira_token.get_secret_value() == "not-a-real-token"

    def test_a_secret_does_not_print(
        self, no_config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SODBREAK_JIRA_TOKEN", "not-a-real-token")
        settings = load_settings()
        assert "not-a-real-token" not in repr(settings)
        assert "not-a-real-token" not in str(settings)

    def test_redacted_masks_a_set_secret_and_keeps_an_unset_one_null(
        self, no_config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An operator must be able to tell a set secret from an unset one."""
        monkeypatch.setenv("SODBREAK_JIRA_TOKEN", "not-a-real-token")
        payload = load_settings().redacted()
        assert payload["jira_token"] == "**********"
        assert payload["github_token"] is None

    def test_redacted_holds_no_secret_value_anywhere(
        self, no_config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import json

        for name in sorted(SECRET_FIELD_NAMES):
            monkeypatch.setenv(f"SODBREAK_{name.upper()}", f"not-a-real-{name}")
        rendered = json.dumps(load_settings().redacted())
        assert "not-a-real" not in rendered


class TestPrivateValues:
    """A private value is not a credential, and it still must stay out of a public repository.

    The Jira site, the project key, the JQL query, and the forge coordinates name an employer
    and a work queue. ``SECRET_FIELD_NAMES`` cannot cover them, because each one is an
    ordinary string that the application prints and renders. So the rule is a file rule
    instead. The tracked file holds an empty placeholder, and ``config/sodbreak.local.toml``
    holds the real value. git ignores that name.
    """

    def test_the_overlay_beats_the_tracked_file(self, no_config_file: Path) -> None:
        """A later path in the list wins, so the ignored file overrides the tracked one."""
        tracked = no_config_file / "config"
        tracked.mkdir()
        (tracked / "sodbreak.toml").write_text('[jira]\nurl = ""\n', encoding="utf-8")
        (tracked / "sodbreak.local.toml").write_text(
            '[jira]\nurl = "https://private.example.com"\n', encoding="utf-8"
        )
        assert load_settings().jira.url == "https://private.example.com"

    def test_a_partial_overlay_keeps_the_other_keys(self, no_config_file: Path) -> None:
        """This is the guard that matters most in this class.

        ``TomlConfigSettingsSource`` replaces a whole table across files by default. An
        overlay naming one key would then drop every sibling key back to the model default,
        and the process would run on a value no file on disk holds.
        :class:`sodbreak.config.SecretDeniedTomlSource` merges key by key instead.
        """
        tracked = no_config_file / "config"
        tracked.mkdir()
        (tracked / "sodbreak.toml").write_text(
            '[jira]\nurl = ""\nframework_type = "Task"\nlease_seconds = 1800\n',
            encoding="utf-8",
        )
        (tracked / "sodbreak.local.toml").write_text(
            '[jira]\nurl = "https://private.example.com"\n', encoding="utf-8"
        )
        settings = load_settings()
        assert settings.jira.url == "https://private.example.com"
        assert settings.jira.framework_type == "Task"
        assert settings.jira.lease_seconds == 1800

    def test_the_environment_beats_the_overlay(
        self, no_config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A deployment sets a variable and ships no file at all."""
        tracked = no_config_file / "config"
        tracked.mkdir()
        (tracked / "sodbreak.local.toml").write_text(
            '[jira]\nurl = "https://from-the-file.example.com"\n', encoding="utf-8"
        )
        monkeypatch.setenv("SODBREAK_JIRA_URL", "https://from-the-env.example.com")
        assert load_settings().jira.url == "https://from-the-env.example.com"

    def test_the_overlay_still_cannot_supply_a_secret(self, no_config_file: Path) -> None:
        """An ignored file is not a secret store. The denylist covers it too."""
        tracked = no_config_file / "config"
        tracked.mkdir()
        (tracked / "sodbreak.local.toml").write_text(
            'jira_token = "not-a-real-token"\n[jira]\nurl = "https://private.example.com"\n',
            encoding="utf-8",
        )
        settings = load_settings()
        assert settings.jira.url == "https://private.example.com"
        assert settings.jira_token is None

    def test_the_two_ignored_paths_read_last(self) -> None:
        """Order is the whole mechanism, so a reordered tuple must fail a test."""
        assert list(DEFAULT_CONFIG_PATHS) == [
            Path("config/sodbreak.toml"),
            Path("sodbreak.toml"),
            Path("config/sodbreak.local.toml"),
            Path("sodbreak.local.toml"),
        ]

    def test_the_tracked_file_holds_no_private_value(self) -> None:
        """The guard this whole class exists for. CI fails if a private value lands here."""
        payload = tomllib.loads(
            (REPO_ROOT / "config" / "sodbreak.toml").read_text(encoding="utf-8")
        )
        for table, key in PRIVATE_KEYS:
            assert payload[table][key] == "", f"{table}.{key} holds a private value"

    @requires_git
    def test_every_local_path_is_git_ignored(self) -> None:
        """The ignore file and the path list must agree.

        An ignored name the loader never reads is a silent no-op. A read name that git tracks
        commits a private value. Either mismatch defeats the mechanism.
        """
        for path in DEFAULT_CONFIG_PATHS:
            if ".local." not in path.name:
                continue
            probe = subprocess.run(
                ["git", "check-ignore", "--quiet", str(path)],
                cwd=REPO_ROOT,
                capture_output=True,
                check=False,
            )
            assert probe.returncode == 0, f"git does not ignore {path}"

    def test_the_example_file_names_every_private_key(self) -> None:
        """A person copies the example, so a missing key means a missing value."""
        payload = tomllib.loads(
            (REPO_ROOT / "config" / "sodbreak.local.toml.example").read_text(encoding="utf-8")
        )
        for table, key in PRIVATE_KEYS:
            assert key in payload[table], f"the example file omits {table}.{key}"


class TestTheExampleEnvironmentFile:
    """`.envrc.example` names every variable and holds no value.

    direnv exports a blank line as an empty string, and an empty string beats a default. So a
    name in that file is a name a person can blank out by copying the file and filling in one
    line. The file is a teaching document, and a line that breaks a default teaches wrongly.
    """

    def test_a_blank_export_changes_no_default(
        self, no_config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A blank export must resolve to the shipped default, not past it.

        ``SODBREAK_FORGE_KIND`` is why this test exists. The setting defaults to ``github``,
        and a blank export set it to an empty string instead. ``forge_for`` then raised
        ``forge.kind is ''``, which reads as a bug rather than as an unfilled line. So that
        one line is commented out, and this test fails if it comes back.

        A secret field is exempt. A blank credential there resolves to an empty secret, and
        every reader of one already names the variable that fixes it.
        """
        baseline = load_settings().redacted()
        for name in blank_exports():
            monkeypatch.setenv(name, "")
        changed = load_settings().redacted()
        for field in SECRET_FIELD_NAMES:
            baseline.pop(field, None)
            changed.pop(field, None)
        assert changed == baseline

    def test_the_file_names_at_least_one_variable(self) -> None:
        """A parser that matched nothing would make the test above pass for free."""
        assert len(blank_exports()) > 5


class TestCouncilShape:
    """The shape drives the experiment, so each rule in it gets a test."""

    def test_the_mix_cycles_to_fill_the_member_count(self) -> None:
        """A sweep varies the member count without rewriting the mix for every step."""
        shape = CouncilShape(members=7, model_mix=["a", "b", "c"])
        assert shape.roles() == ["a", "b", "c", "a", "b", "c", "a"]

    def test_the_mix_truncates_when_it_is_longer_than_the_council(self) -> None:
        shape = CouncilShape(members=2, model_mix=["a", "b", "c", "d"])
        assert shape.roles() == ["a", "b"]

    def test_a_control_member_leaves_the_discussion_one_short(self) -> None:
        assert CouncilShape(members=5, control_member=True).discussion_members() == 4

    def test_no_control_member_means_every_member_discusses(self) -> None:
        assert CouncilShape(members=5, control_member=False).discussion_members() == 5

    def test_an_empty_mix_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="at least one role"):
            CouncilShape(model_mix=[])

    def test_a_control_member_needs_a_second_member(self) -> None:
        with pytest.raises(ValidationError, match="at least 2 members"):
            CouncilShape(members=1, control_member=True)

    def test_one_member_is_allowed_without_a_control(self) -> None:
        assert CouncilShape(members=1, control_member=False).roles() != []

    @pytest.mark.parametrize("members", [0, -1])
    def test_a_council_needs_a_member(self, members: int) -> None:
        with pytest.raises(ValidationError):
            CouncilShape(members=members, control_member=False)

    def test_the_strategy_names_parse_from_strings(self) -> None:
        """The TOML file carries strings, so the enum values are part of the contract."""
        shape = CouncilShape(election="median_ballot", aggregator="president")
        assert shape.election is ElectionStrategy.MEDIAN_BALLOT
        assert shape.aggregator is Aggregator.PRESIDENT

    def test_a_shape_from_the_file_overrides_the_shipped_default(self, config_file: Path) -> None:
        shape = load_settings(config_file).council_shape("default")
        assert shape.members == 3
        assert shape.rounds == 1
        assert shape.aggregator is Aggregator.PRESIDENT
        assert shape.model_mix == ["councilor.deep"]


class TestActSettings:
    """An empty allowlist reads as allow-all in the harness, so the model rejects one."""

    def test_an_empty_allowlist_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="allow-all"):
            ActSettings(allowed_commands=[])

    def test_the_sandbox_defaults_to_a_container(self) -> None:
        assert ActSettings().sandbox is Sandbox.DOCKER

    def test_sub_agents_stay_off(self) -> None:
        """A sub agent bypasses Permissions without shared capability wiring."""
        assert ActSettings().sub_agents is False

    def test_the_chaining_operators_are_denied(self) -> None:
        """The allowlist reads one word, so "git status; curl x" passes without this."""
        denied = ActSettings().denied_operators
        assert ";" in denied
        assert "&&" in denied
        assert "|" in denied

    def test_the_substitution_and_redirection_operators_are_denied(self) -> None:
        """A substitution reaches past the allowlist, and a redirection writes anywhere."""
        denied = ActSettings().denied_operators
        assert "$(" in denied
        assert "`" in denied
        assert ">" in denied


class TestWorkerSettings:
    """The worker table bounds an unattended run, so every field needs a safe default."""

    def test_the_defaults_let_a_worker_run_untouched(self) -> None:
        worker = WorkerSettings()
        assert worker.poll_seconds == pytest.approx(30.0)
        assert worker.max_cycles == 0
        assert worker.remove_workspace is True

    def test_the_heartbeat_renews_before_the_lease_lapses(self) -> None:
        """A fraction at or below 1.0 renews within the lease period. Above it never would."""
        assert 0.0 < WorkerSettings().heartbeat_fraction <= 1.0

    @pytest.mark.parametrize("fraction", [0.0, 1.5])
    def test_a_fraction_outside_the_lease_period_is_rejected(self, fraction: float) -> None:
        with pytest.raises(ValidationError):
            WorkerSettings(heartbeat_fraction=fraction)

    def test_a_poll_of_zero_seconds_is_rejected(self) -> None:
        """A zero wait turns an empty queue into a busy loop against the Jira API."""
        with pytest.raises(ValidationError):
            WorkerSettings(poll_seconds=0.0)

    def test_a_negative_cycle_ceiling_is_rejected(self) -> None:
        with pytest.raises(ValidationError):
            WorkerSettings(max_cycles=-1)

    def test_the_file_can_bound_the_run(self, no_config_file: Path) -> None:
        """A long lived worker reads its ceiling from the file rather than from a flag."""
        settings = load_settings(None, worker={"max_cycles": 4, "remove_workspace": False})
        assert settings.worker.max_cycles == 4
        assert settings.worker.remove_workspace is False

    def test_the_default_backoff_covers_a_slow_site(self) -> None:
        """One read timeout used to end an unattended worker. Four waits buy six minutes."""
        assert WorkerSettings().jira_backoff_seconds == [30.0, 30.0, 90.0, 200.0]

    def test_the_backoff_schedule_rises(self) -> None:
        """A flat schedule would hammer a site that is already struggling to answer."""
        schedule = WorkerSettings().jira_backoff_seconds
        assert schedule[-1] > schedule[0]

    def test_an_empty_backoff_is_allowed(self) -> None:
        """The list is also the off switch, and off is what the loop did before it existed."""
        assert WorkerSettings(jira_backoff_seconds=[]).jira_backoff_seconds == []

    def test_a_negative_wait_is_rejected(self) -> None:
        """asyncio.sleep takes one and returns at once, which is a tight retry loop."""
        with pytest.raises(ValidationError):
            WorkerSettings(jira_backoff_seconds=[30.0, -1.0])

    def test_the_file_can_set_the_backoff(self, no_config_file: Path) -> None:
        settings = load_settings(None, worker={"jira_backoff_seconds": [5.0, 10.0]})
        assert settings.worker.jira_backoff_seconds == [5.0, 10.0]


class TestTheSummarySettings:
    """The weekly comment is the one feature that reads a display zone.

    Every stored time in the project is UTC and stays UTC. A day heading is a reading aid
    though, so it reads one setting. A typo in that setting has to fail at startup, because
    the alternative is a cycle that runs for an hour and then cannot file its own work.
    """

    def test_the_comment_goes_out_by_default(self) -> None:
        """A person who files a ticket wants an answer on the ticket."""
        assert JiraSettings().comment_summary is True

    def test_the_default_zone_is_the_one_constant(self) -> None:
        assert JiraSettings().summary_timezone == DEFAULT_TIMEZONE

    @pytest.mark.parametrize("zone", ["UTC", "Europe/Berlin", "Asia/Kolkata"])
    def test_any_iana_name_is_accepted(self, zone: str) -> None:
        assert JiraSettings(summary_timezone=zone).summary_timezone == zone

    def test_an_unknown_zone_names_itself(self) -> None:
        """A validation error that hides the bad value costs a person a grep."""
        with pytest.raises(ValidationError, match="Mars/Olympus"):
            JiraSettings(summary_timezone="Mars/Olympus")

    def test_an_unknown_zone_stops_the_whole_load(self) -> None:
        """The field sits under [jira], so a bad value has to fail ``Settings()`` as well."""
        with pytest.raises(ValidationError, match="Mars/Olympus"):
            Settings(jira={"summary_timezone": "Mars/Olympus"})  # type: ignore[arg-type]

    def test_the_paragraph_has_a_cheap_default(self) -> None:
        budget = BudgetSettings()
        assert budget.summary_run_usd == pytest.approx(0.25)
        assert budget.summary_request_limit == 4

    def test_zero_dollars_is_accepted(self) -> None:
        """Zero is the documented off switch, so validation must not reject it."""
        assert BudgetSettings(summary_run_usd=0.0).summary_run_usd == pytest.approx(0.0)

    def test_a_negative_price_is_rejected(self) -> None:
        with pytest.raises(ValidationError):
            BudgetSettings(summary_run_usd=-1.0)

    def test_a_request_ceiling_of_zero_is_rejected(self) -> None:
        """No request means no paragraph, and ``summary_run_usd`` is the off switch."""
        with pytest.raises(ValidationError):
            BudgetSettings(summary_request_limit=0)

    def test_the_file_can_change_the_zone(self, no_config_file: Path) -> None:
        settings = load_settings(None, jira={"summary_timezone": "UTC"})
        assert settings.jira.summary_timezone == "UTC"


class TestTheEpicQueue:
    """The epic is the whole gate on what the agent touches, so it fails loudly.

    ``JiraSettings`` inherits ``extra="ignore"``, so a wrong key drops in silence by
    default. Two kinds of wrong key matter here. A removed ``jql`` would switch the queue
    from the one a person wrote to the epic with no word, and a free text epic would return
    an empty queue that reads like a quiet board.
    """

    def test_no_epic_is_the_default(self) -> None:
        """A fresh checkout reaches no board at all."""
        assert JiraSettings().epic == ""

    @pytest.mark.parametrize("epic", ["ABC-12", "SOD-1", "A1-9", "LONG_KEY-4821"])
    def test_an_issue_key_is_accepted(self, epic: str) -> None:
        assert JiraSettings(epic=epic).epic == epic

    @pytest.mark.parametrize(
        "epic",
        ["Agent Work", "abc-12", "ABC", "ABC-", "-12", "ABC-12 ", "2ABC-1"],
    )
    def test_anything_else_is_refused(self, epic: str) -> None:
        """A person reaches for the epic name here, and that would load fine and match nothing."""
        with pytest.raises(ValidationError, match="is not a Jira issue key"):
            JiraSettings(epic=epic)

    def test_the_refusal_names_the_value(self) -> None:
        with pytest.raises(ValidationError, match="Agent Work"):
            JiraSettings(epic="Agent Work")

    def test_the_epic_must_belong_to_the_project(self) -> None:
        """A mismatched pair is a copy error that returns an empty queue with no reason."""
        with pytest.raises(ValidationError, match="OTHER"):
            JiraSettings(project_key="SOD", epic="OTHER-3")

    def test_the_matching_pair_passes(self) -> None:
        assert JiraSettings(project_key="SOD", epic="SOD-1").epic == "SOD-1"

    def test_an_epic_with_no_project_key_passes(self) -> None:
        """Only one of the two is needed to compose the query, so neither one requires the other."""
        assert JiraSettings(epic="SOD-1").epic == "SOD-1"

    def test_the_removed_query_key_is_refused_by_name(self) -> None:
        """``extra="ignore"`` would otherwise drop a stale local ``jql`` in silence."""
        with pytest.raises(ValidationError, match=r"jira\.jql is gone"):
            JiraSettings(jql="project = SOD")  # type: ignore[call-arg]

    def test_the_refusal_names_the_replacement(self) -> None:
        with pytest.raises(ValidationError, match=r"jira\.epic"):
            JiraSettings(jql="project = SOD")  # type: ignore[call-arg]

    def test_the_refusal_names_the_escape_hatch(self) -> None:
        """A board that spells the epic link another way still needs a hand written query."""
        with pytest.raises(ValidationError, match="--jql"):
            JiraSettings(jql="project = SOD")  # type: ignore[call-arg]

    def test_the_removed_key_stops_the_whole_load(self) -> None:
        with pytest.raises(ValidationError, match=r"jira\.jql is gone"):
            Settings(jira={"jql": "project = SOD"})  # type: ignore[arg-type]

    def test_a_file_holding_the_removed_key_stops_the_load(self, no_config_file: Path) -> None:
        """This is the case the validator exists for. A stale local file must not run."""
        tracked = no_config_file / "config"
        tracked.mkdir()
        (tracked / "sodbreak.local.toml").write_text(
            '[jira]\njql = "project = STALE"\n', encoding="utf-8"
        )
        with pytest.raises(ValidationError, match=r"jira\.jql is gone"):
            load_settings()


class TestTheFrameworkIssueSettings:
    """The framework files its own issues, and three settings bound that."""

    def test_auto_filing_is_off(self) -> None:
        """Filing an issue writes to a real board, so a person asks for it."""
        assert JiraSettings().auto_file_framework is False

    def test_no_issue_type_is_the_default(self) -> None:
        """An issue of the wrong type is worse than no issue, because the board rejects it."""
        assert JiraSettings().framework_type == ""

    def test_the_cap_is_three(self) -> None:
        assert JiraSettings().max_framework_issues == 3

    def test_a_cap_of_zero_is_refused(self) -> None:
        """``auto_file_framework`` is the off switch, so a zero cap would be a second one."""
        with pytest.raises(ValidationError):
            JiraSettings(max_framework_issues=0)

    def test_the_refile_window_is_about_six_months(self) -> None:
        assert JiraSettings().refile_after_days == 180

    def test_a_window_of_zero_is_accepted(self) -> None:
        """Zero is the documented off switch, so validation must not reject it."""
        assert JiraSettings(refile_after_days=0).refile_after_days == 0

    def test_a_negative_window_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            JiraSettings(refile_after_days=-1)


class TestForgeSettings:
    """The forge table decides where a branch goes and how a reviewer first sees it."""

    def test_a_pull_request_opens_ready_for_review(self) -> None:
        """A draft hides the work from a reviewer, so the loop opens a plain one."""
        assert ForgeSettings().draft_pull_requests is False

    def test_the_file_can_ask_for_drafts(self, no_config_file: Path) -> None:
        """A noisy loop may want every pull request held back until a person looks."""
        settings = load_settings(None, forge={"draft_pull_requests": True})
        assert settings.forge.draft_pull_requests is True

    def test_the_branch_prefix_and_the_default_branch_differ(self) -> None:
        """The workspace manager refuses a branch that misses the prefix."""
        forge = ForgeSettings()
        assert forge.branch_prefix == "sodbreak/"
        assert not forge.default_branch.startswith(forge.branch_prefix)

    def test_the_committer_address_bounces(self) -> None:
        """The .invalid suffix is reserved, so no real mailbox receives a commit notice."""
        assert ForgeSettings().committer_email.endswith(".invalid")


class TestProviderSettings:
    """The ``[providers]`` table is how a deployment reaches a backend the code never saw.

    :mod:`tests.test_llm_providers` covers the merge onto the shipped registry. These tests
    cover the model itself, and one of them is the reason the model holds a variable name
    rather than a credential.
    """

    def test_an_entry_adjusts_a_shipped_backend_by_default(self) -> None:
        """The common case names no kind. It points one shipped backend somewhere else."""
        entry = ProviderSettings(base_url="http://box.local:11434/v1")
        assert entry.kind is ProviderKind.BUILT_IN

    def test_a_custom_entry_needs_an_endpoint(self) -> None:
        """An absent endpoint would reach the OpenAI API, which is the litellm misroute."""
        with pytest.raises(ValidationError, match="needs base_url"):
            ProviderSettings(kind=ProviderKind.OPENAI_COMPATIBLE, model="vllm:m")

    def test_a_custom_entry_needs_a_model(self) -> None:
        """No default exists for it, and `sodbreak llm list` prints it."""
        with pytest.raises(ValidationError, match="needs model"):
            ProviderSettings(kind=ProviderKind.OPENAI_COMPATIBLE, base_url="http://x/v1")

    def test_a_complete_custom_entry_validates(self) -> None:
        entry = ProviderSettings(
            kind="openai-compatible",
            base_url="http://vllm.internal:8000/v1",
            model="vllm:qwen3-coder-30b",
        )
        assert entry.api_key_var == ""

    def test_the_file_supplies_a_provider(self, tmp_path: Path) -> None:
        """A whole entry has to arrive from TOML, because that is the documented path."""
        path = tmp_path / "sodbreak.toml"
        path.write_text(
            '[providers.vllm]\nkind = "openai-compatible"\n'
            'base_url = "http://vllm.internal:8000/v1"\nmodel = "vllm:qwen3-coder-30b"\n',
            encoding="utf-8",
        )
        settings = load_settings(path)
        assert settings.providers["vllm"].base_url == "http://vllm.internal:8000/v1"

    def test_the_table_holds_no_credential_field(self) -> None:
        """This is the point of :attr:`ProviderSettings.api_key_var`, so a test pins it.

        ``SecretDeniedTomlSource`` drops the five names in ``SECRET_FIELD_NAMES``, and those
        are fields on ``Settings`` itself. A nested table is out of its reach. So a key field
        here would let a committed file carry a credential, which is the one failure this
        project refuses outright.
        """
        assert "api_key" not in ProviderSettings.model_fields
        assert "api_key_var" in ProviderSettings.model_fields

    def test_a_key_written_into_the_table_is_dropped(self, tmp_path: Path) -> None:
        """``extra`` is not set on the model, so pydantic ignores an unknown nested key.

        A person who writes ``api_key`` reaches nothing. That is the safe direction. The
        test records which way it fails, because the other way would commit a credential.
        """
        path = tmp_path / "sodbreak.toml"
        path.write_text(
            '[providers.vllm]\nkind = "openai-compatible"\nbase_url = "http://x/v1"\n'
            'model = "vllm:m"\napi_key = "not-a-real-value"\n',
            encoding="utf-8",
        )
        entry = load_settings(path).providers["vllm"]
        assert "not-a-real-value" not in entry.model_dump_json()

    def test_a_nested_variable_needs_the_double_underscore(
        self, monkeypatch: pytest.MonkeyPatch, no_config_file: Path
    ) -> None:
        """``providers`` is keyed by a name an operator chose, exactly like ``council``.

        No field tree can enumerate a data key, so the single underscore resolver cannot
        reach this table. ``docs/configuration.md`` states that, and this test holds it true.
        """
        monkeypatch.setenv("SODBREAK_PROVIDERS__VLLM__KIND", "openai-compatible")
        monkeypatch.setenv("SODBREAK_PROVIDERS__VLLM__BASE_URL", "http://vllm:8000/v1")
        monkeypatch.setenv("SODBREAK_PROVIDERS__VLLM__MODEL", "vllm:m")
        settings = load_settings()
        assert settings.providers["vllm"].base_url == "http://vllm:8000/v1"
        assert not [name for name in single_underscore_aliases(Settings) if "PROVIDERS" in name]


class TestLookups:
    """A lookup failure must name what does exist, so the message is part of the contract."""

    def test_an_unknown_shape_names_the_known_ones(self, no_config_file: Path) -> None:
        settings = load_settings()
        with pytest.raises(KeyError, match="default, meta"):
            settings.council_shape("committee")

    def test_a_role_resolves_to_a_model_string(self, no_config_file: Path) -> None:
        assert load_settings().model_for_role("councilor.deep").startswith("fireworks:")

    def test_an_unknown_role_names_the_known_ones(self, no_config_file: Path) -> None:
        settings = load_settings()
        with pytest.raises(KeyError, match=r"councilor\.fast"):
            settings.model_for_role("councilor.imaginary")

    def test_the_file_can_replace_the_model_table(self, config_file: Path) -> None:
        assert load_settings(config_file).model_for_role("councilor.deep") == "test"

    def test_every_shipped_mix_role_resolves(self, no_config_file: Path) -> None:
        """A mix naming a role with no model would fail deep inside a council run."""
        settings = load_settings()
        for name in settings.council:
            for role in settings.council_shape(name).roles():
                assert settings.model_for_role(role)


class TestTheAliasMap:
    """The map decides which names the environment source accepts, so it gets read directly."""

    def test_it_resolves_a_plain_nested_field(self) -> None:
        """This is the case that started the change. The double underscore gets mistyped."""
        assert single_underscore_aliases(Settings)["SODBREAK_JIRA_URL"] == "SODBREAK_JIRA__URL"

    @pytest.mark.parametrize(
        ("flat", "canonical"),
        [
            ("SODBREAK_FORGE_BASE_URL", "SODBREAK_FORGE__BASE_URL"),
            ("SODBREAK_FORGE_MIRROR_ROOT", "SODBREAK_FORGE__MIRROR_ROOT"),
            ("SODBREAK_FORGE_WORKTREE_ROOT", "SODBREAK_FORGE__WORKTREE_ROOT"),
            ("SODBREAK_FORGE_REPO_URL", "SODBREAK_FORGE__REPO_URL"),
            ("SODBREAK_JIRA_PROJECT_KEY", "SODBREAK_JIRA__PROJECT_KEY"),
            ("SODBREAK_LOGS_JSON_OUTPUT", "SODBREAK_LOGS__JSON_OUTPUT"),
            ("SODBREAK_ACT_ALLOWED_COMMANDS", "SODBREAK_ACT__ALLOWED_COMMANDS"),
            ("SODBREAK_PROJECT_PROMOTE_BLOCKING_FAIL", "SODBREAK_PROJECT__PROMOTE_BLOCKING_FAIL"),
        ],
    )
    def test_a_field_name_holding_an_underscore_resolves(self, flat: str, canonical: str) -> None:
        """This is the risk the whole design turns on.

        A resolver that split a variable name on every underscore would read
        ``SODBREAK_FORGE_BASE_URL`` as ``forge.base.url`` and find nothing. So the map is
        built from the real field tree, and each case here holds a field name that carries
        an underscore of its own.
        """
        assert single_underscore_aliases(Settings)[flat] == canonical

    @pytest.mark.parametrize("name", sorted(SECRET_FIELD_NAMES))
    def test_no_secret_name_becomes_an_alias(self, name: str) -> None:
        """``SODBREAK_JIRA_USER`` and ``SODBREAK_WEB_SECRET_KEY`` look nested and are not.

        Each one is a field on :class:`Settings` itself, so its single underscore is part
        of the name. An alias claiming either would move a credential to the wrong field.
        """
        assert f"SODBREAK_{name.upper()}" not in single_underscore_aliases(Settings)

    def test_a_field_on_settings_itself_wins(self) -> None:
        """The guard must hold for a collision that does not exist yet.

        No submodel currently carries a field that would collide with a flat secret. A
        later ``WebSettings.secret_key`` would, so this builds that class and checks the
        rule rather than waiting for the bug.
        """

        class Colliding(BaseSettings):
            """A settings class whose submodel field collides with a root field."""

            model_config = SettingsConfigDict(env_prefix="X_", env_nested_delimiter="__")

            web: WebSettings = Field(default_factory=WebSettings)
            web_host: str = ""

        assert "X_WEB_HOST" not in single_underscore_aliases(Colliding)
        assert single_underscore_aliases(Colliding)["X_WEB_PORT"] == "X_WEB__PORT"

    def test_an_ambiguous_name_gets_no_alias(self) -> None:
        """Two paths claiming one name must not resolve to a guess.

        ``a.b_c`` and ``a_b.c`` both flatten to ``X_A_B_C``. The map drops it, and the
        double underscore form still reaches both.
        """

        class Inner(BaseModel):
            """Holds the colliding leaf names."""

            b_c: str = ""
            c: str = ""

        class Ambiguous(BaseSettings):
            """Two submodels whose leaf paths flatten to one name."""

            model_config = SettingsConfigDict(env_prefix="X_", env_nested_delimiter="__")

            a: Inner = Field(default_factory=Inner)
            a_b: Inner = Field(default_factory=Inner)

        assert "X_A_B_C" not in single_underscore_aliases(Ambiguous)

    def test_the_council_dict_gets_no_alias(self) -> None:
        """``council`` is keyed by a council name, so no field tree can predict the key."""
        aliases = single_underscore_aliases(Settings)
        assert not [name for name in aliases if name.startswith("SODBREAK_COUNCIL")]


class TestSingleUnderscoreEnvironment:
    """Read the resolved settings, because the alias map alone proves only half of it."""

    def test_one_underscore_sets_a_nested_field(
        self, no_config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SODBREAK_JIRA_URL", "https://you.atlassian.net")
        assert load_settings().jira.url == "https://you.atlassian.net"

    def test_two_underscores_still_work(
        self, no_config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Every compose file, document, and test in this repository uses the double form."""
        monkeypatch.setenv("SODBREAK_JIRA__URL", "https://you.atlassian.net")
        assert load_settings().jira.url == "https://you.atlassian.net"

    def test_two_underscores_win_over_one(
        self, no_config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The canonical name wins, so adding this feature changed no existing meaning."""
        monkeypatch.setenv("SODBREAK_JIRA_URL", "https://one.atlassian.net")
        monkeypatch.setenv("SODBREAK_JIRA__URL", "https://two.atlassian.net")
        assert load_settings().jira.url == "https://two.atlassian.net"

    def test_a_lower_case_name_resolves(
        self, no_config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``case_sensitive`` is false, so the lookup folds case like every other field."""
        monkeypatch.setenv("sodbreak_jira_url", "https://you.atlassian.net")
        assert load_settings().jira.url == "https://you.atlassian.net"

    def test_a_list_field_still_decodes_json(
        self, no_config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The source rewrites the name and never the value.

        So pydantic-settings keeps doing the complex decoding. A source that returned the
        raw string instead would fail validation on every list and dict field.
        """
        monkeypatch.setenv("SODBREAK_ACT_ALLOWED_COMMANDS", '["git", "make"]')
        assert load_settings().act.allowed_commands == ["git", "make"]

    def test_an_enum_field_resolves(
        self, no_config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SODBREAK_ACT_SANDBOX", "kubernetes")
        assert load_settings().act.sandbox is Sandbox.KUBERNETES

    def test_a_path_field_resolves(
        self, no_config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``mirror_root`` carries an underscore and a Path, so it tests both halves."""
        monkeypatch.setenv("SODBREAK_FORGE_MIRROR_ROOT", "/tmp/mirrors")
        assert load_settings().forge.mirror_root == Path("/tmp/mirrors")

    def test_the_flat_secret_beside_it_still_resolves(
        self, no_config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """This pair is the whole reason the double underscore was confusing.

        ``SODBREAK_JIRA_USER`` is a field on :class:`Settings`. ``SODBREAK_JIRA_URL`` now
        reaches ``jira.url``. Both must land where they belong from one environment.
        """
        monkeypatch.setenv("SODBREAK_JIRA_URL", "https://you.atlassian.net")
        monkeypatch.setenv("SODBREAK_JIRA_USER", "you@example.com")
        settings = load_settings()
        assert settings.jira.url == "https://you.atlassian.net"
        assert settings.jira_user is not None
        assert settings.jira_user.get_secret_value() == "you@example.com"

    def test_the_web_secret_key_still_resolves(
        self, no_config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The second lookalike pair. ``web.host`` and ``web_secret_key`` sit side by side."""
        monkeypatch.setenv("SODBREAK_WEB_HOST", "0.0.0.0")
        monkeypatch.setenv("SODBREAK_WEB_SECRET_KEY", "not-a-real-value")
        settings = load_settings()
        assert settings.web.host == "0.0.0.0"
        assert settings.web_secret_key is not None
        assert settings.web_secret_key.get_secret_value() == "not-a-real-value"

    def test_the_council_dict_still_needs_two(
        self, no_config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A dict key sits in the middle of the path, so the double form stays required."""
        monkeypatch.setenv("SODBREAK_COUNCIL__DEFAULT__MEMBERS", "7")
        assert load_settings().council_shape().members == 7

    def test_a_keyword_argument_still_wins(
        self, no_config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Replacing the environment source must not disturb the precedence order."""
        monkeypatch.setenv("SODBREAK_JIRA_URL", "https://env.atlassian.net")
        settings = Settings(jira={"url": "https://init.atlassian.net"})
        assert settings.jira.url == "https://init.atlassian.net"

    def test_the_environment_still_beats_the_file(
        self, config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The other half of the precedence check, through the new name."""
        monkeypatch.setenv("SODBREAK_PROJECT_MATURITY", "7")
        assert load_settings(config_file).project.maturity == 7


class TestAuthSettings:
    """The login table. An issuer is HTTPS or nothing, and the dev user never meets one."""

    def test_login_is_off_by_default(self, no_config_file: Path) -> None:
        auth = load_settings().auth
        assert auth.issuer == ""
        assert not auth.enabled
        assert auth.dev_user == ""
        assert auth.admins == []
        assert auth.session_hours == 12

    def test_an_issuer_and_a_client_id_turn_login_on(self) -> None:
        auth = AuthSettings(issuer="https://login.example.com/", client_id="sodbreak")
        assert auth.enabled
        assert auth.issuer == "https://login.example.com"

    def test_an_issuer_alone_is_not_enough(self) -> None:
        assert not AuthSettings(issuer="https://login.example.com").enabled

    def test_a_plain_http_issuer_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="https"):
            AuthSettings(issuer="http://login.example.com")

    def test_the_dev_user_refuses_to_meet_an_issuer(self) -> None:
        """The dev user is a door with no key, so it stays out of any real deployment."""
        with pytest.raises(ValidationError, match="cannot both be set"):
            AuthSettings(issuer="https://login.example.com", dev_user="dev@example.invalid")

    def test_the_dev_user_is_normalized(self) -> None:
        assert AuthSettings(dev_user=" Dev@Example.invalid ").dev_user == "dev@example.invalid"

    def test_a_dev_user_that_is_not_an_id_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="user id"):
            AuthSettings(dev_user="developer")

    def test_the_admins_are_normalized_and_unique(self) -> None:
        auth = AuthSettings(admins=["You@Example.com", "you@example.com", "a@b.co"])
        assert auth.admins == ["a@b.co", "you@example.com"]

    def test_an_external_issuer_needs_the_double_underscore(
        self, monkeypatch: pytest.MonkeyPatch, no_config_file: Path
    ) -> None:
        """``issuers`` is keyed by a name the operator chose, exactly like ``providers``."""
        prefix = "SODBREAK_AUTH__ISSUERS__GITHUB__"
        monkeypatch.setenv(f"{prefix}ISSUER", "https://token.actions.githubusercontent.com")
        monkeypatch.setenv(f"{prefix}AUDIENCE", "sodbreak")
        monkeypatch.setenv(f"{prefix}USER_ID", "svc:github-ci")
        settings = load_settings()
        assert settings.auth.issuers["github"].audience == "sodbreak"
        assert settings.auth.issuers["github"].user_id == "svc:github-ci"

    def test_the_file_supplies_an_external_issuer(self, tmp_path: Path) -> None:
        path = tmp_path / "sodbreak.toml"
        path.write_text(
            "[auth.issuers.github]\n"
            'issuer = "https://token.actions.githubusercontent.com"\n'
            'audience = "sodbreak"\n'
            'required_claims = { repository = "acme/widgets" }\n'
            'user_id = "svc:github-ci"\n',
            encoding="utf-8",
        )
        entry = load_settings(path).auth.issuers["github"]
        assert entry.required_claims == {"repository": "acme/widgets"}

    def test_the_single_underscore_reaches_the_plain_fields(
        self, monkeypatch: pytest.MonkeyPatch, no_config_file: Path
    ) -> None:
        monkeypatch.setenv("SODBREAK_AUTH_ISSUER", "https://login.example.com")
        monkeypatch.setenv("SODBREAK_AUTH_CLIENT_ID", "sodbreak")
        monkeypatch.setenv("SODBREAK_AUTH_ADMINS", '["you@example.com"]')
        auth = load_settings().auth
        assert auth.issuer == "https://login.example.com"
        assert auth.client_id == "sodbreak"
        assert auth.admins == ["you@example.com"]

    def test_the_three_new_secrets_read_from_the_environment_alone(
        self, no_config_file: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        for name in ("OIDC_CLIENT_SECRET", "API_TOKEN_KEY", "SECRETS_KEY"):
            monkeypatch.setenv(f"SODBREAK_{name}", f"not-a-real-{name.lower()}")
        settings = load_settings()
        assert settings.oidc_client_secret is not None
        assert settings.api_token_key is not None
        assert settings.secrets_key is not None
        path = tmp_path / "sodbreak.toml"
        path.write_text('secrets_key = "not-a-real-key"\n', encoding="utf-8")
        for name in ("OIDC_CLIENT_SECRET", "API_TOKEN_KEY", "SECRETS_KEY"):
            monkeypatch.delenv(f"SODBREAK_{name}")
        assert load_settings(path).secrets_key is None

    def test_the_token_key_falls_back_to_the_web_key(self) -> None:
        assert Settings().token_signing_key() is None
        assert Settings(web_secret_key="web").token_signing_key() == "web"
        assert Settings(web_secret_key="web", api_token_key="api").token_signing_key() == "api"
        assert Settings(web_secret_key="", api_token_key="").token_signing_key() is None


class TestProjectRules:
    """The TOML project table is the rules plus an id, and a record holds the rules alone."""

    def test_the_settings_table_extends_the_rules(self) -> None:
        assert issubclass(ProjectSettings, ProjectRules)
        assert set(ProjectSettings.model_fields) == set(ProjectRules.model_fields) | {"id"}

    def test_the_rules_carry_the_same_defaults(self) -> None:
        rules = ProjectRules()
        settings = ProjectSettings()
        assert rules.model_dump() == settings.model_dump(exclude={"id"})


class TestForProject:
    """A project record becomes the settings object every other layer already takes."""

    def base(self, **overrides: object) -> Settings:
        values: dict[str, object] = {
            "project": {"id": "global", "maturity": 1},
            "jira": {"url": "https://g.atlassian.net", "project_key": "G", "epic": "G-1"},
            "forge": {"org": "global-org", "repo": "global-repo"},
            "models": {"actor": "global-actor", "evidence": "global-evidence"},
            "budget": {"max_cycle_usd": 25.0, "max_act_runs": 3},
            "storage": {"backend": "memory"},
            "jira_token": "not-a-real-global-jira-token",
            "github_token": "not-a-real-global-github-token",
        }
        values.update(overrides)
        return Settings(**values)

    def config(self, **overrides: object) -> ProjectConfig:
        values: dict[str, object] = {
            "id": "alpha",
            "jira": {"url": "https://a.atlassian.net", "project_key": "A", "epic": "A-7"},
            "forge": {"org": "alpha-org", "repo": "alpha-repo", "kind": "bitbucket"},
            "rules": {"maturity": 4, "pass_level": 3},
        }
        values.update(overrides)
        return ProjectConfig(**values)

    def test_the_three_project_tables_come_from_the_record(self, no_config_file: Path) -> None:
        resolved = self.base().for_project(self.config())
        assert resolved.project.id == "alpha"
        assert resolved.project.maturity == 4
        assert resolved.project.pass_level == 3
        assert resolved.jira.url == "https://a.atlassian.net"
        assert resolved.jira.epic == "A-7"
        assert resolved.forge.kind == "bitbucket"
        assert resolved.forge.repo == "alpha-repo"

    def test_a_deploy_key_and_its_hosts_reach_the_settings(self, no_config_file: Path) -> None:
        """The two forge secrets travel like the tokens, so git can read them off settings."""
        resolved = self.base().for_project(
            self.config(),
            {"FORGE_DEPLOY_KEY": "not-a-real-key", "FORGE_KNOWN_HOSTS": "host ssh-ed25519 AAAA"},
        )
        assert resolved.forge_deploy_key is not None
        assert resolved.forge_deploy_key.get_secret_value() == "not-a-real-key"
        assert resolved.forge_known_hosts is not None
        assert resolved.forge_known_hosts.get_secret_value() == "host ssh-ed25519 AAAA"
        assert self.base().for_project(self.config()).forge_deploy_key is None

    def test_the_process_wide_tables_stay(self, no_config_file: Path) -> None:
        resolved = self.base().for_project(self.config())
        assert resolved.storage.backend == "memory"
        assert resolved.models["evidence"] == "global-evidence"
        assert resolved.budget.max_act_runs == 3

    def test_the_overlays_lay_over_the_global_tables_key_by_key(self, no_config_file: Path) -> None:
        config = self.config(models={"actor": "alpha-actor"}, budget={"max_cycle_usd": 2.0})
        resolved = self.base().for_project(config)
        assert resolved.models["actor"] == "alpha-actor"
        assert resolved.models["evidence"] == "global-evidence"
        assert resolved.budget.max_cycle_usd == pytest.approx(2.0)
        assert resolved.budget.max_act_runs == 3

    def test_a_project_secret_replaces_one_credential_and_leaves_the_rest(
        self, no_config_file: Path
    ) -> None:
        resolved = self.base().for_project(
            self.config(), {"JIRA_TOKEN": "not-a-real-alpha-jira-token"}
        )
        assert resolved.jira_token is not None
        assert resolved.jira_token.get_secret_value() == "not-a-real-alpha-jira-token"
        assert resolved.github_token is not None
        assert resolved.github_token.get_secret_value() == "not-a-real-global-github-token"

    def test_an_empty_project_secret_changes_nothing(self, no_config_file: Path) -> None:
        resolved = self.base().for_project(self.config(), {"JIRA_TOKEN": ""})
        assert resolved.jira_token is not None
        assert resolved.jira_token.get_secret_value() == "not-a-real-global-jira-token"

    def test_a_secret_under_another_name_reaches_no_field(self, no_config_file: Path) -> None:
        resolved = self.base().for_project(self.config(), {"VLLM_API_KEY": "not-a-real-key"})
        assert "not-a-real-key" not in resolved.model_dump_json()

    def test_every_mapped_secret_names_a_real_field(self) -> None:
        assert set(PROJECT_SECRET_FIELDS.values()) <= SECRET_FIELD_NAMES

    def test_the_process_keeps_its_own_mirror_and_worktree_roots(
        self, no_config_file: Path
    ) -> None:
        """A record seeded on a laptop carries that laptop's paths, and a Job must not."""
        config = self.config(
            forge={
                "org": "alpha-org",
                "repo": "alpha-repo",
                "kind": "bitbucket",
                "mirror_root": "/Users/somebody/src/sodbreak/var/mirrors",
                "worktree_root": "/Users/somebody/src/sodbreak/var/worktrees",
            }
        )
        resolved = self.base().for_project(config)
        assert resolved.forge.kind == "bitbucket"
        assert str(resolved.forge.mirror_root) == "var/mirrors"
        assert str(resolved.forge.worktree_root) == "var/worktrees"
        assert set(PROCESS_FORGE_FIELDS) <= set(ForgeSettings.model_fields)

    def test_the_original_settings_do_not_change(self, no_config_file: Path) -> None:
        base = self.base()
        base.for_project(self.config())
        assert base.project.id == "global"
        assert base.jira.epic == "G-1"

    def test_the_result_is_a_settings_object_with_the_same_helpers(
        self, no_config_file: Path
    ) -> None:
        resolved = self.base().for_project(self.config(models={"actor": "alpha"}))
        assert resolved.model_for_role("actor") == "alpha"
        assert resolved.council_shape("default").members == 5


class TestTheCatalogRefresh:
    """One worker serves every project, and it learns about a new one on a schedule."""

    def test_the_default_waits_ten_polls(self) -> None:
        assert WorkerSettings().catalog_refresh_polls == 10

    def test_every_poll_is_the_floor(self) -> None:
        assert WorkerSettings(catalog_refresh_polls=1).catalog_refresh_polls == 1
        with pytest.raises(ValidationError):
            WorkerSettings(catalog_refresh_polls=0)

    def test_the_file_can_set_it(self, no_config_file: Path) -> None:
        settings = load_settings(None, worker={"catalog_refresh_polls": 3})
        assert settings.worker.catalog_refresh_polls == 3


class TestTheSandboxSecrets:
    """The secrets an owner marked for the sandbox travel on the settings, and only that way."""

    def test_no_file_and_no_variable_can_set_them(self) -> None:
        """A private attribute has no source, so a committed file cannot carry one."""
        assert "sandbox_env" not in Settings.model_fields
        assert "_sandbox_env" not in Settings.model_fields

    def test_with_sandbox_leaves_the_original_alone(self) -> None:
        base = Settings()
        widened = base.with_sandbox({"OPENAI_API_KEY": "not-a-real-key-1"})
        assert base.sandbox_values() == {}
        assert widened.sandbox_values() == {"OPENAI_API_KEY": "not-a-real-key-1"}

    def test_a_copy_keeps_the_values(self) -> None:
        widened = Settings().with_sandbox({"OPENAI_API_KEY": "not-a-real-key-1"})
        assert widened.model_copy().sandbox_values() == widened.sandbox_values()

    def test_for_project_fills_them_from_the_sandbox_mapping(self) -> None:
        from sodbreak.models.project import ProjectConfig

        base = Settings()
        resolved = base.for_project(
            ProjectConfig(id="beta"),
            {"JIRA_TOKEN": "not-a-real-jira-token", "OPENAI_API_KEY": "not-a-real-key-1"},
            sandbox={"OPENAI_API_KEY": "not-a-real-key-1"},
        )
        assert resolved.sandbox_values() == {"OPENAI_API_KEY": "not-a-real-key-1"}
        assert resolved.jira_token is not None
        assert resolved.jira_token.get_secret_value() == "not-a-real-jira-token"
        assert base.sandbox_values() == {}

    def test_an_empty_value_is_dropped(self) -> None:
        from sodbreak.models.project import ProjectConfig

        resolved = Settings().for_project(ProjectConfig(id="beta"), sandbox={"EMPTY": ""})
        assert resolved.sandbox_values() == {}

    def test_the_values_never_print(self) -> None:
        from sodbreak.models.project import ProjectConfig

        resolved = Settings().for_project(
            ProjectConfig(id="beta"), sandbox={"OPENAI_API_KEY": "not-a-real-key-1"}
        )
        assert "not-a-real-key-1" not in repr(resolved)
        assert "not-a-real-key-1" not in resolved.model_dump_json()


class TestTheBedrockOptIn:
    def test_the_default_is_off(self) -> None:
        assert ProviderSettings().credentials == ""

    def test_chain_is_the_one_word(self) -> None:
        assert ProviderSettings(credentials="chain").credentials == "chain"

    def test_any_other_word_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="takes chain or nothing"):
            ProviderSettings(credentials="profile")

    def test_the_file_can_set_it(self, no_config_file: Path) -> None:
        settings = load_settings(None, providers={"bedrock": {"credentials": "chain"}})
        assert settings.providers["bedrock"].credentials == "chain"


class TestTheRebaseBudget:
    def test_the_defaults_allow_a_bounded_round(self) -> None:
        budget = BudgetSettings()
        assert budget.rebase_run_usd == 2.0
        assert budget.rebase_request_limit > 0
        assert budget.rebase_tool_calls_limit > 0

    def test_zero_is_the_off_switch_and_a_negative_is_refused(self) -> None:
        assert BudgetSettings(rebase_run_usd=0.0).rebase_run_usd == 0.0
        with pytest.raises(ValidationError):
            BudgetSettings(rebase_run_usd=-1.0)

    def test_a_project_can_overlay_it(self) -> None:
        from sodbreak.models.project import ProjectConfig

        config = ProjectConfig(id="beta", budget={"rebase_run_usd": 0.5})
        assert Settings().for_project(config).budget.rebase_run_usd == 0.5


class TestTheSandboxUses:
    """A sandbox secret also says which runs reach it."""

    @staticmethod
    def widened() -> Settings:
        return Settings().with_sandbox(
            {"OPS_KEY": "not-a-real-key-1", "SHARED_KEY": "not-a-real-key-2"},
            {"OPS_KEY": ["ops"]},
        )

    def test_a_run_kind_filters_the_values(self) -> None:
        settings = self.widened()
        assert settings.sandbox_values("ops") == {
            "OPS_KEY": "not-a-real-key-1",
            "SHARED_KEY": "not-a-real-key-2",
        }
        assert settings.sandbox_values("cycle") == {"SHARED_KEY": "not-a-real-key-2"}
        assert settings.sandbox_values("planning") == {"SHARED_KEY": "not-a-real-key-2"}

    def test_no_kind_means_every_value(self) -> None:
        """The redactor reads this form, because any value could have reached a container."""
        assert set(self.widened().sandbox_values()) == {"OPS_KEY", "SHARED_KEY"}

    def test_a_use_for_an_unset_name_is_dropped(self) -> None:
        settings = Settings().with_sandbox({"A": "not-a-real-key-1"}, {"B": ["ops"]})
        assert settings.sandbox_values("cycle") == {"A": "not-a-real-key-1"}

    def test_for_project_threads_the_uses(self, no_config_file: Path) -> None:
        resolved = Settings(storage={"backend": "memory"}).for_project(
            ProjectConfig(id="alpha"),
            {"OPS_KEY": "not-a-real-key-1"},
            sandbox={"OPS_KEY": "not-a-real-key-1"},
            sandbox_uses={"OPS_KEY": ["ops"]},
        )
        assert resolved.sandbox_values("ops") == {"OPS_KEY": "not-a-real-key-1"}
        assert resolved.sandbox_values("cycle") == {}
