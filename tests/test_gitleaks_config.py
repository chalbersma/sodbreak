"""Guard the gitleaks configuration against a silent failure.

The secret scanner is the only control that stops a credential from reaching the history. It
fails quietly in three ways, and all three happened during the build.

1. An unknown allowlist key gets dropped with no warning. ``matchCondition`` is the plausible
   misspelling of ``condition``, and it turns a two part allowlist into a path only allowlist.
   Every finding under ``tests/`` then disappears and the scan reports success.
2. ``condition = "AND"`` holds in ``gitleaks git`` and in ``gitleaks protect``, and version
   8.30.1 ignores it in ``gitleaks dir``. A path restricted allowlist is then strict in the
   pre-commit hook and loose in ``make secrets``. So the configuration mixes no path rule with
   a regex rule, and the tests below run both scan modes and require one verdict.
3. A badly shaped fake key passes the scan, which reads as a broken hook. The default
   ``aws-access-token`` rule needs the base32 alphabet and an entropy above 3.

The first group of tests reads the configuration file. The second group runs the binary, so it
skips when gitleaks is absent.
"""

from __future__ import annotations

import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = REPO_ROOT / ".gitleaks.toml"

#: The config the working tree pass reads. It extends :data:`CONFIG_PATH` and exempts one more
#: path. See :class:`TestTheWorkingTreeSplit`.
DIR_CONFIG_PATH = REPO_ROOT / ".gitleaks.dir.toml"

#: The key is split so that no key shaped string sits in this file. gitleaks scans this file
#: too, and a tracked literal would either trip the hook or need an allowlist entry.
FAKE_KEY_ID = "AKIA" + "454ML6LG4TJFCZ4K"

#: The allowlist key that joins a path rule to a regex rule.
CONDITION_KEY = "condition"

#: The misspelling that costs you the whole allowlist.
BAD_CONDITION_KEY = "matchCondition"


@pytest.fixture(scope="module")
def config() -> dict:
    """Parse the shipped gitleaks configuration.

    :returns: The parsed TOML document.
    """
    return tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def allowlists(config: dict) -> list[dict]:
    """Return every top level allowlist block.

    :param config: The parsed configuration.
    :returns: The allowlist blocks, in file order.
    """
    return config["allowlists"]


class TestTheConfiguration:
    """Read the configuration file and check the shape of each block."""

    def test_the_default_rules_stay_on(self, config: dict) -> None:
        """Dropping the defaults would remove every provider rule at once."""
        assert config["extend"]["useDefault"] is True

    def test_the_custom_rules_are_present(self, config: dict) -> None:
        """Three rules cover patterns the defaults miss."""
        ids = {rule["id"] for rule in config["rules"]}
        assert ids == {
            "sodbreak-env-assignment",
            "sodbreak-provider-key",
            "sodbreak-atlassian-token",
        }

    def test_every_allowlist_states_a_reason(self, allowlists: list[dict]) -> None:
        """An allowlist with no reason is how a real secret gets in."""
        for entry in allowlists:
            assert entry.get("description", "").strip()

    def test_no_allowlist_uses_the_misspelled_condition_key(self, allowlists: list[dict]) -> None:
        """An ignored key leaves the scan reporting success for the wrong reason."""
        for entry in allowlists:
            assert BAD_CONDITION_KEY not in entry

    def test_no_allowlist_mixes_a_path_rule_with_a_regex_rule(self, allowlists: list[dict]) -> None:
        """Two conditions in one block behave differently per scan mode.

        The join needs ``condition = "AND"``, and ``gitleaks dir`` ignores that key in 8.30.1.
        So a mixed block is strict in the hook and loose in ``make secrets``. Split the block
        in two instead, or drop one of the two rules.
        """
        for entry in allowlists:
            assert not ("paths" in entry and "regexes" in entry)

    def test_a_two_part_allowlist_would_require_both_parts(self, allowlists: list[dict]) -> None:
        """A guard for the day someone adds a mixed block anyway.

        The previous test rejects a mixed block outright. If a later change needs one, the
        join key has to be present and spelled correctly. This test keeps that requirement
        attached to the file rather than to a commit message.
        """
        for entry in allowlists:
            if "paths" in entry and "regexes" in entry:
                assert entry.get(CONDITION_KEY) == "AND"

    def test_no_allowlist_matches_a_whole_line(self, allowlists: list[dict]) -> None:
        """The default target is the secret. A line target exempts far more than intended."""
        for entry in allowlists:
            assert entry.get("regexTarget", "secret") == "secret"

    def test_the_word_allowlist_stands_alone(self, allowlists: list[dict]) -> None:
        """The word list earns its narrowness from the match target, not from a path."""
        word_lists = [
            entry
            for entry in allowlists
            if any("changeme" in pattern for pattern in entry.get("regexes", []))
        ]
        assert len(word_lists) == 1
        assert "paths" not in word_lists[0]


def find_gitleaks() -> str | None:
    """Find the gitleaks binary, past the mise shim.

    ``shutil.which`` returns the mise shim, and that shim resolves no version when the working
    directory sits outside the project. These tests run a scan from inside a scratch
    directory, because an allowlist path rule anchors at the start and never matches an
    absolute path. So they need the real binary rather than the shim.

    :returns: An absolute path to the binary, or ``None`` when gitleaks is absent.
    """
    probe = subprocess.run(
        ["mise", "which", "gitleaks"], cwd=REPO_ROOT, capture_output=True, text=True
    )
    if probe.returncode == 0 and probe.stdout.strip():
        return probe.stdout.strip()
    return shutil.which("gitleaks")


GITLEAKS = find_gitleaks()

requires_gitleaks = pytest.mark.skipif(
    GITLEAKS is None, reason="gitleaks is not installed. mise install supplies it"
)


def run_gitleaks(arguments: list[str], cwd: Path, config: str = str(CONFIG_PATH)) -> int:
    """Run one gitleaks command and return its verdict.

    A toolchain error also exits 1, which reads as a finding and so turns a broken run into a
    passing negative test. This function rejects that outcome, by checking the output text as
    well as the exit code.

    :param arguments: The gitleaks arguments, with no binary name and no shared flags.
    :param cwd: The working directory. An allowlist path rule resolves against it.
    :param config: The configuration file. The default is the base file every pass reads.
        :class:`TestTheWorkingTreeSplit` passes the working tree file instead.
    :returns: The exit code. 0 means clean and 1 means a finding.
    """
    command = [GITLEAKS, *arguments, "--config", config, "--redact", "--no-banner"]
    result = subprocess.run(command, cwd=cwd, capture_output=True, text=True)
    output = result.stdout + result.stderr
    verdicts = ("leaks found", "no leaks found")
    assert any(word in output for word in verdicts), f"gitleaks did not run:\n{output}"
    assert result.returncode in (0, 1), f"gitleaks exited {result.returncode}:\n{output}"
    return result.returncode


def scan(directory: Path, path: str, text: str) -> int:
    """Write one file in a throwaway repository and scan it in both modes.

    Both modes have to agree. ``gitleaks protect`` backs the pre-commit hook. ``gitleaks dir``
    backs the second pass in ``make secrets``, and it reads an allowlist differently. A mode
    that reports clean while the other reports a finding is the failure this guards.

    Both calls pass a relative path and run from the scratch repository. An allowlist path
    rule anchors at the start, so an absolute path would match no rule and the check would
    pass for the wrong reason.

    :param directory: A directory that holds a git repository.
    :param path: The path of the file, relative to the scratch repository root.
    :param text: The content to write.
    :returns: The shared verdict. 0 means clean and 1 means a finding.
    """
    target = directory / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", path], cwd=directory, check=True, capture_output=True)
    staged = run_gitleaks(["protect", "--staged"], cwd=directory)
    on_disk = run_gitleaks(["dir", path], cwd=directory)
    subprocess.run(["git", "rm", "--cached", "-q", path], cwd=directory, check=True)
    target.unlink()
    assert staged == on_disk, (
        f"the two scan modes disagree on {path}: protect={staged} dir={on_disk}. "
        "An allowlist that mixes a path rule with a regex rule causes this."
    )
    return staged


@pytest.fixture
def scratch_repo(tmp_path: Path) -> Path:
    """Build an empty git repository under the temporary directory.

    :param tmp_path: The pytest temporary directory.
    :returns: The repository root.
    """
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return tmp_path


@requires_gitleaks
@pytest.mark.slow
class TestTheScanner:
    """Run the binary against a staged change and check the verdict."""

    def test_a_key_in_a_source_file_is_a_finding(self, scratch_repo: Path) -> None:
        """The baseline case. No allowlist touches a source path."""
        assert scan(scratch_repo, "app/client.py", f"key_id = {FAKE_KEY_ID}\n") == 1

    @pytest.mark.parametrize("path", ["tests/test_thing.py", "docs/guide.md"])
    def test_a_key_in_a_fixture_path_is_still_a_finding(
        self, scratch_repo: Path, path: str
    ) -> None:
        """This is the case the misspelled condition key let through."""
        assert scan(scratch_repo, path, f"key_id = {FAKE_KEY_ID}\n") == 1

    def test_the_standard_moto_key_is_allowed(self, scratch_repo: Path) -> None:
        """A moto client needs a valid key shape, and this published one is the standard."""
        published = "AKIA" + "IOSFODNN7EXAMPLE"
        assert scan(scratch_repo, "tests/test_aws.py", f'KEY = "{published}"\n') == 0

    def test_a_named_secret_variable_is_a_finding(self, scratch_repo: Path) -> None:
        """The sodbreak-env-assignment rule covers a name the defaults miss."""
        line = "SODBREAK_JIRA_TOKEN=" + "s3cr3t-value-here"
        assert scan(scratch_repo, "config/local.sh", f"{line}\n") == 1

    def test_two_blank_exports_in_a_row_are_clean(self, scratch_repo: Path) -> None:
        """The false positive the wide spacing class caused.

        ``.envrc.example`` is a column of blank exports. The rule used a whitespace class
        that matches a newline, so the gap after the equals sign crossed the blank
        assignment and the value class matched the start of the next line. A path allowlist
        hid it for the example file itself, and the same two lines in a documentation page
        failed the commit.

        The name and the equals sign join at run time, for the reason :data:`FAKE_KEY_ID`
        states. gitleaks scans this file too, and the joined form is a real finding here.
        """
        names = ["SODBREAK_GITHUB_TOKEN", "SODBREAK_BITBUCKET_TOKEN"]
        text = "".join(f"export {name}" + "=\n" for name in names)
        assert scan(scratch_repo, "docs/guide.md", text) == 0

    def test_a_value_after_a_tab_is_still_a_finding(self, scratch_repo: Path) -> None:
        """The narrower spacing class must still reach a value a tab pushed away."""
        line = "SODBREAK_WEB_SECRET_KEY\t=\t" + "s3cr3t-value-here"
        assert scan(scratch_repo, "config/local.sh", f"{line}\n") == 1

    def test_a_provider_key_is_a_finding(self, scratch_repo: Path) -> None:
        """The sodbreak-provider-key rule covers the four model providers."""
        line = "ANTHROPIC_API_KEY=" + "sk-ant-not-telling-you"
        assert scan(scratch_repo, "config/local.sh", f"{line}\n") == 1

    def test_a_low_entropy_key_passes_and_that_is_expected(self, scratch_repo: Path) -> None:
        """Documents the trap rather than the control.

        The default rule carries an entropy floor. A key of 16 repeated characters scores 0,
        so it passes. A person writing the negative test by hand reaches for exactly that
        string, reads the clean scan, and concludes the hook is broken. It is not. The test
        key is.
        """
        toothless = "AKIA" + "Q" * 16
        assert scan(scratch_repo, "app/client.py", f"key_id = {toothless}\n") == 0

    def test_compiled_bytecode_is_allowed(self, scratch_repo: Path) -> None:
        """This file holds fake keys, and Python compiles it into bytecode.

        The word allowlist exempts a key that names itself fake. A ``.pyc`` holds the key
        bytes without the surrounding words, so ``gitleaks dir`` found three leaks in
        ``tests/__pycache__`` after every test run and ``make secrets`` failed on a clean
        tree. ``.gitignore`` covers ``__pycache__/``, so no bytecode reaches a commit.
        """
        path = "tests/__pycache__/test_thing.cpython-314.pyc"
        assert scan(scratch_repo, path, f"key_id = {FAKE_KEY_ID}\n") == 0

    def test_the_same_key_in_the_source_file_is_still_a_finding(self, scratch_repo: Path) -> None:
        """The bytecode entry is a path rule, so it must not reach the source tree."""
        assert scan(scratch_repo, "tests/test_thing.py", f"key_id = {FAKE_KEY_ID}\n") == 1


class TestTheWorkingTreeSplit:
    """Hold the two configuration files apart.

    `make secrets` runs two passes and they read two files. `gitleaks git` reads
    `.gitleaks.toml`. `gitleaks dir` reads `.gitleaks.dir.toml`, which extends the base file
    and exempts `.envrc`.

    The split exists because one file cannot serve both. `.envrc` holds the real credentials,
    `.gitignore` covers it, and gitleaks offers no flag that skips a git ignored path. So the
    working tree pass reported nine findings on a clean tree and `make secrets` exited 1 every
    time. A check that always fails teaches a person to stop reading it.

    An allowlist in the base file would fix that and reach the pre-commit hook as well. The
    hook runs `gitleaks protect --staged`, which is the one check that catches
    `git add -f .envrc`. That command is the only way `.envrc` reaches a commit.

    So this class asserts the split in both directions. Moving the allowlist into the base file
    would look like tidying, and it would remove the check quietly.
    """

    @pytest.fixture
    def dir_config(self) -> dict:
        """Parse the working tree configuration.

        :returns: The parsed TOML document.
        """
        return tomllib.loads(DIR_CONFIG_PATH.read_text(encoding="utf-8"))

    @pytest.fixture
    def makefile(self) -> str:
        """Read the Makefile.

        :returns: The whole text.
        """
        return (REPO_ROOT / "Makefile").read_text(encoding="utf-8")

    def test_the_working_tree_config_extends_the_base(self, dir_config: dict) -> None:
        """A standalone file would carry none of the custom rules.

        The three sodbreak rules and the `var/` exemption all live in the base file. A copy
        here would drift, and the drift would read as a clean working tree.
        """
        assert dir_config["extend"]["path"] == ".gitleaks.toml"

    def test_the_base_config_never_exempts_the_env_file(self, allowlists: list[dict]) -> None:
        """This is the assertion the whole class exists for.

        An entry for `.envrc` in the base file reaches `gitleaks protect --staged`, which backs
        the pre-commit hook. The hook is what stops a forced `git add -f .envrc`.
        """
        for entry in allowlists:
            for path in entry.get("paths", []):
                assert "envrc" not in path or "example" in path, (
                    f"the base config exempts {path!r}. Only `.envrc.example` may appear "
                    "here. Put an `.envrc` exemption in .gitleaks.dir.toml, because the "
                    "pre-commit hook reads this file"
                )

    def test_the_working_tree_config_exempts_the_env_file(self, dir_config: dict) -> None:
        """Without it `make secrets` exits 1 on every clean tree."""
        paths = [path for entry in dir_config["allowlists"] for path in entry.get("paths", [])]
        assert paths == [r"^\.envrc$"], (
            "this file holds the one exemption that must not reach the hook. Add anything "
            "else to .gitleaks.toml"
        )

    def test_the_history_pass_reads_the_base_config(self, makefile: str) -> None:
        """A commit is the thing that matters, so that pass takes no exemption."""
        assert "gitleaks git --config .gitleaks.toml" in makefile

    def test_the_working_tree_pass_reads_the_other_config(self, makefile: str) -> None:
        """The two passes must not share a file, or the split does nothing."""
        assert "gitleaks dir --config .gitleaks.dir.toml" in makefile

    def test_the_hook_reads_the_base_config(self) -> None:
        """The hook is the last check before a secret reaches the history.

        A hook pointed at the working tree config would accept `git add -f .envrc` and the
        credentials would land in a commit. Nothing removes them from the history after that.
        """
        hooks = (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
        assert "gitleaks protect --staged --config .gitleaks.toml" in hooks


@requires_gitleaks
@pytest.mark.slow
class TestTheEnvFileExemption:
    """Run the binary to prove the split does what the file says.

    A static read of both files cannot show that gitleaks merges an extended allowlist, and it
    cannot show that the anchor holds. These three cases do.
    """

    @pytest.fixture
    def repo_with_configs(self, scratch_repo: Path) -> Path:
        """Copy both configuration files into the scratch repository.

        gitleaks resolves ``extend.path`` against the current directory rather than against the
        file that holds it. So a run from anywhere but the repository root reports `failed to
        load extended config`. Copying both files makes the scratch repository a valid root.

        :param scratch_repo: The empty git repository.
        :returns: The repository root, now holding both configuration files.
        """
        for source in (CONFIG_PATH, DIR_CONFIG_PATH):
            (scratch_repo / source.name).write_text(
                source.read_text(encoding="utf-8"), encoding="utf-8"
            )
        return scratch_repo

    def test_the_hook_still_blocks_a_forced_add(self, repo_with_configs: Path) -> None:
        """The check the exemption had to keep.

        `.gitignore` covers `.envrc`, so reaching a commit needs `git add -f`. This asserts
        that the base config still calls that a finding.
        """
        target = repo_with_configs / ".envrc"
        target.write_text(f"export AWS_ACCESS_KEY_ID={FAKE_KEY_ID}\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", "-f", ".envrc"], cwd=repo_with_configs, check=True, capture_output=True
        )
        assert run_gitleaks(["protect", "--staged"], cwd=repo_with_configs) == 1

    def test_the_working_tree_pass_lets_it_through(self, repo_with_configs: Path) -> None:
        """The exemption itself, and proof that gitleaks merges an extended allowlist."""
        target = repo_with_configs / ".envrc"
        target.write_text(f"export AWS_ACCESS_KEY_ID={FAKE_KEY_ID}\n", encoding="utf-8")
        verdict = run_gitleaks(
            ["dir", ".envrc"], cwd=repo_with_configs, config=".gitleaks.dir.toml"
        )
        assert verdict == 0

    def test_the_exemption_covers_one_path_alone(self, repo_with_configs: Path) -> None:
        """The pattern is anchored, so a nested file of the same name stays a finding.

        The worker clones a target repository under `var/`, and that repository may carry its
        own `.envrc`. The `var/` entry in the base config already exempts that path, so this
        uses another directory to test the anchor rather than the directory.
        """
        target = repo_with_configs / "deploy" / ".envrc"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"export AWS_ACCESS_KEY_ID={FAKE_KEY_ID}\n", encoding="utf-8")
        verdict = run_gitleaks(
            ["dir", "deploy/.envrc"], cwd=repo_with_configs, config=".gitleaks.dir.toml"
        )
        assert verdict == 1
