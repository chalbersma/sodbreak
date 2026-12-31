"""Tests for the command line tools.

One rule here is worth stating, because the documentation build depends on it.
`sphinx-argparse` calls ``get_argparse`` with its defaults and never passes ``color``. So
every module must expose that function, and its ``color`` default must stay ``False``. A
module that breaks either rule breaks ``make docs`` rather than the test suite, and the
failure would read as a Sphinx problem. :class:`TestTheArgparseContract` catches it here.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from sodbreak import __version__
from sodbreak.cli import (
    common,
    config_cmd,
    council_cmd,
    cycle_cmd,
    llm_cmd,
    main,
    project_cmd,
    secret_cmd,
    serve_cmd,
    storage_cmd,
    targets_cmd,
    user_cmd,
    work_cmd,
    worker_cmd,
)
from sodbreak.cli.common import EXIT_OK, EXIT_USAGE, add_global_arguments, settings_from_args
from sodbreak.storage.memory import MemoryRecordStore

#: Every module that `sphinx-argparse` documents. A new command joins this list.
ARGPARSE_MODULES = [
    main,
    config_cmd,
    council_cmd,
    cycle_cmd,
    llm_cmd,
    project_cmd,
    secret_cmd,
    serve_cmd,
    storage_cmd,
    targets_cmd,
    user_cmd,
    work_cmd,
    worker_cmd,
]


class TestTheArgparseContract:
    """The contract `sphinx-argparse` and ``docs/cli.md`` rely on."""

    @pytest.mark.parametrize("module", ARGPARSE_MODULES, ids=lambda m: m.__name__)
    def test_the_module_builds_a_parser_with_no_arguments(self, module: object) -> None:
        parser = module.get_argparse()  # type: ignore[attr-defined]
        assert isinstance(parser, argparse.ArgumentParser)

    @pytest.mark.parametrize("module", ARGPARSE_MODULES, ids=lambda m: m.__name__)
    def test_color_defaults_to_off(self, module: object) -> None:
        """`sphinx-argparse` renders the help text, so a color escape would reach the page."""
        import inspect

        signature = inspect.signature(module.get_argparse)  # type: ignore[attr-defined]
        assert signature.parameters["color"].default is False

    @pytest.mark.parametrize("module", ARGPARSE_MODULES, ids=lambda m: m.__name__)
    def test_the_parser_carries_a_description(self, module: object) -> None:
        """The help text must explain the purpose to a later reader, human or model."""
        parser = module.get_argparse()  # type: ignore[attr-defined]
        assert parser.description
        assert len(parser.description) > 60

    @pytest.mark.parametrize("module", ARGPARSE_MODULES, ids=lambda m: m.__name__)
    def test_color_on_still_builds(self, module: object) -> None:
        """``main`` passes ``color=True``, so the keyword has to reach argparse cleanly."""
        assert module.get_argparse(color=True) is not None  # type: ignore[attr-defined]

    def test_the_program_name_is_configurable(self) -> None:
        assert config_cmd.get_argparse(prog="other").prog == "other"


class TestDispatcher:
    """``sodbreak`` with no subcommand must help rather than fail silently."""

    def test_every_registered_subcommand_imports(self) -> None:
        for subcommand in main.SUBCOMMANDS:
            module = main._load(subcommand)
            assert hasattr(module, "add_arguments")
            assert hasattr(module, "get_argparse")

    def test_every_registered_subcommand_parses(self) -> None:
        parser = main.get_argparse()
        for subcommand in main.SUBCOMMANDS:
            args = parser.parse_args([subcommand.name])
            assert args.command == subcommand.name
            assert callable(args.handler)

    def test_no_subcommand_prints_help_and_reports_usage(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert main.main([]) == EXIT_USAGE
        assert "sodbreak runs a governed agent loop" in capsys.readouterr().out

    def test_the_version_flag_prints_the_package_version(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as exit_info:
            main.main(["--version"])
        assert exit_info.value.code == EXIT_OK
        assert __version__ in capsys.readouterr().out

    def test_an_unknown_subcommand_exits_with_usage(self) -> None:
        with pytest.raises(SystemExit) as exit_info:
            main.main(["nosuchcommand"])
        assert exit_info.value.code == EXIT_USAGE

    def test_it_calls_the_handler_of_the_chosen_subcommand(
        self, no_config_file: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert main.main(["config", "paths"]) == EXIT_OK
        assert "sodbreak.toml" in capsys.readouterr().out

    def test_the_help_output_lists_every_subcommand(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            main.main(["--help"])
        output = capsys.readouterr().out
        for subcommand in main.SUBCOMMANDS:
            assert subcommand.name in output


class TestGlobalArguments:
    """One flag means one thing in every command."""

    def test_the_flags_parse_with_their_defaults(self) -> None:
        parser = add_global_arguments(argparse.ArgumentParser())
        args = parser.parse_args([])
        assert args.config is None
        assert args.project is None
        assert args.log_level is None
        assert args.text_logs is False

    def test_the_config_flag_becomes_a_path(self) -> None:
        parser = add_global_arguments(argparse.ArgumentParser())
        assert parser.parse_args(["--config", "a/b.toml"]).config == Path("a/b.toml")

    def test_an_unknown_log_level_is_rejected_at_parse_time(self) -> None:
        parser = add_global_arguments(argparse.ArgumentParser())
        with pytest.raises(SystemExit):
            parser.parse_args(["--log-level", "LOUD"])

    def test_the_exit_codes_are_distinct(self) -> None:
        """A caller branches on these, so two of them must never collide."""
        codes = {common.EXIT_OK, common.EXIT_USAGE, common.EXIT_POLICY}
        assert len(codes) == 3


class TestSettingsFromArgs:
    """A global flag beats both the environment and the TOML file."""

    def test_the_project_flag_overrides_the_file(self, config_file: Path) -> None:
        parser = add_global_arguments(argparse.ArgumentParser())
        args = parser.parse_args(["--config", str(config_file), "--project", "from-the-flag"])
        assert settings_from_args(args).project.id == "from-the-flag"

    def test_the_log_flags_override_the_file(self, config_file: Path) -> None:
        parser = add_global_arguments(argparse.ArgumentParser())
        args = parser.parse_args(["--config", str(config_file), "--log-level", "DEBUG"])
        settings = settings_from_args(args)
        assert settings.logs.level == "DEBUG"
        assert settings.logs.json_output is False  # the fixture file turns JSON off

    def test_the_text_logs_flag_turns_json_off(self, no_config_file: Path) -> None:
        parser = add_global_arguments(argparse.ArgumentParser())
        args = parser.parse_args(["--text-logs"])
        assert settings_from_args(args).logs.json_output is False

    def test_no_flag_leaves_the_configured_values(self, no_config_file: Path) -> None:
        parser = add_global_arguments(argparse.ArgumentParser())
        settings = settings_from_args(parser.parse_args([]))
        assert settings.logs.level == "INFO"
        assert settings.logs.json_output is True

    def test_a_namespace_missing_the_flags_still_works(self, no_config_file: Path) -> None:
        """A later command may build its namespace by hand, so the getattr guards matter."""
        assert settings_from_args(argparse.Namespace()).project.id == "sodbreak"


class TestConfigCommand:
    """``sodbreak config`` answers which value a process is actually using."""

    def _run(self, argv: list[str]) -> int:
        parser = main.get_argparse()
        args = parser.parse_args(argv)
        return int(args.handler(args))

    def test_show_prints_json(self, config_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
        assert self._run(["config", "--config", str(config_file), "show"]) == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert payload["project"]["id"] == "fixture"
        assert payload["storage"]["table_name"] == "fixture-table"

    def test_show_is_the_default_action(
        self, config_file: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert self._run(["config", "--config", str(config_file)]) == EXIT_OK
        assert json.loads(capsys.readouterr().out)["project"]["id"] == "fixture"

    def test_show_masks_every_secret(
        self,
        no_config_file: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("SODBREAK_JIRA_TOKEN", "not-a-real-token")
        assert self._run(["config", "show"]) == EXIT_OK
        output = capsys.readouterr().out
        assert "not-a-real-token" not in output
        assert json.loads(output)["jira_token"] == "**********"

    def test_the_toml_keys_format_prints_sorted_dotted_keys(
        self, config_file: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert self._run(["config", "--config", str(config_file), "--format", "toml-keys"]) == 0
        lines = capsys.readouterr().out.splitlines()
        assert 'project.id = "fixture"' in lines
        assert lines == sorted(lines)

    def test_paths_reports_a_found_file(
        self, config_file: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert self._run(["config", "--config", str(config_file), "paths"]) == EXIT_OK
        output = capsys.readouterr().out
        assert "found" in output
        assert str(config_file) in output

    def test_paths_reports_a_missing_file(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        absent = tmp_path / "absent.toml"
        assert self._run(["config", "--config", str(absent), "paths"]) == EXIT_OK
        assert "missing" in capsys.readouterr().out

    def test_paths_with_no_flag_lists_the_default_candidates(
        self, no_config_file: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert self._run(["config", "paths"]) == EXIT_OK
        output = capsys.readouterr().out
        assert "config/sodbreak.toml" in output
        assert "sodbreak.toml" in output

    def test_an_unknown_action_is_rejected(self) -> None:
        with pytest.raises(SystemExit):
            main.get_argparse().parse_args(["config", "explode"])

    def test_an_unknown_format_is_rejected(self) -> None:
        with pytest.raises(SystemExit):
            main.get_argparse().parse_args(["config", "--format", "yaml"])


class TestFlatten:
    """The ``toml-keys`` renderer, checked directly."""

    def test_it_renders_one_line_per_leaf(self) -> None:
        lines = config_cmd._flatten({"a": {"b": 1}, "c": "two"})
        assert lines == ["a.b = 1", 'c = "two"']

    def test_it_sorts_the_lines(self) -> None:
        assert config_cmd._flatten({"z": 1, "a": 2}) == ["a = 2", "z = 1"]

    def test_a_list_renders_as_one_value(self) -> None:
        assert config_cmd._flatten({"mix": ["a", "b"]}) == ['mix = ["a", "b"]']

    def test_an_unserializable_value_renders_as_text(self) -> None:
        assert config_cmd._flatten({"p": Path("/tmp/x")})[0].startswith("p = ")


class TestProjectSettings:
    """A command acts on the project the catalog names, and the TOML seeds the first."""

    @pytest.fixture
    def records(self) -> MemoryRecordStore:
        return MemoryRecordStore()

    @pytest.fixture
    def process(self, no_config_file: Path) -> Any:
        parser = add_global_arguments(argparse.ArgumentParser())
        return parser.parse_args([]), settings_from_args(parser.parse_args([]))

    def test_an_empty_catalog_falls_back_to_the_toml(
        self, records: MemoryRecordStore, process: Any
    ) -> None:
        args, settings = process
        assert common.project_settings(args, settings, records) is settings

    def test_the_flag_with_an_empty_catalog_keeps_the_pinned_id(
        self, records: MemoryRecordStore, no_config_file: Path
    ) -> None:
        """A fresh checkout and every offline test run under the id the flag named."""
        parser = add_global_arguments(argparse.ArgumentParser())
        args = parser.parse_args(["--project", "scratch"])
        settings = settings_from_args(args)
        assert common.project_settings(args, settings, records).project.id == "scratch"

    def test_one_enabled_project_is_the_one(self, records: MemoryRecordStore, process: Any) -> None:
        from sodbreak.models.project import ProjectConfig
        from sodbreak.projects.catalog import ProjectCatalog

        args, settings = process
        catalog = ProjectCatalog(records=records, settings=settings)
        catalog.create(
            ProjectConfig(id="payments", jira={"url": "https://x.atlassian.net"}), by="t"
        )
        resolved = common.project_settings(args, settings, records)
        assert resolved.project.id == "payments"
        assert resolved.jira.url == "https://x.atlassian.net"

    def test_two_enabled_projects_refuse_to_guess(
        self, records: MemoryRecordStore, process: Any
    ) -> None:
        from sodbreak.models.project import ProjectConfig
        from sodbreak.projects.catalog import ProjectCatalog

        args, settings = process
        catalog = ProjectCatalog(records=records, settings=settings)
        catalog.create(ProjectConfig(id="payments"), by="t")
        catalog.create(ProjectConfig(id="billing"), by="t")
        with pytest.raises(common.ProjectChoiceError, match="--project"):
            common.project_settings(args, settings, records)

    def test_the_flag_picks_one_of_several(
        self, records: MemoryRecordStore, no_config_file: Path
    ) -> None:
        from sodbreak.models.project import ProjectConfig
        from sodbreak.projects.catalog import ProjectCatalog

        parser = add_global_arguments(argparse.ArgumentParser())
        args = parser.parse_args(["--project", "billing"])
        settings = settings_from_args(args)
        catalog = ProjectCatalog(records=records, settings=settings)
        catalog.create(ProjectConfig(id="payments"), by="t")
        catalog.create(ProjectConfig(id="billing", name="Billing"), by="t")
        resolved = common.project_settings(args, settings, records)
        assert resolved.project.id == "billing"

    def test_the_flag_naming_a_stranger_is_refused_once_the_catalog_has_projects(
        self, records: MemoryRecordStore, no_config_file: Path
    ) -> None:
        from sodbreak.models.project import ProjectConfig
        from sodbreak.projects.catalog import ProjectCatalog

        parser = add_global_arguments(argparse.ArgumentParser())
        args = parser.parse_args(["--project", "ghost"])
        settings = settings_from_args(args)
        ProjectCatalog(records=records, settings=settings).create(
            ProjectConfig(id="payments"), by="t"
        )
        with pytest.raises(common.ProjectChoiceError, match="no project 'ghost'"):
            common.project_settings(args, settings, records)

    def test_a_disabled_project_is_still_reachable_by_name(
        self, records: MemoryRecordStore, no_config_file: Path
    ) -> None:
        """An operator fixing a disabled project needs its commands to reach it."""
        from sodbreak.models.project import ProjectConfig
        from sodbreak.projects.catalog import ProjectCatalog

        parser = add_global_arguments(argparse.ArgumentParser())
        args = parser.parse_args(["--project", "old"])
        settings = settings_from_args(args)
        ProjectCatalog(records=records, settings=settings).create(
            ProjectConfig(id="old", enabled=False), by="t"
        )
        assert common.project_settings(args, settings, records).project.id == "old"


class TestTheCliActor:
    def test_it_names_the_terminal_user(self) -> None:
        actor = common.cli_actor()
        assert actor.startswith("cli:")
        assert len(actor) > len("cli:")

    def test_a_host_with_no_user_still_names_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import getpass

        def refuse() -> str:
            raise OSError("no passwd entry")

        monkeypatch.setattr(getpass, "getuser", refuse)
        assert common.cli_actor() == "cli:unknown"
