"""Tests for the sandbox image check that runs before a worker claims any work.

No test here reaches a docker daemon. Both ``shutil.which`` and ``subprocess.run`` get
replaced, so the suite needs no daemon and answers the same way on every host.

Four properties carry the weight.

1. **The check reads and never pulls.** ``docker image inspect`` asks the local daemon. A
   command that pulled would turn a boot check into a network call, and a rate limit would
   then stop a worker that had a perfectly good image.
2. **Only the docker mode runs it.** ``local`` starts no container, and ``kubernetes``
   pulls in the cluster, where a host daemon has no say.
3. **Each fault gets its own message.** An absent image, an absent command, a daemon that
   never answers, and a command that cannot run are four different repairs.
4. **The message names the repair.** The whole reason this check exists is that the
   harness failure quotes ``pull access denied`` and never says ``make sandbox-build``.
"""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING, Any

import pytest

from sodbreak.act import sandbox
from sodbreak.config import Sandbox, Settings

if TYPE_CHECKING:
    from collections.abc import Callable

#: An exit status ``docker image inspect`` returns for an image it cannot find.
ABSENT = 1


class FakeCompleted:
    """Stand in for the result ``subprocess.run`` returns.

    The check reads the return code alone, so this carries nothing else.
    """

    def __init__(self, returncode: int) -> None:
        """Hold the exit status.

        :param returncode: What the fake process exited with.
        """
        self.returncode = returncode
        self.stdout = ""
        self.stderr = ""


@pytest.fixture
def settings() -> Settings:
    """Build settings with the docker sandbox selected, which is the default.

    :returns: The default settings.
    """
    return Settings()


@pytest.fixture
def docker_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """Put a docker command on the PATH the check reads.

    :param monkeypatch: The pytest patcher.
    """
    monkeypatch.setattr(sandbox.shutil, "which", lambda _: "/usr/local/bin/docker")


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch, docker_found: None) -> list[dict[str, Any]]:
    """Record what the check asked the daemon, and answer that the image is present.

    :param monkeypatch: The pytest patcher.
    :param docker_found: The fixture that puts docker on the PATH.
    :returns: One entry per call, holding the argument list and the keywords.
    """
    recorded: list[dict[str, Any]] = []

    def record(args: list[str], **kwargs: Any) -> FakeCompleted:
        """Record one call and answer that the image is present.

        :param args: The command the check ran.
        :param kwargs: The options it passed.
        :returns: A fake completed process with a zero exit status.
        """
        recorded.append({"args": args, **kwargs})
        return FakeCompleted(0)

    monkeypatch.setattr(sandbox.subprocess, "run", record)
    return recorded


def answer(monkeypatch: pytest.MonkeyPatch, outcome: Callable[..., Any]) -> None:
    """Replace ``subprocess.run`` with something that answers one way.

    :param monkeypatch: The pytest patcher.
    :param outcome: What a call does. It may return a result or raise.
    """
    monkeypatch.setattr(sandbox.subprocess, "run", lambda *_a, **_k: outcome())


class TestTheModesThatSkipTheCheck:
    """A sandbox that starts no container on this host has nothing to read."""

    def test_the_local_sandbox_needs_no_image(self, settings: Settings) -> None:
        settings.act.sandbox = Sandbox.LOCAL
        assert sandbox.sandbox_problem(settings) is None

    def test_the_cluster_sandbox_pulls_elsewhere(self, settings: Settings) -> None:
        """``KubernetesSandbox`` pulls in the cluster, so a host daemon has no say."""
        settings.act.sandbox = Sandbox.KUBERNETES
        assert sandbox.sandbox_problem(settings) is None

    def test_a_skipped_mode_runs_no_command(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Reading the daemon for a mode that never uses it would be a wasted call."""

        def explode(*_args: Any, **_kwargs: Any) -> None:
            """Fail if anything runs a command.

            :param _args: Ignored.
            :param _kwargs: Ignored.
            :raises AssertionError: Always.
            """
            raise AssertionError("the check ran a command for a non-docker sandbox")

        monkeypatch.setattr(sandbox.subprocess, "run", explode)
        settings.act.sandbox = Sandbox.LOCAL
        assert sandbox.sandbox_problem(settings) is None


class TestWhatTheCheckAsksTheDaemon:
    """The command has to read local state and nothing else."""

    def test_it_inspects_the_configured_image(
        self, settings: Settings, calls: list[dict[str, Any]]
    ) -> None:
        sandbox.sandbox_problem(settings)
        assert calls[0]["args"] == ["docker", "image", "inspect", settings.act.container_image]

    def test_it_never_pulls(self, settings: Settings, calls: list[dict[str, Any]]) -> None:
        """A pull would turn a boot check into a network call, and a rate limit a refusal."""
        sandbox.sandbox_problem(settings)
        assert "pull" not in calls[0]["args"]

    def test_it_reads_one_image_once(self, settings: Settings, calls: list[dict[str, Any]]) -> None:
        """The check costs one call at boot. That is the whole budget it gets."""
        sandbox.sandbox_problem(settings)
        assert len(calls) == 1

    def test_it_bounds_the_wait(self, settings: Settings, calls: list[dict[str, Any]]) -> None:
        """A stopped Docker Desktop accepts a connection and never answers."""
        sandbox.sandbox_problem(settings)
        assert calls[0]["timeout"] == pytest.approx(sandbox.INSPECT_TIMEOUT)

    def test_it_reads_the_exit_status_itself(
        self, settings: Settings, calls: list[dict[str, Any]]
    ) -> None:
        """An absent image is the expected answer, so a raised exception would be wrong."""
        sandbox.sandbox_problem(settings)
        assert calls[0]["check"] is False

    def test_a_present_image_is_no_problem(
        self, settings: Settings, calls: list[dict[str, Any]]
    ) -> None:
        assert sandbox.sandbox_problem(settings) is None


class TestTheMessages:
    """Each fault has its own repair, so each one gets its own message."""

    def test_an_absent_image_names_the_make_target(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch, docker_found: None
    ) -> None:
        """This is the whole point. The harness failure never said ``make sandbox-build``."""
        answer(monkeypatch, lambda: FakeCompleted(ABSENT))
        problem = sandbox.sandbox_problem(settings)
        assert problem is not None
        assert "make sandbox-build" in problem

    def test_an_absent_image_names_the_image(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch, docker_found: None
    ) -> None:
        """``act.container_image`` is configurable, so the default name teaches nothing."""
        settings.act.container_image = "other-sandbox:local"
        answer(monkeypatch, lambda: FakeCompleted(ABSENT))
        problem = sandbox.sandbox_problem(settings)
        assert problem is not None
        assert "other-sandbox:local" in problem

    def test_an_absent_image_names_the_compose_profile(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch, docker_found: None
    ) -> None:
        """A bare ``docker compose up`` skips the sandbox, which is how a host loses it."""
        answer(monkeypatch, lambda: FakeCompleted(ABSENT))
        problem = sandbox.sandbox_problem(settings)
        assert problem is not None
        assert "profile" in problem

    def test_an_absent_image_names_the_cost_of_starting_anyway(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch, docker_found: None
    ) -> None:
        """Act is the third stage, so a run that learns for itself has already paid twice."""
        answer(monkeypatch, lambda: FakeCompleted(ABSENT))
        problem = sandbox.sandbox_problem(settings)
        assert problem is not None
        assert "Improve and Plan" in problem

    def test_an_absent_command_offers_the_local_sandbox(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A host with no docker cannot build the image either, so the repair differs."""
        monkeypatch.setattr(sandbox.shutil, "which", lambda _: None)
        problem = sandbox.sandbox_problem(settings)
        assert problem is not None
        assert "not on PATH" in problem
        assert "act.sandbox to local" in problem

    def test_an_absent_command_runs_nothing(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Running an absent command would raise rather than report."""

        def explode(*_args: Any, **_kwargs: Any) -> None:
            """Fail if anything runs a command.

            :param _args: Ignored.
            :param _kwargs: Ignored.
            :raises AssertionError: Always.
            """
            raise AssertionError("the check ran docker after finding no docker")

        monkeypatch.setattr(sandbox.shutil, "which", lambda _: None)
        monkeypatch.setattr(sandbox.subprocess, "run", explode)
        assert sandbox.sandbox_problem(settings) is not None

    def test_a_silent_daemon_says_to_start_docker(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch, docker_found: None
    ) -> None:
        """A stopped daemon is not an absent image, and building would not repair it."""

        def timeout() -> None:
            """Fail the way a stopped Docker Desktop fails.

            :raises subprocess.TimeoutExpired: Always.
            """
            raise subprocess.TimeoutExpired(cmd="docker", timeout=sandbox.INSPECT_TIMEOUT)

        answer(monkeypatch, timeout)
        problem = sandbox.sandbox_problem(settings)
        assert problem is not None
        assert "did not answer" in problem
        assert "make sandbox-build" not in problem

    def test_a_silent_daemon_names_the_wait(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch, docker_found: None
    ) -> None:
        """A reader wants to know the check gave up rather than the daemon answered."""

        def timeout() -> None:
            """Fail the way a stopped Docker Desktop fails.

            :raises subprocess.TimeoutExpired: Always.
            """
            raise subprocess.TimeoutExpired(cmd="docker", timeout=sandbox.INSPECT_TIMEOUT)

        answer(monkeypatch, timeout)
        problem = sandbox.sandbox_problem(settings)
        assert problem is not None
        assert f"{sandbox.INSPECT_TIMEOUT:.0f}s" in problem

    def test_a_command_that_cannot_run_quotes_the_reason(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch, docker_found: None
    ) -> None:
        """A permission problem on the socket lands here, and only the OS knows why."""

        def refuse() -> None:
            """Fail the way an unreadable socket fails.

            :raises PermissionError: Always.
            """
            raise PermissionError("permission denied")

        answer(monkeypatch, refuse)
        problem = sandbox.sandbox_problem(settings)
        assert problem is not None
        assert "permission denied" in problem

    def test_the_message_continues_the_callers_line(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch, docker_found: None
    ) -> None:
        """The caller prints it after ``worker setup error: ``, so it must read as a clause."""
        answer(monkeypatch, lambda: FakeCompleted(ABSENT))
        problem = sandbox.sandbox_problem(settings)
        assert problem is not None
        assert problem[0].islower()
        assert "\n" not in problem
