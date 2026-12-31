"""Tests for the ``sodbreak worker`` command.

The worker is the unattended half of the platform, so the tests here cover the bounds
rather than the loop. :mod:`tests.test_worker` covers the loop itself.

Five properties carry the weight.

1. **A missing Jira site refuses rather than polls nothing.** A worker with no queue would
   otherwise sit in a sleep loop and look healthy.
2. **The stop flags reach the loop.** ``--max-cycles``, ``--max-polls``, and ``--once`` are
   what keep a first run bounded, so each one must arrive at :meth:`Worker.run`.
3. **The worker refuses an approval request.** Nobody watches an unattended worker, so a
   deferred question would stall the issue until a lease lapsed.
4. **A failed cycle is an exit code.** A scheduled job reads it.
5. **An absent sandbox image stops the worker at boot.** Act is the third stage, so a worker
   that starts anyway pays for Improve and Plan to learn what one read answers.

The bounded run tests replace :func:`sodbreak.cli.worker_cmd._worker` with a fake. The real
builder needs a Jira site, a forge token, and a git mirror, and none of those teach anything
about the flag wiring. :class:`TestBuildingTheWorker` covers the real builder on its own.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from sodbreak.act import (
    ACTOR_ROLE,
    DryRunExecutor,
    HarnessExecutor,
    SandboxUnavailableError,
)
from sodbreak.cli import main, worker_cmd
from sodbreak.cli.common import EXIT_OK, EXIT_POLICY, EXIT_USAGE, settings_from_args
from sodbreak.forges import ForgeError
from sodbreak.jira.client import JiraAuthError
from sodbreak.models.cycle import CycleStatus
from sodbreak.storage.memory import MemoryBlobStore, MemoryRecordStore
from sodbreak.targets.registry import load_registry
from sodbreak.worker import WorkerReport, WorkerStop
from test_targets_loader import write_target
from test_worker import make_result

if TYPE_CHECKING:
    from sodbreak.config import Settings

#: The target id the library fixture writes.
TARGET_ID = "demo-target"

#: A Jira site the tests name but never reach. No test opens a socket.
JIRA_URL = "https://example.atlassian.net"


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    """Run the worker command and return what it printed.

    :param capsys: The pytest output capture.
    :param argv: The arguments after ``worker``.
    :returns: The exit code, the standard output text, and the standard error text.
    """
    code = main.main(["worker", *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def namespace(*argv: str) -> Any:
    """Parse arguments into the namespace a helper function reads.

    :param argv: The arguments after ``worker``.
    :returns: The parsed namespace.
    """
    return worker_cmd.get_argparse().parse_args(list(argv))


def resolved(*argv: str) -> tuple[Any, Settings]:
    """Parse arguments and resolve the settings beside them.

    :param argv: The arguments after ``worker``.
    :returns: The namespace and the resolved settings.
    """
    args = namespace(*argv)
    return args, settings_from_args(args)


class FakeWorker:
    """Stand in for the worker, and record the bounds the command passed.

    ``poll_seconds`` is a plain attribute because the command assigns to it when
    ``--poll-seconds`` is present.
    """

    def __init__(self, report: WorkerReport | None = None) -> None:
        """Hold the report the loop will return.

        :param report: What :meth:`run` answers with.
        """
        self.report = report if report is not None else WorkerReport(stop=WorkerStop.IDLE)
        self.poll_seconds = 30.0
        self.calls: list[dict[str, Any]] = []

    async def run(
        self,
        *,
        max_cycles: int = 0,
        max_polls: int = 0,
        stop_when_idle: bool = False,
        jql: str | None = None,
    ) -> WorkerReport:
        """Record the bounds and answer with the canned report.

        :param max_cycles: The cycle ceiling.
        :param max_polls: The poll ceiling.
        :param stop_when_idle: Stop on the first empty poll.
        :param jql: The query to poll.
        :returns: The report.
        """
        self.calls.append(
            {
                "max_cycles": max_cycles,
                "max_polls": max_polls,
                "stop_when_idle": stop_when_idle,
                "jql": jql,
            }
        )
        return self.report


@pytest.fixture
def jira_site(monkeypatch: pytest.MonkeyPatch, no_config_file: Path) -> Path:
    """Name a Jira site and a credential, so the command gets past its first refusal.

    No test reaches the site. The value is a placeholder, and the token is not a real one.

    :param monkeypatch: The pytest patcher.
    :param no_config_file: The temporary working directory, holding no configuration.
    :returns: The working directory.
    """
    monkeypatch.setenv("SODBREAK_JIRA_URL", JIRA_URL)
    monkeypatch.setenv("SODBREAK_JIRA_PROJECT_KEY", "SOD")
    monkeypatch.setenv("SODBREAK_JIRA_EPIC", "SOD-1")
    monkeypatch.setenv("SODBREAK_JIRA_USER", "bot@example.com")
    monkeypatch.setenv("SODBREAK_JIRA_TOKEN", "not-a-real-token")
    # A project that can poll Jira has to name its repository, or the catalog refuses to
    # seed it. See the uniqueness rules in :mod:`sodbreak.projects.catalog`.
    monkeypatch.setenv("SODBREAK_FORGE_ORG", "acme")
    monkeypatch.setenv("SODBREAK_FORGE_REPO", "widgets")
    return no_config_file


@pytest.fixture
def library(jira_site: Path) -> Path:
    """Write a one target library.

    :param jira_site: The working directory, with a named Jira site.
    :returns: The directory holding the target file.
    """
    root = jira_site / "library"
    root.mkdir()
    write_target(root, TARGET_ID, maturity=1)
    return root


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> tuple[MemoryRecordStore, MemoryBlobStore]:
    """Replace the store factories with two memory stores.

    The default backend is DynamoDB, and the worker builds its stores at setup. So a test
    that reaches the real builder needs these patched.

    :param monkeypatch: The pytest patcher.
    :returns: The record store and the blob store.
    """
    records = MemoryRecordStore()
    blobs = MemoryBlobStore()
    monkeypatch.setattr(worker_cmd, "record_store", lambda _: records)
    monkeypatch.setattr(worker_cmd, "blob_store", lambda _: blobs)
    return records, blobs


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeWorker:
    """Replace the worker builder with one that records its bounds.

    :param monkeypatch: The pytest patcher.
    :returns: The fake the command will run.
    """
    worker = FakeWorker()
    monkeypatch.setattr(worker_cmd, "_worker", lambda *_args, **_kwargs: worker)
    return worker


class TestTheArgparseContract:
    """The contract `sphinx-argparse` relies on. See ``tests/test_cli.py`` for the rest."""

    def test_the_program_name_is_configurable(self) -> None:
        assert worker_cmd.get_argparse(prog="other").prog == "other"

    def test_the_cycle_ceiling_defaults_to_none(self) -> None:
        """``None`` means the configured ``worker.max_cycles`` value decides."""
        assert namespace().max_cycles is None

    def test_the_other_bounds_default_to_off(self) -> None:
        args = namespace()
        assert args.max_polls == 0
        assert args.once is False
        assert args.poll_seconds is None

    def test_the_owner_defaults_to_empty(self) -> None:
        """An empty owner derives one from the host name and the process id."""
        assert namespace().owner == ""

    def test_an_unknown_executor_is_rejected_at_parse_time(self) -> None:
        with pytest.raises(SystemExit):
            namespace("--executor", "magic")

    def test_a_word_for_a_bound_is_rejected_at_parse_time(self) -> None:
        with pytest.raises(SystemExit):
            namespace("--max-cycles", "many")


class TestTheRefusals:
    """A configuration problem must exit 2 before the loop starts."""

    def test_no_jira_site_is_refused(
        self,
        no_config_file: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A worker with no queue would otherwise sleep in a loop and look healthy.

        The TOML names no Jira site, so the project it seeds cannot run, and the catalog
        holds nothing else. That is the first refusal, ahead of the sandbox check, because
        it needs no image to find out.
        """
        code, _, err = run(capsys, "--once")
        assert code == EXIT_USAGE
        assert "needs a Jira site" in err
        assert "sandbox" not in err

    def test_the_refusal_names_the_one_cycle_command(
        self,
        no_config_file: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A local run wants ``sodbreak cycle run``, so the message says so."""
        _, _, err = run(capsys, "--once")
        assert "sodbreak cycle run" in err

    def test_a_pinned_project_that_does_not_exist_is_refused(
        self,
        jira_site: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """``--project`` names a project, and a typo must not fall back to serving everything."""
        code, _, err = run(capsys, "--once", "--project", "no-such-project")
        assert code == EXIT_USAGE
        assert "no project 'no-such-project' exists" in err

    def test_a_disabled_project_is_refused_by_name(
        self,
        jira_site: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from sodbreak.projects.catalog import ProjectCatalog

        records, _ = stores
        settings = settings_from_args(namespace())
        catalog = ProjectCatalog(records=records, settings=settings)
        catalog.seed_from_settings()
        catalog.set_enabled(settings.project.id, False, by="test")
        code, _, err = run(capsys, "--once", "--project", settings.project.id)
        assert code == EXIT_USAGE
        assert "is disabled" in err

    def test_a_bad_library_names_the_file(
        self, jira_site: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        broken = jira_site / "broken"
        broken.mkdir()
        (broken / "bad.md").write_text("---\nid: bad\n---\nNo rubric.\n", encoding="utf-8")
        code, _, err = run(capsys, "--once", "--library", str(broken))
        assert code == EXIT_USAGE
        assert "target library error" in err

    def test_a_setup_failure_names_the_problem(
        self,
        library: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A missing forge token lands here, and the message must not be a traceback."""

        def explode(*_args: Any, **_kwargs: Any) -> None:
            raise ForgeError("forge.token is empty")

        monkeypatch.setattr(worker_cmd, "_worker", explode)
        code, _, err = run(capsys, "--once", "--library", str(library))
        assert code == EXIT_USAGE
        assert "worker setup error" in err
        assert "forge.token is empty" in err

    def test_a_refused_poll_prints_one_line(
        self,
        library: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Setup reaches nothing, so a wrong Jira credential fails on the first poll.

        That is a configuration problem rather than a crash. It printed a bare traceback and
        exited 1, which named ``requests`` rather than the setting.
        """

        class RefusingWorker(FakeWorker):
            """A worker whose first poll gets a 401."""

            async def run(self, **_kwargs: Any) -> WorkerReport:
                """Fail the way a wrong credential fails.

                :param _kwargs: The bounds. This never reads them.
                :raises JiraAuthError: Always.
                """
                raise JiraAuthError("A Jira search failed with HTTP 401. Set jira.cloud = true")

        monkeypatch.setattr(worker_cmd, "_worker", lambda *_a, **_k: RefusingWorker())
        code, _, err = run(capsys, "--once", "--library", str(library))
        assert code == EXIT_USAGE
        assert "worker error" in err
        assert "jira.cloud = true" in err
        assert "Traceback" not in err


class TestTheBounds:
    """Each stop flag must reach the loop, because each one is how a first run ends."""

    def test_the_configured_ceiling_applies_without_the_flag(
        self,
        library: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        fake: FakeWorker,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("SODBREAK_WORKER_MAX_CYCLES", "4")
        code, _, _ = run(capsys, "--library", str(library))
        assert code == EXIT_OK
        assert fake.calls[0]["max_cycles"] == 4

    def test_the_flag_beats_the_configured_ceiling(
        self,
        library: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        fake: FakeWorker,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("SODBREAK_WORKER_MAX_CYCLES", "4")
        run(capsys, "--library", str(library), "--max-cycles", "1")
        assert fake.calls[0]["max_cycles"] == 1

    def test_a_zero_flag_lifts_the_configured_ceiling(
        self,
        library: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        fake: FakeWorker,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """``0`` means no limit, and it must not read as "flag absent"."""
        monkeypatch.setenv("SODBREAK_WORKER_MAX_CYCLES", "4")
        run(capsys, "--library", str(library), "--max-cycles", "0")
        assert fake.calls[0]["max_cycles"] == 0

    def test_the_poll_ceiling_reaches_the_loop(
        self,
        library: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        fake: FakeWorker,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        run(capsys, "--library", str(library), "--max-polls", "2")
        assert fake.calls[0]["max_polls"] == 2

    def test_the_once_flag_stops_on_the_first_empty_poll(
        self,
        library: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        fake: FakeWorker,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        run(capsys, "--library", str(library), "--once")
        assert fake.calls[0]["stop_when_idle"] is True

    def test_the_jql_flag_reaches_the_loop(
        self,
        library: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        fake: FakeWorker,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        run(capsys, "--library", str(library), "--once", "--jql", "project = OTHER")
        assert fake.calls[0]["jql"] == "project = OTHER"

    def test_no_jql_flag_leaves_the_configured_query(
        self,
        library: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        fake: FakeWorker,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """``None`` means the queue reads ``jira.jql``, so the default stays in one place."""
        run(capsys, "--library", str(library), "--once")
        assert fake.calls[0]["jql"] is None

    def test_the_poll_interval_flag_overrides_the_worker(
        self,
        library: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        fake: FakeWorker,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        run(capsys, "--library", str(library), "--once", "--poll-seconds", "0.5")
        assert fake.poll_seconds == pytest.approx(0.5)

    def test_no_poll_interval_flag_leaves_the_worker_alone(
        self,
        library: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        fake: FakeWorker,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        run(capsys, "--library", str(library), "--once")
        assert fake.poll_seconds == pytest.approx(30.0)


class TestTheReportOutput:
    """What an operator reads after a run, and what a scheduled job exits on."""

    def _report(
        self,
        library: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        report: WorkerReport,
    ) -> tuple[int, str]:
        """Run the command over a worker that answers with one report.

        :param library: The one target library.
        :param monkeypatch: The pytest patcher.
        :param capsys: The pytest output capture.
        :param report: What the loop returns.
        :returns: The exit code and the standard output text.
        """
        worker = FakeWorker(report)
        monkeypatch.setattr(worker_cmd, "_worker", lambda *_args, **_kwargs: worker)
        code, out, _ = run(capsys, "--library", str(library), "--once")
        return code, out

    def test_an_empty_run_reports_zero_and_succeeds(
        self,
        library: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        code, out = self._report(library, monkeypatch, capsys, WorkerReport(polls=1, idle_polls=1))
        assert code == EXIT_OK
        assert "stopped on idle" in out
        assert "cycles     0" in out

    def test_a_finished_cycle_reaches_the_table(
        self,
        library: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        report = WorkerReport(cycles=[make_result(cycle_id="cy-1")], polls=2)
        code, out = self._report(library, monkeypatch, capsys, report)
        assert code == EXIT_OK
        assert "done       1" in out
        assert "cy-1" in out
        assert "SOD-1" in out

    def test_the_spend_is_reported(
        self,
        library: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A worker runs unwatched, so the cost is the first thing an operator asks for."""
        report = WorkerReport(cycles=[make_result(cycle_id="cy-1", usd=0.5)])
        _, out = self._report(library, monkeypatch, capsys, report)
        assert "spend      0.5000 usd" in out

    def test_a_failed_cycle_exits_on_policy(
        self,
        library: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        report = WorkerReport(cycles=[make_result(status=CycleStatus.FAILED)])
        code, out = self._report(library, monkeypatch, capsys, report)
        assert code == EXIT_POLICY
        assert "failed     1" in out

    def test_a_blocked_cycle_still_succeeds(
        self,
        library: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A blocked cycle waits on a person. That is the loop working, not a failure."""
        report = WorkerReport(cycles=[make_result(status=CycleStatus.BLOCKED)])
        code, out = self._report(library, monkeypatch, capsys, report)
        assert code == EXIT_OK
        assert "blocked    1" in out

    def test_an_interrupt_says_the_counts_are_partial(
        self,
        library: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        report = WorkerReport(cycles=[make_result()], stop=WorkerStop.INTERRUPT)
        _, out = self._report(library, monkeypatch, capsys, report)
        assert "partial run" in out


class TestTheRegistryChoice:
    """``--models test`` must answer every role a cycle asks for, not only the councils."""

    def test_the_test_registry_covers_the_actor_role(self, no_config_file: Path) -> None:
        args, settings = resolved("--models", "test")
        assert worker_cmd._registry(args, settings).model_for(ACTOR_ROLE) is not None

    def test_the_test_registry_covers_every_configured_council_role(
        self, no_config_file: Path
    ) -> None:
        args, settings = resolved("--models", "test")
        registry = worker_cmd._registry(args, settings)
        for name in settings.council:
            for role in settings.council_shape(name).roles():
                assert registry.model_for(role) is not None


class TestTheExecutorChoice:
    """The worker refuses an approval request. Nobody is watching it."""

    def test_auto_with_a_dry_run_calls_no_model(
        self,
        no_config_file: Path,
        reachable_providers: None,
    ) -> None:
        """A dry run still runs the councils, so it needs the credentials the gate wants.

        :param no_config_file: The fixture that points the loader at no file.
        :param reachable_providers: The fixture that satisfies the credential gate.
        """
        args, settings = resolved("--dry-run")
        registry = worker_cmd._registry(args, settings)
        executor = worker_cmd._executor(
            args, settings, registry, MemoryRecordStore(), MemoryBlobStore(), test_models=False
        )
        assert isinstance(executor, DryRunExecutor)

    def test_none_skips_the_stage(self, no_config_file: Path) -> None:
        args, settings = resolved("--executor", "none", "--models", "test")
        registry = worker_cmd._registry(args, settings)
        assert (
            worker_cmd._executor(
                args, settings, registry, MemoryRecordStore(), MemoryBlobStore(), test_models=True
            )
            is None
        )

    def test_the_harness_refuses_an_unanswered_request(self, no_config_file: Path) -> None:
        """A deferred question would stall the issue until the lease lapsed."""
        args, settings = resolved("--executor", "harness", "--models", "test")
        registry = worker_cmd._registry(args, settings)
        executor = worker_cmd._executor(
            args, settings, registry, MemoryRecordStore(), MemoryBlobStore(), test_models=True
        )
        assert isinstance(executor, HarnessExecutor)
        assert executor.deny_unanswered is True


class TestTheSandboxCheck:
    """An absent sandbox image must stop the worker at boot, not on the third stage.

    Act is the third stage. A cycle that reaches it has already paid for Improve and Plan,
    so a worker that starts anyway spends money to learn what one read answers.

    No test here reaches a docker daemon. :func:`sodbreak.act.sandbox.sandbox_problem` gets
    replaced, because what the worker does with the answer is the part under test.
    """

    @pytest.fixture
    def asked(self, monkeypatch: pytest.MonkeyPatch) -> list[Settings]:
        """Record every settings object the check read, and find no problem.

        :param monkeypatch: The pytest patcher.
        :returns: One entry per call.
        """
        seen: list[Settings] = []

        def record(settings: Settings) -> None:
            """Record one call and answer that the image is present.

            :param settings: The resolved settings.
            :returns: ``None``, which means no problem.
            """
            seen.append(settings)
            return None

        monkeypatch.setattr(worker_cmd, "sandbox_problem", record)
        return seen

    @pytest.fixture
    def absent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Answer that the sandbox image is not on this host.

        :param monkeypatch: The pytest patcher.
        """
        monkeypatch.setattr(
            worker_cmd,
            "sandbox_problem",
            lambda _: "the Act sandbox image is not on this host. Run `make sandbox-build`",
        )

    def test_the_harness_choice_reads_the_image(
        self, no_config_file: Path, asked: list[Settings]
    ) -> None:
        args, settings = resolved("--executor", "harness")
        worker_cmd._refuse_absent_sandbox(args, settings, test_models=False)
        assert asked == [settings]

    def test_an_absent_image_refuses_the_build(self, no_config_file: Path, absent: None) -> None:
        args, settings = resolved("--executor", "harness")
        with pytest.raises(SandboxUnavailableError, match="make sandbox-build"):
            worker_cmd._refuse_absent_sandbox(args, settings, test_models=False)

    def test_the_flag_starts_anyway(self, no_config_file: Path, absent: None) -> None:
        """An operator who knows better must be able to start, so the check is not a wall."""
        args, settings = resolved("--executor", "harness", "--skip-sandbox-check")
        worker_cmd._refuse_absent_sandbox(args, settings, test_models=False)

    def test_the_flag_defaults_to_off(self, no_config_file: Path) -> None:
        """A check nobody enables is a check nobody gets."""
        assert namespace().skip_sandbox_check is False

    def test_a_dry_run_reads_no_image(self, no_config_file: Path, asked: list[Settings]) -> None:
        """A dry run writes a note and starts no container."""
        args, settings = resolved("--dry-run")
        worker_cmd._refuse_absent_sandbox(args, settings, test_models=False)
        assert asked == []

    def test_test_models_read_no_image(self, no_config_file: Path, asked: list[Settings]) -> None:
        args, settings = resolved("--models", "test")
        worker_cmd._refuse_absent_sandbox(args, settings, test_models=True)
        assert asked == []

    def test_no_act_stage_reads_no_image(self, no_config_file: Path, asked: list[Settings]) -> None:
        """No image is needed to run no Act stage."""
        args, settings = resolved("--executor", "none")
        worker_cmd._refuse_absent_sandbox(args, settings, test_models=False)
        assert asked == []

    def test_the_command_prints_one_line_and_exits_two(
        self,
        library: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        absent: None,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """This is a configuration problem, so it reads like every other setup refusal."""
        code, _, err = run(capsys, "--once", "--library", str(library))
        assert code == EXIT_USAGE
        assert "worker setup error" in err
        assert "make sandbox-build" in err
        assert "Traceback" not in err

    def test_the_check_runs_before_the_queue(
        self,
        library: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        absent: None,
        fake: FakeWorker,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A faked builder skips the check, which proves the check lives in the builder.

        The real builder reaches Jira, a forge, and a git mirror. The check sits ahead of
        all three on purpose, so an operator learns about the image without a credential.
        """
        code, _, _ = run(capsys, "--once", "--library", str(library))
        assert code == EXIT_OK
        assert len(fake.calls) == 1


class TestTheResolvedExecutor:
    """What the Act stage will run, read once so the check and the builder agree."""

    def test_auto_resolves_to_the_harness(self, no_config_file: Path) -> None:
        assert worker_cmd._executor_choice(namespace(), test_models=False) == "harness"

    def test_a_dry_run_resolves_to_the_dry_run_executor(self, no_config_file: Path) -> None:
        assert worker_cmd._executor_choice(namespace("--dry-run"), test_models=False) == "dry-run"

    def test_test_models_resolve_to_the_dry_run_executor(self, no_config_file: Path) -> None:
        """A test model answers with no key, so a sandbox would cost a start for nothing."""
        args = namespace("--models", "test")
        assert worker_cmd._executor_choice(args, test_models=True) == "dry-run"

    def test_an_explicit_choice_beats_the_other_flags(self, no_config_file: Path) -> None:
        """``--executor harness --dry-run`` runs the agent and pushes nothing."""
        args = namespace("--executor", "harness", "--dry-run")
        assert worker_cmd._executor_choice(args, test_models=True) == "harness"

    def test_none_stays_none(self, no_config_file: Path) -> None:
        assert worker_cmd._executor_choice(namespace("--executor", "none"), test_models=False) == (
            "none"
        )


class TestBuildingTheWorker:
    """The real builder, over a named Jira site that no test reaches.

    The builder returns the fleet, and the fleet holds one project worker per project the
    catalog can serve. The TOML seeds the one project here, so the fleet holds one member.
    """

    @pytest.fixture
    def fleet(
        self,
        library: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
    ) -> Any:
        """Build the fleet the way a dry run would.

        :param library: The one target library.
        :param stores: The patched stores.
        :returns: The fleet.
        """
        records, _ = stores
        args, settings = resolved(
            "--once",
            "--library",
            str(library),
            "--dry-run",
            "--no-git",
            "--models",
            "test",
            "--owner",
            "worker-7",
        )
        return worker_cmd._worker(
            args,
            settings,
            records,
            load_registry(library),
            test_models=True,
        )

    @pytest.fixture
    def built(self, fleet: Any) -> Any:
        """Return the one project worker the fleet built.

        :param fleet: The fleet.
        :returns: The project worker.
        """
        assert fleet.project_ids == ["sodbreak"]
        return fleet.members["sodbreak"]

    def test_the_toml_seeds_the_project_the_fleet_serves(
        self, fleet: Any, stores: tuple[MemoryRecordStore, MemoryBlobStore]
    ) -> None:
        """A fresh store holds no project, so the worker writes the TOML one before polling."""
        from sodbreak.projects.catalog import ProjectCatalog

        records, _ = stores
        catalog = ProjectCatalog(records=records, settings=settings_from_args(namespace()))
        assert [config.id for config in catalog.list()] == ["sodbreak"]
        assert catalog.require("sodbreak").created_by == "worker"

    def test_the_owner_flag_reaches_the_fleet_and_the_lease(self, fleet: Any, built: Any) -> None:
        """The lease records the owner, so two workers never claim one issue."""
        assert fleet.owner == "worker-7"
        assert built.queue.owner == "worker-7"

    def test_a_dry_run_opens_no_pull_request(self, built: Any) -> None:
        assert built.dry_run is True
        assert built.engine.forge is None

    def test_no_git_creates_no_worktree(self, built: Any) -> None:
        assert built.engine.git is None

    def test_the_poll_interval_comes_from_the_settings(self, fleet: Any, built: Any) -> None:
        assert fleet.poll_seconds == pytest.approx(30.0)
        assert built.poll_seconds == pytest.approx(30.0)

    def test_the_lease_renews_while_a_cycle_runs(self, built: Any) -> None:
        """An Act run outlives one lease period, so a worker that never renews loses it."""
        assert built.heartbeat_seconds > 0.0

    def test_the_member_writes_no_heartbeat_of_its_own(self, fleet: Any, built: Any) -> None:
        """One process is one heartbeat, so the fleet writes it and the member stays quiet."""
        assert built.pulse_seconds == 0.0
        assert fleet.pulse_seconds > 0.0

    def test_the_question_channel_is_wired(self, built: Any) -> None:
        """A question needs a Jira comment, because the worker has no other way to ask."""
        assert built.engine.feedback is not None

    def test_the_member_runs_under_the_project_settings(self, built: Any) -> None:
        """The engine reads the settings the catalog derived, not the process ones."""
        assert built.project_id == "sodbreak"
        assert built.engine.settings.project.id == "sodbreak"

    def test_a_pinned_project_narrows_the_fleet(
        self,
        library: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
    ) -> None:
        """``--project`` serves that project alone, and a second one stays out."""
        from sodbreak.models.project import ProjectConfig
        from sodbreak.projects.catalog import ProjectCatalog

        records, _ = stores
        args, settings = resolved(
            "--once",
            "--library",
            str(library),
            "--dry-run",
            "--no-git",
            "--models",
            "test",
            "--project",
            "other",
        )
        catalog = ProjectCatalog(records=records, settings=settings)
        catalog.create(
            ProjectConfig(
                id="other",
                jira={"url": JIRA_URL, "project_key": "OTH", "epic": "OTH-1"},
                forge={"org": "acme", "repo": "other"},
            ),
            by="test",
        )
        fleet = worker_cmd._worker(
            args, settings, records, load_registry(library), test_models=True
        )
        assert fleet.project_ids == ["other"]
        assert fleet.members["other"].engine.settings.jira.project_key == "OTH"


class TestTheUnitFlags:
    """One unit flag pins the worker to one named piece of work."""

    def test_an_issue_flag_names_an_issue_unit(self) -> None:
        from sodbreak.worker import UnitKind

        unit = worker_cmd._unit(namespace("--project", "alpha", "--issue", "SOD-412"))
        assert unit is not None
        assert unit.kind is UnitKind.ISSUE
        assert unit.id == "SOD-412"
        assert unit.label() == "issue:SOD-412"

    def test_each_kind_has_a_flag(self) -> None:
        from sodbreak.worker import UnitKind

        for flags, kind, value in (
            (("--ask", "c-1"), UnitKind.ASK, "c-1"),
            (("--score", "ALL"), UnitKind.SCORE, "ALL"),
            (("--groom",), UnitKind.GROOM, "groom"),
        ):
            unit = worker_cmd._unit(namespace("--project", "alpha", *flags))
            assert unit is not None
            assert (unit.kind, unit.id) == (kind, value)

    def test_no_flag_means_the_polling_loop(self) -> None:
        assert worker_cmd._unit(namespace()) is None

    def test_a_unit_needs_a_project(self) -> None:
        from sodbreak.projects.catalog import ProjectError

        with pytest.raises(ProjectError, match="--project"):
            worker_cmd._unit(namespace("--issue", "SOD-412"))

    def test_two_units_are_refused(self) -> None:
        from sodbreak.projects.catalog import ProjectError

        with pytest.raises(ProjectError, match="one unit"):
            worker_cmd._unit(namespace("--project", "alpha", "--issue", "SOD-1", "--groom"))

    def test_ephemeral_alone_is_refused(self) -> None:
        from sodbreak.projects.catalog import ProjectError

        with pytest.raises(ProjectError, match="--ephemeral"):
            worker_cmd._unit(namespace("--ephemeral"))
