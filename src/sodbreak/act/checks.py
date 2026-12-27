"""Find the checks a repository can run, before the Act stage gives a model tools.

A live Act run committed code that broke the linter and the CI pipeline. Nothing between
the agent and the commit asked whether the code passes a check. This module supplies the
answer that ``RequireVerification`` needs, and :mod:`sodbreak.act.harness` wires it in.

Three rules shape everything below.

Every check is a ``make`` target
    The repository decides what ``make lint`` runs. sodbreak never learns a per language
    invocation, and the list never grows per tool. One allowlist entry also covers every
    tool a target starts, because the harness gate reads the first token of a tool call and
    a program ``make`` starts is a child process rather than a tool call. See
    :doc:`/opinions` for the whole argument.

Discovery runs inside the sandbox, never on the host
    A ``Makefile`` is a script, and the agent can write one. ``make`` evaluates a
    ``$(shell ...)`` call while it parses, so even ``make -n`` runs that text. The worker
    runs on the host. So discovery starts a throwaway container, mounts the worktree read
    only, and reads the answer from the output. This is the same hazard that put
    ``--no-verify`` and an empty ``core.hooksPath`` in
    :meth:`~sodbreak.forges.workspace.GitClient.commit`.

A missing target is not a failure
    :func:`discover` returns the directives it found. Nothing warns, and nothing fails. A
    repository with ``test`` and ``lint`` alone gets two checks, and that is a correct
    answer rather than a degraded one.

One measurement is worth stating, because it decides how much of this module is load
bearing. ``DEFAULT_VERIFICATION_COMMANDS`` from the harness matches **two** of the nine
directives below, ``make test`` and ``make lint``. The other seven match nothing, because
the shipped pattern asks for a target name ending in ``test``, ``lint``, ``typecheck``,
``check``, or ``build``, and the patterns anchor at the start of a step. So
:meth:`RepoChecks.verification_patterns` is the mechanism rather than an optimization. A
repository whose only gate is ``make coverage`` would otherwise get no gate at all.

:var CHECK_DIRECTIVES: Every ``make`` target sodbreak looks for, with the library target
    that asks a project to write it.
:var PROBE_MARKER: The line that separates the ``make help`` output from the probe output
    in one container run.
"""

from __future__ import annotations

import enum
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from sodbreak.config import Sandbox
from sodbreak.logging import get_logger

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from pathlib import Path

    from sodbreak.config import Settings

__all__ = [
    "CHECK_DIRECTIVES",
    "PROBE_MARKER",
    "CheckDirective",
    "Mechanism",
    "RepoChecks",
    "directive_for",
    "discover",
    "parse_help",
]

LOGGER = get_logger(__name__)

#: The line that separates the two halves of one discovery run. The text is deliberately
#: unlikely to appear in a help target's own output.
PROBE_MARKER = "###sodbreak-probe###"

#: Strips the color codes a help target writes. sodbreak's own help target colors the
#: target name, and plenty of others do the same.
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


@dataclass(frozen=True, slots=True)
class CheckDirective:
    """One ``make`` target sodbreak looks for, and the target that asks for it.

    :ivar name: The ``make`` target name, such as ``test``.
    :ivar tool: The tool a project is expected to run behind it.
    :ivar target_id: The library target that asks a project to write this ``make`` target.
    :ivar maturity: The maturity level at which that target activates.
    """

    name: str
    tool: str
    target_id: str
    maturity: int

    @property
    def command(self) -> str:
        """Render the command an agent runs.

        :returns: The full command, such as ``make test``.
        """
        return f"make {self.name}"

    @property
    def pattern(self) -> str:
        r"""Render the regular expression ``RequireVerification`` matches against.

        The harness calls ``pattern.match(step)``, which anchors at the start of a step. So
        the pattern escapes the command and adds ``\b``. Without the boundary ``make test``
        would also match ``make testdata``, which runs no check.

        :returns: The pattern source.
        """
        return rf"{re.escape(self.command)}\b"


#: Every ``make`` target sodbreak looks for. The list is fixed rather than repo declared,
#: because a repo declared list is a file the agent can write.
CHECK_DIRECTIVES: tuple[CheckDirective, ...] = (
    CheckDirective("test", "pytest", "test-runner-pytest", 1),
    CheckDirective("lint", "ruff", "lint-runner-ruff", 1),
    CheckDirective("shellcheck", "shellcheck", "lint-shell-shellcheck", 2),
    CheckDirective("coverage", "coverage", "coverage-gate", 3),
    CheckDirective("tf-lint", "tflint", "lint-iac-terraform", 6),
    CheckDirective("helm-lint", "helm", "lint-iac-helm", 6),
    CheckDirective("cfn-lint", "cfn-lint", "lint-iac-cloudformation", 6),
    CheckDirective("docker-lint", "hadolint", "lint-container-hadolint", 6),
    CheckDirective("docs-lint", "pymarkdown", "docs-prose-linted", 7),
)


class Mechanism(enum.StrEnum):
    """How discovery answered.

    ``HELP`` and ``PROBE`` name the two readers. ``BOTH`` means each one found something,
    and the found list is their union. The remaining three mean the found list is empty,
    and each one says why, because an empty list from a clean repository and an empty list
    from a failed pre-flight need different reading.
    """

    HELP = "help"
    PROBE = "probe"
    BOTH = "help+probe"
    NONE = "none"
    UNAVAILABLE = "unavailable"
    SKIPPED = "skipped"


class RepoChecks(BaseModel):
    """What one repository can check, and how sodbreak found out.

    :attr:`found` holds full commands rather than target names, because that is what the
    prompt shows and what the verification patterns match.
    """

    found: list[str] = Field(
        default_factory=list,
        description="Every check command the repository answers, in directive order.",
    )
    absent: list[str] = Field(
        default_factory=list,
        description="Every check command it does not. This is not a failure.",
    )
    mechanism: Mechanism = Field(
        default=Mechanism.NONE,
        description="Which reader answered, or why neither did.",
    )
    detail: str = Field(
        default="",
        description="One sentence for a reader of the transcript. Empty on the happy path.",
    )

    def verification_patterns(self) -> list[str]:
        """Build the ``verification_commands`` list for ``RequireVerification``.

        The discovered directives come first, then every shipped default. The shipped
        defaults stay because they cost nothing and they widen the gate correctly. An agent
        that runs ``uv run pytest`` directly has verified its work, whether or not the
        repository also wraps pytest in a ``make`` target.

        The gate passes when at least one check ran and every recorded check passed. So a
        wider pattern list never weakens it. It only stops a real check from going
        unrecognized.

        :returns: The pattern sources, with no duplicate.
        """
        from pydantic_ai_harness.require_verification import DEFAULT_VERIFICATION_COMMANDS

        patterns = [
            directive.pattern for directive in CHECK_DIRECTIVES if directive.command in self.found
        ]
        for shipped in DEFAULT_VERIFICATION_COMMANDS:
            if shipped not in patterns:
                patterns.append(shipped)
        return patterns

    def prompt_section(self) -> str:
        """Render the markdown section that names the checks to the agent.

        This is part of the gate working rather than a nicety.
        ``CompletionUnverifiedEvent.failed_commands`` holds every check whose latest run
        since the last edit failed. A command the agent never ran contributes nothing. A
        command it guessed at, against a target that does not exist, exits 2 and then poisons
        the result for the rest of the run. So the prompt names the real targets.

        :returns: A markdown section for :func:`~sodbreak.act.harness.act_prompt`, or an
            empty string when discovery found nothing to name.
        """
        if not self.found:
            return ""
        commands = "\n".join(f"- `{command}`" for command in self.found)
        return "\n".join(
            [
                "## How to check your work",
                "",
                "This repository answers these commands. Run the ones a step touches, and "
                "run them after you edit rather than before.",
                "",
                commands,
                "",
                "Run each one on its own, with no pipe and no `&&`. A piped command hides "
                "its exit status, so it does not count as a check.",
                "",
                "sodbreak commits nothing when a check fails. Fix the failure and run the "
                "check again.",
            ]
        )

    def event_payload(self) -> dict[str, object]:
        """Render the payload for the ``checks`` transcript event.

        :returns: What the transcript records.
        """
        payload: dict[str, object] = {
            "found": list(self.found),
            "absent": list(self.absent),
            "mechanism": str(self.mechanism),
        }
        if self.detail:
            payload["detail"] = self.detail
        return payload


def directive_for(command: str) -> CheckDirective | None:
    """Find the directive one command belongs to.

    :param command: A full command, such as ``make lint``.
    :returns: The directive, or ``None`` when no directive owns that command.
    """
    for directive in CHECK_DIRECTIVES:
        if directive.command == command:
            return directive
    return None


def parse_help(text: str) -> set[str]:
    """Read the target names out of a ``make help`` output.

    The parse is loose on purpose. sodbreak's own help target colors the name and pads it
    to 16 columns. Another repository prints ``target: description``, and a third prints
    something else again. So this strips the color codes, takes the first token of each
    line, and strips a trailing colon.

    A loose parse returns words that name no target, such as ``Usage``. That costs nothing,
    because :func:`discover` only ever intersects this set with :data:`CHECK_DIRECTIVES`.

    :param text: Whatever ``make help`` wrote.
    :returns: Every first token it found.
    """
    names: set[str] = set()
    for line in text.splitlines():
        clean = _ANSI.sub("", line).strip()
        if not clean:
            continue
        names.add(clean.split()[0].rstrip(":"))
    return names


def _script() -> str:
    """Build the shell script one discovery container runs.

    Two readers run in one container, so the cost stays at one container start per Act run.
    ``make help`` runs first, because a help target is the conventional signal and the
    cheapest one. The probe runs second and answers the question directly: ``make -n``
    prints a recipe and runs none of it, and an absent target exits 2 with ``No rule to make
    target``. That needs no output convention at all.

    Every target name in the loop is a literal from :data:`CHECK_DIRECTIVES`, so nothing
    here interpolates repository text.

    The marker needs its quotes. ``#`` starts a comment at the start of a word, so
    ``echo ###sodbreak-probe###`` prints an empty line and the two halves then run
    together.

    :returns: The script, for ``sh -c``.
    """
    names = " ".join(directive.name for directive in CHECK_DIRECTIVES)
    return (
        "make help 2>/dev/null || true\n"
        f"echo '{PROBE_MARKER}'\n"
        f"for target in {names}; do\n"
        '  make -n "$target" >/dev/null 2>&1 && echo "$target" || true\n'
        "done\n"
    )


def _split_output(text: str) -> tuple[str, set[str]]:
    """Split one discovery output into the help half and the probe half.

    :param text: Everything the container wrote.
    :returns: The help text, and the target names the probe confirmed.
    """
    help_text, marker, probe_text = text.partition(PROBE_MARKER)
    if not marker:
        return text, set()
    return help_text, {line.strip() for line in probe_text.splitlines() if line.strip()}


def _docker_args(settings: Settings, root: Path, name: str) -> list[str]:
    """Build the ``docker run`` command line for one discovery container.

    The mount is read only, which is stricter than the mount the agent gets and costs
    nothing, because discovery writes nothing. The network is off for the same reason.

    :param settings: The resolved settings.
    :param root: The working tree on the host.
    :param name: The container name, so a timeout can remove it.
    :returns: The argument list.
    """
    act = settings.act
    return [
        "docker",
        "run",
        "--rm",
        "--name",
        name,
        "--network",
        "none",
        "--volume",
        f"{root}:{act.working_dir}:ro",
        "--workdir",
        act.working_dir,
        act.container_image,
        "sh",
        "-c",
        _script(),
    ]


def _run(args: list[str], timeout: float, cwd: Path | None = None) -> str:
    """Run one discovery command and return what it wrote.

    :param args: The command line.
    :param timeout: How long to wait.
    :param cwd: Where to run it. ``None`` runs it wherever the worker sits, which is what
        the container path wants.
    :raises subprocess.TimeoutExpired: The command outlived the timeout.
    :raises OSError: The program is not installed.
    :returns: The standard output. The exit code is ignored, because a help target that
        does not exist is an ordinary answer rather than an error.
    """
    completed = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        cwd=None if cwd is None else str(cwd),
    )
    return completed.stdout


def _remove_container(name: str) -> None:
    """Remove a discovery container that outlived its timeout.

    Killing the ``docker run`` client does not stop the container it started, so a timeout
    would otherwise leak one container per Act run.

    :param name: The container name.
    """
    try:
        subprocess.run(
            ["docker", "rm", "--force", name],
            capture_output=True,
            check=False,
            timeout=30.0,
        )
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover - rare
        LOGGER.warning("could not remove the discovery container %s: %s", name, exc)


def _collect(found_names: set[str]) -> tuple[list[str], list[str]]:
    """Split the directives into the found list and the absent list.

    :param found_names: The target names discovery confirmed.
    :returns: The found commands and the absent commands, both in directive order.
    """
    found = [d.command for d in CHECK_DIRECTIVES if d.name in found_names]
    absent = [d.command for d in CHECK_DIRECTIVES if d.name not in found_names]
    return found, absent


def _mechanism(help_names: set[str], probe_names: set[str]) -> Mechanism:
    """Name which reader answered.

    :param help_names: The directive names the help output listed.
    :param probe_names: The directive names the probe confirmed.
    :returns: The mechanism.
    """
    if help_names and probe_names:
        return Mechanism.BOTH
    if help_names:
        return Mechanism.HELP
    if probe_names:
        return Mechanism.PROBE
    return Mechanism.NONE


def discover(settings: Settings, root: Path) -> RepoChecks:
    """Find the check commands one repository answers.

    The found list is the union of the two readers, and the union is safe in both
    directions. The probe can only add a target that genuinely exists, because ``make -n``
    exited 0 for it. The help output can only add a target the repository advertises
    itself. A target that help lists and the probe rejects stays in the list, and an agent
    that runs it then reads a real failure from the repository's own advertised check.

    :param settings: The resolved settings. This reads ``act.sandbox``,
        ``act.container_image``, ``act.working_dir``, and ``act.shell_timeout``.
    :param root: The working tree on the host.
    :returns: What the repository can check. The found list is empty when nothing answered,
        and :attr:`RepoChecks.mechanism` then says why.
    """
    act = settings.act

    if act.sandbox is Sandbox.KUBERNETES:
        # A pod pre-flight needs the cluster client and a pod lifecycle, which belongs with
        # the rest of the cluster work. Until then the run falls back to the shipped
        # patterns, which still recognize `make test`, `make lint`, and `uv run pytest`.
        return RepoChecks(
            mechanism=Mechanism.SKIPPED,
            absent=[directive.command for directive in CHECK_DIRECTIVES],
            detail="act.sandbox is kubernetes, and a pod pre-flight is not built yet",
        )

    if act.sandbox is Sandbox.LOCAL:
        LOGGER.warning(
            "act.sandbox is local, so the check pre-flight parses this repository's own "
            "Makefile on the host. Use docker for a repository you do not control"
        )
        args = ["sh", "-c", _script()]
        name = ""
        # The host path runs in the worktree. The container path runs in `act.working_dir`,
        # which `--workdir` already sets, so it needs no working directory of its own.
        cwd: Path | None = root
    else:
        if shutil.which("docker") is None:
            return RepoChecks(
                mechanism=Mechanism.UNAVAILABLE,
                absent=[directive.command for directive in CHECK_DIRECTIVES],
                detail="docker is not on PATH, so the check pre-flight could not run",
            )
        name = f"sodbreak-checks-{uuid.uuid4().hex[:12]}"
        args = _docker_args(settings, root, name)
        cwd = None

    try:
        output = _run(args, timeout=act.shell_timeout, cwd=cwd)
    except subprocess.TimeoutExpired:
        if name:
            _remove_container(name)
        LOGGER.warning("the check pre-flight for %s timed out after %.0fs", root, act.shell_timeout)
        return RepoChecks(
            mechanism=Mechanism.UNAVAILABLE,
            absent=[directive.command for directive in CHECK_DIRECTIVES],
            detail=(
                f"the pre-flight timed out after {act.shell_timeout:.0f}s. A Makefile "
                "holding a slow $(shell ...) call does this."
            ),
        )
    except OSError as exc:
        LOGGER.warning("the check pre-flight for %s could not start: %s", root, exc)
        return RepoChecks(
            mechanism=Mechanism.UNAVAILABLE,
            absent=[directive.command for directive in CHECK_DIRECTIVES],
            detail=f"the pre-flight could not start: {exc}",
        )

    help_text, probe_names = _split_output(output)
    known = {directive.name for directive in CHECK_DIRECTIVES}
    help_names = parse_help(help_text) & known
    probe_names &= known

    found, absent = _collect(help_names | probe_names)
    return RepoChecks(
        found=found,
        absent=absent,
        mechanism=_mechanism(help_names, probe_names),
        detail="" if found else "this repository answers no make check target",
    )
