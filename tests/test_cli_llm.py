"""Cover the ``sodbreak llm`` command.

No test here reaches a provider. The command makes no network call by design, so the tests
need no mock at all. :func:`tests.conftest.isolate_environment` strips every provider
variable, which means a test starts from "nothing is set" whatever the developer's shell
holds.

Two behaviors carry the weight.

The exit code has to mean something. ``check`` and ``roles`` return 2 when a run cannot
start, so a CI job or a wrapper script can gate on it rather than parse the output.

The output must never carry a credential value. A test asserts that directly against a set
key, because a command that prints a key into a CI log has leaked it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sodbreak.cli import llm_cmd
from sodbreak.cli.common import EXIT_OK, EXIT_USAGE
from sodbreak.llm.providers import PROVIDERS

#: A value no provider would accept. It stands in for a key, so a test can assert that the
#: output never carries it.
FAKE_KEY = "not-a-real-testing-credential"


def _run(*argv: str) -> int:
    """Parse arguments and run the command.

    :param argv: The arguments a user would type after ``sodbreak llm``.
    :returns: The exit code.
    """
    args = llm_cmd.get_argparse().parse_args(argv)
    return llm_cmd.run(args)


class TestTheParser:
    """Cover the arguments."""

    def test_check_is_the_default_action(self) -> None:
        """A bare command has to answer the question an operator asks most."""
        assert llm_cmd.get_argparse().parse_args([]).action == "check"

    def test_an_unknown_action_is_rejected(self) -> None:
        """A typo has to fail at parse time rather than during a run."""
        with pytest.raises(SystemExit):
            llm_cmd.get_argparse().parse_args(["lsit"])

    def test_add_arguments_sets_the_handler(self) -> None:
        """The dispatcher reads this attribute to find what to run."""
        parser = llm_cmd.get_argparse()
        assert parser.parse_args([]).handler is llm_cmd.run


class TestList:
    """Cover the ``list`` action."""

    def test_it_prints_every_backend(self, capsys: pytest.CaptureFixture[str]) -> None:
        """A new registry entry has to appear with no edit to this command.

        :param capsys: The pytest output capture.
        """
        from sodbreak.llm.providers import PROVIDERS

        assert _run("list") == EXIT_OK
        out = capsys.readouterr().out
        for name, spec in PROVIDERS.items():
            assert name in out
            assert spec.model in out
            for arg in spec.args:
                assert arg.flag in out
                assert arg.env_var in out

    def test_it_marks_the_required_values(self, capsys: pytest.CaptureFixture[str]) -> None:
        """An operator has to see which values a run cannot start without.

        :param capsys: The pytest output capture.
        """
        _run("list")
        out = capsys.readouterr().out
        assert "required" in out
        assert "optional" in out

    def test_it_needs_no_configuration_file(self, capsys: pytest.CaptureFixture[str]) -> None:
        """The action has to work before a project has a configuration file.

        An operator runs ``list`` while setting the file up, so an absent file prints the
        shipped backends rather than an error.

        :param capsys: The pytest output capture.
        """
        assert _run("list") == EXIT_OK
        assert capsys.readouterr().out

    def test_it_prints_a_configured_backend(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
    ) -> None:
        """A ``[providers]`` entry has to appear beside the shipped backends.

        The entry prints a configuration key where a shipped backend prints a flag, and it
        prints no flags line at all. A parser is built before any configuration file is
        read, so a configured backend can carry no flag.

        :param capsys: The pytest output capture.
        :param tmp_path: The pytest temporary directory.
        """
        path = tmp_path / "sodbreak.toml"
        path.write_text(
            '[providers.vllm]\nkind = "openai-compatible"\n'
            'base_url = "http://vllm.internal:8000/v1"\nmodel = "vllm:qwen3-coder-30b"\n',
            encoding="utf-8",
        )
        assert _run("list", "--config", str(path)) == EXIT_OK
        out = capsys.readouterr().out
        assert "vllm:qwen3-coder-30b" in out
        assert "configured, openai-compatible" in out
        assert "providers.vllm.base_url" in out
        assert "$VLLM_BASE_URL" in out
        block = out.split("\n\nvllm\n", 1)[1].split("\n\n", 1)[0]
        assert "flags" not in block
        assert "note" in block
        assert "(default http://vllm.internal:8000/v1)" in block

    def test_it_marks_an_adjusted_backend(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
    ) -> None:
        """An adjusted shipped backend has to say that it was adjusted.

        Without the marker the output is identical to the shipped entry apart from one
        value, and an operator cannot tell a setting that took effect from one that did
        nothing.

        :param capsys: The pytest output capture.
        :param tmp_path: The pytest temporary directory.
        """
        path = tmp_path / "sodbreak.toml"
        path.write_text(
            '[providers.ollama]\nbase_url = "http://gpu-box.internal:11434/v1"\n',
            encoding="utf-8",
        )
        assert _run("list", "--config", str(path)) == EXIT_OK
        out = capsys.readouterr().out
        assert "shipped, adjusted by [providers.ollama]" in out
        assert "(default http://gpu-box.internal:11434/v1)" in out
        assert out.count("source  shipped, built-in") == len(PROVIDERS) - 1


class TestCheck:
    """Cover the ``check`` action."""

    def test_an_unset_credential_reports_usage(
        self,
        no_config_file: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A run that cannot start has to return a non-zero code.

        :param no_config_file: The fixture that points the loader at no file.
        :param capsys: The pytest output capture.
        """
        assert _run("check") == EXIT_USAGE
        out = capsys.readouterr().out
        assert "FAIL" in out
        assert "ANTHROPIC_API_KEY" in out

    def test_a_set_credential_reports_ok(
        self,
        no_config_file: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Every configured backend reachable has to return zero.

        :param no_config_file: The fixture that points the loader at no file.
        :param monkeypatch: The pytest environment patcher.
        :param capsys: The pytest output capture.
        """
        monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
        monkeypatch.setenv("FIREWORKS_API_KEY", FAKE_KEY)
        assert _run("check") == EXIT_OK
        assert "FAIL" not in capsys.readouterr().out

    def test_it_never_prints_a_credential(
        self,
        no_config_file: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A key in the output would leak into a CI log.

        :param no_config_file: The fixture that points the loader at no file.
        :param monkeypatch: The pytest environment patcher.
        :param capsys: The pytest output capture.
        """
        monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
        monkeypatch.setenv("FIREWORKS_API_KEY", FAKE_KEY)
        _run("check")
        assert FAKE_KEY not in capsys.readouterr().out

    def test_the_default_checks_only_the_configured_backends(
        self,
        no_config_file: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """An unused backend reporting a missing credential is noise.

        The shipped table names anthropic and fireworks alone, so litellm must not appear.

        :param no_config_file: The fixture that points the loader at no file.
        :param capsys: The pytest output capture.
        """
        _run("check")
        out = capsys.readouterr().out
        assert "anthropic" in out
        assert "litellm" not in out

    def test_the_all_flag_checks_every_backend(
        self,
        no_config_file: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """An operator setting a new backend up wants the whole list.

        :param no_config_file: The fixture that points the loader at no file.
        :param capsys: The pytest output capture.
        """
        from sodbreak.llm.providers import PROVIDERS

        _run("check", "--all")
        out = capsys.readouterr().out
        for name in PROVIDERS:
            assert name in out

    def test_a_table_of_unknown_backends_says_so(
        self,
        no_config_file: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """An empty backend list has to print a reason rather than nothing at all.

        An empty registry stands in for the real case, which is a ``[models]`` table naming
        only prefixes the registry does not carry. A silent exit zero would read as a pass.

        :param no_config_file: The fixture that points the loader at no file.
        :param monkeypatch: The pytest attribute patcher.
        :param capsys: The pytest output capture.
        """
        monkeypatch.setattr("sodbreak.llm.providers.PROVIDERS", {})
        assert _run("check") == EXIT_OK
        assert "no backend this registry carries" in capsys.readouterr().out

    def test_a_failure_prints_the_note(
        self,
        no_config_file: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The litellm note names the misroute, which is the reason to care.

        :param no_config_file: The fixture that points the loader at no file.
        :param capsys: The pytest output capture.
        """
        _run("check", "--all")
        assert "api.openai.com" in capsys.readouterr().out


class TestRoles:
    """Cover the ``roles`` action."""

    def test_it_maps_every_role_to_a_backend(
        self,
        no_config_file: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """An operator has to see which backend answers which council seat.

        :param no_config_file: The fixture that points the loader at no file.
        :param capsys: The pytest output capture.
        """
        _run("roles")
        out = capsys.readouterr().out
        assert "councilor.fast" in out
        assert "fireworks" in out

    def test_it_groups_the_missing_values(
        self,
        no_config_file: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """One unset key breaks several roles, so the fix prints once.

        A line per role would print the same remedy four times and bury it.

        :param no_config_file: The fixture that points the loader at no file.
        :param capsys: The pytest output capture.
        """
        assert _run("roles") == EXIT_USAGE
        out = capsys.readouterr().out
        assert out.count("Set --anthropic-api-key") == 1
        assert "councilor.contrarian" in out

    def test_a_reachable_table_reports_ok(
        self,
        no_config_file: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Every role reachable has to return zero and print no remedy.

        :param no_config_file: The fixture that points the loader at no file.
        :param monkeypatch: The pytest environment patcher.
        :param capsys: The pytest output capture.
        """
        monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
        monkeypatch.setenv("FIREWORKS_API_KEY", FAKE_KEY)
        assert _run("roles") == EXIT_OK
        out = capsys.readouterr().out
        assert "cannot start" not in out
        assert "Set --" not in out

    def test_it_never_prints_a_credential(
        self,
        no_config_file: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A key in the output would leak into a CI log.

        :param no_config_file: The fixture that points the loader at no file.
        :param monkeypatch: The pytest environment patcher.
        :param capsys: The pytest output capture.
        """
        monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
        monkeypatch.setenv("FIREWORKS_API_KEY", FAKE_KEY)
        _run("roles")
        assert FAKE_KEY not in capsys.readouterr().out
