"""Tests for the check pre-flight that runs before an Act run gets tools.

No test here starts a container. The docker path is built and inspected, and the local path
runs a real ``make`` against a real ``Makefile`` in a temporary directory. That split keeps
the suite fast and still exercises the parser against output ``make`` actually wrote.

Four properties carry the weight.

1. **The help parser is loose.** A repository writes whatever it likes, so the parser takes
   the first token and strips the color codes. Four real output shapes get a test.
2. **The probe answers with no output convention.** ``make -n`` exits 0 for a target that
   exists and 2 for one that does not, whether or not a help target exists at all.
3. **A wider pattern list never weakens the gate.** Every shipped default stays in
   :meth:`~sodbreak.act.checks.RepoChecks.verification_patterns`, because only two of the
   nine directives match one.
4. **A failed pre-flight is not a found list of zero.** ``UNAVAILABLE`` and ``NONE`` read
   differently, and the detail sentence says which happened.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from sodbreak.act.checks import (
    CHECK_DIRECTIVES,
    PROBE_MARKER,
    CheckDirective,
    Mechanism,
    RepoChecks,
    directive_for,
    discover,
    parse_help,
)
from sodbreak.config import Sandbox, Settings
from sodbreak.targets.registry import TargetRegistry, load_registry

#: The repository root, which holds the opinions page the directive table has to match.
REPO_ROOT = Path(__file__).resolve().parent.parent

#: The page that reads the directive table as one ladder.
OPINIONS = REPO_ROOT / "docs" / "opinions.md"


@pytest.fixture
def settings() -> Settings:
    """Build settings with no configuration file in the way.

    :returns: The default settings.
    """
    return Settings()


@pytest.fixture(scope="module")
def shipped() -> TargetRegistry:
    """Load the shipped target library once for the module.

    :returns: The loaded registry.
    """
    return load_registry(None)


def write_makefile(root: Path, targets: list[str], help_body: str = "") -> None:
    """Write a Makefile holding the named targets.

    Each target echoes its own name, so a probe run exits 0 and a real run would do nothing
    harmful.

    :param root: Where to write it.
    :param targets: The target names to declare.
    :param help_body: The recipe for a ``help`` target. An empty value writes no help target.
    """
    lines = [".PHONY: " + " ".join([*targets, "help" if help_body else ""]).strip(), ""]
    if help_body:
        lines += ["help:", f"\t@printf \"%s\" '{help_body}'", ""]
    for target in targets:
        lines += [f"{target}:", f'\t@echo "{target} ran"', ""]
    (root / "Makefile").write_text("\n".join(lines), encoding="utf-8")


class TestTheDirectiveTable:
    """The fixed list of ``make`` targets sodbreak looks for."""

    def test_every_directive_renders_its_command(self) -> None:
        """A directive name becomes ``make <name>``."""
        assert [d.command for d in CHECK_DIRECTIVES][:2] == ["make test", "make lint"]

    def test_no_directive_name_repeats(self) -> None:
        """Two directives with one name would make the probe loop ambiguous."""
        names = [directive.name for directive in CHECK_DIRECTIVES]
        assert len(names) == len(set(names))

    def test_a_pattern_anchors_at_a_word_boundary(self) -> None:
        """``make test`` must not match ``make testdata``, which runs no check.

        The harness calls ``pattern.match(step)``, so the test matches the same way.
        """
        pattern = re.compile(CheckDirective("test", "pytest", "t", 1).pattern)

        assert pattern.match("make test") is not None
        assert pattern.match("make test -k slow") is not None
        assert pattern.match("make testdata") is None

    def test_a_hyphenated_name_escapes(self) -> None:
        """``tf-lint`` holds no regular expression metacharacter, and ``.`` would."""
        pattern = re.compile(CheckDirective("tf-lint", "tflint", "t", 6).pattern)

        assert pattern.match("make tf-lint") is not None
        assert pattern.match("make tfXlint") is None

    def test_a_command_finds_its_directive(self) -> None:
        """:func:`directive_for` maps a command back to its row."""
        found = directive_for("make coverage")

        assert found is not None
        assert found.tool == "coverage"
        assert found.maturity == 3

    def test_an_unknown_command_finds_nothing(self) -> None:
        """A command outside the table returns ``None`` rather than a guess."""
        assert directive_for("make release") is None


class TestTheTableMatchesTheLibraryAndThePage:
    """The maturity of a directive lives in three places, so one test ties them together.

    The directive table names a target id and a maturity. The target file names the same
    maturity. The opinions page prints both in a table a person reads. A drift there is the
    most likely failure in this whole feature, because the number is written three times.
    """

    def test_every_directive_names_a_shipped_target(self, shipped: TargetRegistry) -> None:
        """A directive pointing at no target would score a project on nothing.

        :param shipped: The loaded registry.
        """
        missing = [d.target_id for d in CHECK_DIRECTIVES if shipped.get(d.target_id) is None]

        assert missing == []

    def test_every_directive_matches_its_target_maturity(self, shipped: TargetRegistry) -> None:
        """The table and the target file have to agree on when a check starts to apply.

        :param shipped: The loaded registry.
        """
        drift = [
            (directive.name, directive.maturity, target.maturity)
            for directive in CHECK_DIRECTIVES
            if (target := shipped.get(directive.target_id)) is not None
            and target.maturity != directive.maturity
        ]

        assert drift == []

    def test_the_opinions_page_names_every_directive(self) -> None:
        """A person reads the page rather than the table, so the page has to be complete."""
        text = OPINIONS.read_text(encoding="utf-8")
        missing = [d.command for d in CHECK_DIRECTIVES if f"`{d.command}`" not in text]

        assert missing == []

    def test_the_opinions_page_matches_every_maturity(self) -> None:
        """A row in the page table carries the target id, the maturity, and the directive."""
        rows = [
            line
            for line in OPINIONS.read_text(encoding="utf-8").splitlines()
            if line.startswith("| `")
        ]
        by_target = {}
        for row in rows:
            cells = [cell.strip() for cell in row.strip("|").split("|")]
            by_target[cells[0].strip("`")] = cells[1]

        drift = [
            (directive.target_id, directive.maturity, by_target.get(directive.target_id))
            for directive in CHECK_DIRECTIVES
            if by_target.get(directive.target_id) != str(directive.maturity)
        ]

        assert drift == []

    def test_every_target_body_names_its_directive(self, shipped: TargetRegistry) -> None:
        """A council reads the body, so the body has to name the command it asks for.

        :param shipped: The loaded registry.
        """
        missing = [
            directive.name
            for directive in CHECK_DIRECTIVES
            if (target := shipped.get(directive.target_id)) is not None
            and directive.name not in target.body
        ]

        assert missing == []


class TestTheHelpParser:
    """The loose parse of whatever a help target wrote."""

    @pytest.mark.parametrize(
        ("shape", "text", "expected"),
        [
            (
                "sodbreak's own ANSI padded format",
                "\x1b[36mtest\x1b[0m            Run the test suite\n"
                "\x1b[36mlint\x1b[0m            Check the formatting\n",
                {"test", "lint"},
            ),
            (
                "a bare target: description form",
                "test: run the tests\nlint: run the linter\n",
                {"test", "lint"},
            ),
            (
                "a padded form with no colon",
                "  test        run the tests\n  coverage    measure coverage\n",
                {"test", "coverage"},
            ),
            (
                "a header line and a blank line",
                "Usage:\n\n  make test\n",
                {"Usage", "make"},
            ),
        ],
    )
    def test_the_parser_reads_a_real_shape(self, shape: str, text: str, expected: set[str]) -> None:
        """Every output shape a help target writes yields its first tokens.

        :param shape: What the case covers, for the test id.
        :param text: The help output.
        :param expected: The names the parser should find.
        """
        assert parse_help(text) >= expected, shape

    def test_an_empty_output_yields_nothing(self) -> None:
        """A repository with no help target writes nothing, which is not an error."""
        assert parse_help("") == set()

    def test_a_stray_word_costs_nothing(self) -> None:
        """The parser returns words that name no target, and discovery drops them."""
        names = parse_help("Usage:\n  make <target>\n")

        assert "Usage" in names
        assert not names & {directive.name for directive in CHECK_DIRECTIVES}


class TestTheVerificationPatterns:
    """What :class:`RepoChecks` hands to ``RequireVerification``."""

    def test_a_discovered_directive_becomes_a_pattern(self) -> None:
        """The found command's own pattern comes first."""
        checks = RepoChecks(found=["make coverage"])

        assert checks.verification_patterns()[0] == r"make\ coverage\b"

    def test_every_shipped_default_stays(self) -> None:
        """A wider list never weakens the gate, which passes when every check passed.

        Only ``make test`` and ``make lint`` match a shipped default, so dropping the
        defaults would leave ``uv run pytest`` unrecognized as a check.
        """
        from pydantic_ai_harness.require_verification import DEFAULT_VERIFICATION_COMMANDS

        patterns = RepoChecks(found=["make coverage"]).verification_patterns()

        assert set(DEFAULT_VERIFICATION_COMMANDS) <= set(patterns)

    def test_an_empty_repo_still_gets_the_defaults(self) -> None:
        """A repository with no Makefile keeps a gate rather than losing one."""
        patterns = RepoChecks().verification_patterns()

        assert patterns
        assert all(re.compile(pattern) for pattern in patterns)

    def test_no_pattern_repeats(self) -> None:
        """A duplicate pattern would cost a redundant match on every step."""
        patterns = RepoChecks(found=["make test", "make lint"]).verification_patterns()

        assert len(patterns) == len(set(patterns))

    def test_every_pattern_compiles(self) -> None:
        """A bad pattern would raise inside the harness rather than here."""
        found = [directive.command for directive in CHECK_DIRECTIVES]

        for pattern in RepoChecks(found=found).verification_patterns():
            assert re.compile(pattern)


class TestThePromptSection:
    """What the agent reads about the checks before it writes a command."""

    def test_the_section_names_every_found_command(self) -> None:
        """A named target stops the agent from guessing one."""
        section = RepoChecks(found=["make test", "make docs-lint"]).prompt_section()

        assert "`make test`" in section
        assert "`make docs-lint`" in section

    def test_the_section_states_the_consequence(self) -> None:
        """The agent has to know that a failed check commits nothing."""
        section = RepoChecks(found=["make test"]).prompt_section()

        assert "commits nothing" in section

    def test_the_section_forbids_a_pipe(self) -> None:
        """A piped command hides its exit status, so it never counts as a check."""
        section = RepoChecks(found=["make test"]).prompt_section()

        assert "pipe" in section

    def test_an_empty_found_list_writes_no_section(self) -> None:
        """A heading with no command under it would read as a missing list."""
        assert RepoChecks().prompt_section() == ""


class TestTheEventPayload:
    """What the transcript records about the pre-flight."""

    def test_the_payload_carries_both_lists(self) -> None:
        """A reader needs the absent list to see why a check did not run."""
        payload = RepoChecks(
            found=["make test"], absent=["make lint"], mechanism=Mechanism.HELP
        ).event_payload()

        assert payload == {
            "found": ["make test"],
            "absent": ["make lint"],
            "mechanism": "help",
        }

    def test_the_detail_appears_only_when_set(self) -> None:
        """An empty detail on the happy path keeps the payload short."""
        payload = RepoChecks(mechanism=Mechanism.UNAVAILABLE, detail="docker is missing")

        assert payload.event_payload()["detail"] == "docker is missing"


class TestDiscoveryOnTheHostPath:
    """The ``local`` sandbox runs the pre-flight against a real ``Makefile``.

    These tests run ``make`` for real, in a temporary directory, against a Makefile this
    file wrote. No repository text reaches a shell, so the host path is safe here.
    """

    def test_a_help_target_answers(self, settings: Settings, tmp_path: Path) -> None:
        """Both readers find the two declared targets, so the mechanism is ``BOTH``.

        :param settings: The default settings.
        :param tmp_path: The pytest temporary directory.
        """
        settings.act.sandbox = Sandbox.LOCAL
        write_makefile(tmp_path, ["test", "lint"], help_body="test: run it\\nlint: check it\\n")

        checks = discover(settings, tmp_path)

        assert checks.found == ["make test", "make lint"]
        assert "make coverage" in checks.absent
        assert checks.mechanism is Mechanism.BOTH
        assert checks.detail == ""

    def test_the_probe_answers_with_no_help_target(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        """``make -n`` needs no output convention, so it covers a repository with no help.

        :param settings: The default settings.
        :param tmp_path: The pytest temporary directory.
        """
        settings.act.sandbox = Sandbox.LOCAL
        write_makefile(tmp_path, ["test", "coverage"])

        checks = discover(settings, tmp_path)

        assert checks.found == ["make test", "make coverage"]
        assert checks.mechanism is Mechanism.PROBE

    def test_a_missing_target_is_not_a_failure(self, settings: Settings, tmp_path: Path) -> None:
        """A repository with two targets gets two checks, and nothing warns.

        :param settings: The default settings.
        :param tmp_path: The pytest temporary directory.
        """
        settings.act.sandbox = Sandbox.LOCAL
        write_makefile(tmp_path, ["test", "lint"])

        checks = discover(settings, tmp_path)

        assert len(checks.found) == 2
        assert len(checks.absent) == len(CHECK_DIRECTIVES) - 2

    def test_no_makefile_yields_an_empty_found_list(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        """``NONE`` says the repository answered nothing, rather than that nothing ran.

        :param settings: The default settings.
        :param tmp_path: The pytest temporary directory.
        """
        settings.act.sandbox = Sandbox.LOCAL

        checks = discover(settings, tmp_path)

        assert checks.found == []
        assert checks.mechanism is Mechanism.NONE
        assert "no make check target" in checks.detail

    def test_a_help_only_target_still_counts(self, settings: Settings, tmp_path: Path) -> None:
        """A target help lists and the probe rejects stays in the found list.

        An agent that runs it then reads a real failure from the repository's own
        advertised check, which is better than silence.

        :param settings: The default settings.
        :param tmp_path: The pytest temporary directory.
        """
        settings.act.sandbox = Sandbox.LOCAL
        write_makefile(tmp_path, [], help_body="shellcheck: lint the scripts\\n")

        checks = discover(settings, tmp_path)

        assert checks.found == ["make shellcheck"]
        assert checks.mechanism is Mechanism.HELP


class TestDiscoveryOnTheContainerPath:
    """The docker path, built and inspected rather than started."""

    def test_a_missing_docker_reports_unavailable(
        self, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An empty found list from a failed pre-flight has to read differently.

        :param settings: The default settings.
        :param tmp_path: The pytest temporary directory.
        :param monkeypatch: The pytest patcher.
        """
        monkeypatch.setattr("sodbreak.act.checks.shutil.which", lambda _name: None)

        checks = discover(settings, tmp_path)

        assert checks.mechanism is Mechanism.UNAVAILABLE
        assert "docker is not on PATH" in checks.detail
        assert checks.found == []
        assert len(checks.absent) == len(CHECK_DIRECTIVES)

    def test_the_mount_is_read_only_and_the_network_is_off(
        self, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Discovery writes nothing and fetches nothing, so it gets neither.

        :param settings: The default settings.
        :param tmp_path: The pytest temporary directory.
        :param monkeypatch: The pytest patcher.
        """
        seen: list[list[str]] = []
        monkeypatch.setattr("sodbreak.act.checks.shutil.which", lambda _name: "/usr/bin/docker")
        monkeypatch.setattr(
            "sodbreak.act.checks._run",
            lambda args, timeout, cwd=None: seen.append(args) or "",  # noqa: ARG005
        )

        discover(settings, tmp_path)

        args = seen[0]
        work_dir = settings.act.working_dir
        assert args[:3] == ["docker", "run", "--rm"]
        assert f"{tmp_path}:{work_dir}:ro" in args
        assert args[args.index("--network") : args.index("--network") + 2] == ["--network", "none"]
        assert settings.act.container_image in args

    def test_the_container_carries_a_name(
        self, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A timeout kills the client and leaves the container, so the name is required.

        :param settings: The default settings.
        :param tmp_path: The pytest temporary directory.
        :param monkeypatch: The pytest patcher.
        """
        seen: list[list[str]] = []
        monkeypatch.setattr("sodbreak.act.checks.shutil.which", lambda _name: "/usr/bin/docker")
        monkeypatch.setattr(
            "sodbreak.act.checks._run",
            lambda args, timeout, cwd=None: seen.append(args) or "",  # noqa: ARG005
        )

        discover(settings, tmp_path)

        name = seen[0][seen[0].index("--name") + 1]
        assert name.startswith("sodbreak-checks-")

    def test_a_timeout_removes_the_container(
        self, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A Makefile holding a slow ``$(shell ...)`` call must not leak a container.

        :param settings: The default settings.
        :param tmp_path: The pytest temporary directory.
        :param monkeypatch: The pytest patcher.
        """
        removed: list[str] = []
        monkeypatch.setattr("sodbreak.act.checks.shutil.which", lambda _name: "/usr/bin/docker")
        monkeypatch.setattr("sodbreak.act.checks._remove_container", removed.append)

        def timeout(args: list[str], timeout: float, cwd: Path | None = None) -> str:
            raise subprocess.TimeoutExpired(args, timeout)

        monkeypatch.setattr("sodbreak.act.checks._run", timeout)

        checks = discover(settings, tmp_path)

        assert removed and removed[0].startswith("sodbreak-checks-")
        assert checks.mechanism is Mechanism.UNAVAILABLE
        assert "timed out" in checks.detail

    def test_a_timeout_uses_the_shell_timeout(
        self, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The pre-flight waits exactly as long as a shell call does.

        :param settings: The default settings.
        :param tmp_path: The pytest temporary directory.
        :param monkeypatch: The pytest patcher.
        """
        seen: list[float] = []
        monkeypatch.setattr("sodbreak.act.checks.shutil.which", lambda _name: "/usr/bin/docker")
        monkeypatch.setattr(
            "sodbreak.act.checks._run",
            lambda args, timeout, cwd=None: seen.append(timeout) or "",  # noqa: ARG005
        )

        discover(settings, tmp_path)

        assert seen == [settings.act.shell_timeout]

    def test_an_os_error_reports_unavailable(
        self, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A docker daemon that is not running must not end the Act run.

        :param settings: The default settings.
        :param tmp_path: The pytest temporary directory.
        :param monkeypatch: The pytest patcher.
        """
        monkeypatch.setattr("sodbreak.act.checks.shutil.which", lambda _name: "/usr/bin/docker")

        def fail(args: list[str], timeout: float, cwd: Path | None = None) -> str:
            raise OSError("no such file")

        monkeypatch.setattr("sodbreak.act.checks._run", fail)

        checks = discover(settings, tmp_path)

        assert checks.mechanism is Mechanism.UNAVAILABLE
        assert "could not start" in checks.detail

    def test_the_output_splits_on_the_marker(
        self, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One container answers two readers, so the halves need separating.

        :param settings: The default settings.
        :param tmp_path: The pytest temporary directory.
        :param monkeypatch: The pytest patcher.
        """
        output = f"test: run it\n{PROBE_MARKER}\ncoverage\n"
        monkeypatch.setattr("sodbreak.act.checks.shutil.which", lambda _name: "/usr/bin/docker")
        monkeypatch.setattr(
            "sodbreak.act.checks._run",
            lambda args, timeout, cwd=None: output,  # noqa: ARG005
        )

        checks = discover(settings, tmp_path)

        assert checks.found == ["make test", "make coverage"]
        assert checks.mechanism is Mechanism.BOTH

    def test_the_container_path_runs_nowhere_in_particular(
        self, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--workdir`` already sets the directory, so the client needs no ``cwd``.

        :param settings: The default settings.
        :param tmp_path: The pytest temporary directory.
        :param monkeypatch: The pytest patcher.
        """
        seen: list[Path | None] = []
        monkeypatch.setattr("sodbreak.act.checks.shutil.which", lambda _name: "/usr/bin/docker")
        monkeypatch.setattr(
            "sodbreak.act.checks._run",
            lambda args, timeout, cwd=None: seen.append(cwd) or "",  # noqa: ARG005
        )

        discover(settings, tmp_path)

        assert seen == [None]


class TestTheKubernetesPath:
    """A pod pre-flight is not built yet, and the run must survive that."""

    def test_the_cluster_path_skips(self, settings: Settings, tmp_path: Path) -> None:
        """``SKIPPED`` says the pre-flight did not run, which is not an empty repository.

        :param settings: The default settings.
        :param tmp_path: The pytest temporary directory.
        """
        settings.act.sandbox = Sandbox.KUBERNETES

        checks = discover(settings, tmp_path)

        assert checks.mechanism is Mechanism.SKIPPED
        assert checks.found == []
        assert len(checks.absent) == len(CHECK_DIRECTIVES)
        assert "pod pre-flight" in checks.detail

    def test_the_cluster_path_still_gets_a_gate(self, settings: Settings, tmp_path: Path) -> None:
        """A skipped pre-flight falls back to the shipped patterns rather than to none.

        :param settings: The default settings.
        :param tmp_path: The pytest temporary directory.
        """
        settings.act.sandbox = Sandbox.KUBERNETES

        assert discover(settings, tmp_path).verification_patterns()
