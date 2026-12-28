"""Check that the Act sandbox can start, before a worker claims any work.

A worker whose host holds no sandbox image fails on the first Act run. The harness raises
``WorkspaceUnavailableError`` and quotes the whole ``docker run`` failure, which ends in
``pull access denied for sodbreak-sandbox`` and ``Run 'docker run --help'``. Every word of
that is true, and none of it names ``make sandbox-build``. A reader reasonably concludes
the image lives in a registry they cannot reach.

The cost of learning late is the real problem. Act is the third stage. A cycle that reaches
it has already paid for Improve and Plan, so the money is spent before the run finds out
that it cannot start.

So :func:`sandbox_problem` reads the image once, at startup, and returns a short message
naming the repair. Three properties make it cheap enough to run on every start.

It reads rather than pulls
    ``docker image inspect`` asks the local daemon and opens no socket to a registry. An
    absent image answers in milliseconds.

It checks only the mode that needs it
    ``act.sandbox = "local"`` starts no container. ``act.sandbox = "kubernetes"`` pulls in
    the cluster, where a host daemon has no say. Both return ``None``.

It never guesses
    A daemon that cannot answer is a different fault from an image that is absent, and the
    message says which one happened. A worker with no Act executor skips the check
    entirely, because no image is needed to run no Act stage.

The function reports and never raises. :mod:`sodbreak.cli.worker_cmd` turns the message
into a :class:`~sodbreak.act.protocol.SandboxUnavailableError`, which the command already
prints as one setup error line. A test then reads the message without catching anything.

Every message starts in lower case and holds no newline. The caller prints it after a
prefix, so the message has to continue that line.
"""

from __future__ import annotations

import shutil
import subprocess

from sodbreak.config import Sandbox, Settings
from sodbreak.logging import get_logger

__all__ = ["INSPECT_TIMEOUT", "sandbox_problem"]

LOGGER = get_logger(__name__)

INSPECT_TIMEOUT = 20.0
"""Seconds to wait for ``docker image inspect``.

The call reads local state, so a second is generous. The ceiling is here for a daemon that
accepts a connection and never answers, which is how a stopped Docker Desktop behaves.
"""


def sandbox_problem(settings: Settings) -> str | None:
    """Report why the Act sandbox cannot start.

    :param settings: The resolved settings. This reads ``act.sandbox`` and
        ``act.container_image``.
    :returns: A short message naming the fault and the repair, or ``None`` when the sandbox
        looks ready.
    """
    act = settings.act
    if act.sandbox is not Sandbox.DOCKER:
        return None

    if shutil.which("docker") is None:
        return (
            "act.sandbox is docker and the docker command is not on PATH, so the Act stage "
            "cannot start a container. Install Docker, or set act.sandbox to local for a "
            "repository you control."
        )

    try:
        completed = subprocess.run(
            ["docker", "image", "inspect", act.container_image],
            capture_output=True,
            text=True,
            timeout=INSPECT_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return (
            f"the docker daemon did not answer within {INSPECT_TIMEOUT:.0f}s, so the Act "
            "sandbox image could not be read. Start Docker and run the worker again."
        )
    except OSError as exc:
        return (
            f"the docker command could not run, so the Act sandbox image "
            f"{act.container_image!r} could not be read: {exc}"
        )

    if completed.returncode == 0:
        LOGGER.info("the Act sandbox image %s is on this host", act.container_image)
        return None

    return (
        f"the Act sandbox image {act.container_image!r} is not on this host, so every Act "
        "run would fail after Improve and Plan have already spent their budget. Run "
        "`make sandbox-build` to build it. Note that `docker compose up` alone does not, "
        "because the sandbox sits behind a compose profile."
    )
