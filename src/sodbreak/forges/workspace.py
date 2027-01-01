"""One bare mirror per repository, and one git worktree per issue.

Every issue needs its own working tree, its own index, and its own branch. A full clone
per issue gives that, and it re-downloads the whole history every time. On a large
repository that is minutes of wall time per issue and one copy of the history per
concurrent issue.

A worktree off one shared mirror gives identical isolation in seconds, and it stores the
history once. So this module keeps a bare mirror at ``<mirror_root>/<kind>/<org>/<repo>.git``
and runs ``git worktree add`` for each issue.

Four details carry the whole design.

The mirror is bare with a remote tracking refspec, not ``--mirror``
    A ``--mirror`` clone fetches ``+refs/*:refs/*``, so ``git remote update --prune`` would
    delete every local branch the remote does not have. That is exactly the set of work
    branches. So :meth:`WorkspaceManager.ensure_mirror` sets
    ``+refs/heads/*:refs/remotes/origin/*`` instead. Remote branches then live under
    ``refs/remotes/origin/``, work branches live under ``refs/heads/``, and a prune touches
    only the first set.

Garbage collection runs in one place
    Worktrees of one mirror share the object store, so two workers must not run ``git gc``
    at the same time. ``gc.auto`` is set to 0 on the mirror, and
    :meth:`WorkspaceManager.collect_garbage` is the only caller. Run it under the same
    lease the work queue already holds.

The token never reaches a command line or a config file
    ``git`` reads it from the environment through a credential helper. A token in a URL
    lands in ``.git/config`` and in ``ps`` output. The helper here echoes the value of
    :data:`TOKEN_ENV`, so the token travels in the process environment only. The user name
    beside it comes from :data:`GIT_USERNAMES`, because each forge wants its own.

The agent never pushes
    :meth:`WorkspaceManager.push` is platform code, and it calls
    :func:`~sodbreak.forges.base.guard_branch` first. The default branch is refused by
    name. An approval prompt is a prompt. This is a boundary.

    A push carries no force unless the caller asks for one, and only
    :meth:`WorkspaceManager.discard_branch` gives a caller a reason to ask. A forced push
    sends ``--force-with-lease`` rather than ``--force``, so a commit a person pushed after
    the last fetch stops the push rather than disappearing.

Platform code commits, so the trailers are guaranteed
    :func:`commit_message` builds the message, and :meth:`WorkspaceManager.commit` writes
    it. A model that wrote its own message would get the format right most of the time,
    and the trailers are what join the diff to the plan step and the target. So sodbreak
    builds them. :meth:`WorkspaceManager.commit` also disables the repository's git hooks,
    because a hook is a script in the working tree and the agent can write it. A hook
    would then run on the host rather than inside the sandbox.

:var SCRATCH_DIR: The directory the harness writes to inside a working tree.
:var TOKEN_ENV: The environment variable the git credential helper reads.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field, SecretStr

from sodbreak.forges.base import (
    TOKEN_VARIABLES,
    ForgeAuthError,
    ForgeError,
    RepoRef,
    bitbucket_cloud,
    guard_branch,
    shipped_known_hosts,
    token_value,
)

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Sequence

    from sodbreak.config import Settings

__all__ = [
    "CLONE_HOSTS",
    "DATA_CENTER_GIT_PREFIX",
    "DATA_CENTER_SSH_PORT",
    "DEFAULT_GIT_USERNAME",
    "GITHUB_API_PREFIX",
    "GIT_USERNAMES",
    "SCRATCH_DIR",
    "SSH_HOSTS",
    "TOKEN_ENV",
    "Commit",
    "GitError",
    "Workspace",
    "WorkspaceManager",
    "commit_message",
    "credential_helper",
    "repo_url_for",
    "run_git",
    "ssh_command",
    "uses_ssh",
]

LOGGER = logging.getLogger(__name__)

#: The harness writes its scratch files here, inside the working directory. The manager
#: excludes it, so the agent cannot commit platform scratch by accident.
SCRATCH_DIR = ".pydantic-ai-harness/"

#: The variable the credential helper reads. The token never appears in an argument.
TOKEN_ENV = "SODBREAK_GIT_TOKEN"

#: The git user name each forge wants beside a token, keyed by ``forge.kind``. The name is
#: not a login here. Each forge reads the token from the password field, and it reads this
#: field to learn which kind of credential arrived. Bitbucket Cloud rejects any other name
#: with an access token, so a wrong value fails the clone rather than the request.
GIT_USERNAMES = {
    "github": "x-access-token",
    "bitbucket": "x-token-auth",
}

#: The name for a forge :data:`GIT_USERNAMES` does not name.
DEFAULT_GIT_USERNAME = "sodbreak"

#: Where each forge serves git when ``forge.base_url`` is empty. This is the site, not the
#: API root. Bitbucket Cloud serves its API from ``api.bitbucket.org`` and its git from
#: ``bitbucket.org``, so the two names differ and only this one belongs in a clone URL.
CLONE_HOSTS = {"github": "https://github.com", "bitbucket": "https://bitbucket.org"}

#: Bitbucket Data Center serves git under this path prefix. GitHub and Bitbucket Cloud both
#: serve it at the root. A clone with no prefix answers 404 on Data Center, and the message
#: git prints names authentication rather than the path.
DATA_CENTER_GIT_PREFIX = "/scm"

#: GitHub Enterprise Server serves its API under this path and its git at the root. So a
#: correct ``forge.base_url`` carries the path, and a clone URL must drop it again.
#: :func:`repo_url_for` strips it for the ``github`` kind alone.
GITHUB_API_PREFIX = "/api/v3"

#: Where each hosted forge serves git over SSH, as the host part of ``git@<host>:``.
SSH_HOSTS = {"github": "github.com", "bitbucket": "bitbucket.org"}

#: The port Bitbucket Data Center serves git over SSH on. The HTTPS site and the SSH
#: service are two listeners, and the clone URL has to carry the second one.
DATA_CENTER_SSH_PORT = 7999

#: An ``scp`` style git URL, such as ``git@github.com:acme/widgets.git``. The ``ssh://``
#: form is matched separately.
_SCP_URL = re.compile(r"^[\w.-]+@[\w.-]+:")


def uses_ssh(url: str) -> bool:
    """Report whether git would reach a URL over SSH.

    :param url: What git clones.
    :returns: True for ``ssh://`` and for the ``user@host:path`` form.
    """
    return url.startswith("ssh://") or bool(_SCP_URL.match(url))


def ssh_command(key: Path, known_hosts: Path) -> str:
    """Build the ``GIT_SSH_COMMAND`` that uses one deploy key and nothing else.

    ``IdentitiesOnly`` keeps the host's own keys and agent out of it, so the worker
    authenticates as the deploy key or not at all. ``StrictHostKeyChecking=yes`` with a
    private ``known_hosts`` file means an unknown host fails rather than being learned.
    ``BatchMode`` stops ssh from ever waiting on a prompt, which is the SSH twin of
    ``GIT_TERMINAL_PROMPT=0``.

    :param key: The private key file.
    :param known_hosts: The ``known_hosts`` file.
    :returns: The command, shell quoted.
    """
    return " ".join(
        [
            "ssh",
            "-i",
            shlex.quote(str(key)),
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            f"UserKnownHostsFile={shlex.quote(str(known_hosts))}",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "BatchMode=yes",
        ]
    )


def credential_helper(username: str) -> str:
    """Build a git credential helper that reads the token from the environment.

    The shell function itself appears in the argument list, and the token does not.

    :param username: The user name to send beside the token.
    :returns: The helper, for ``git -c credential.helper=``.
    """
    return f'!f() {{ echo username={username}; echo "password=${TOKEN_ENV}"; }}; f'


#: Separators for ``git log --format``. A newline cannot separate records, because a commit
#: subject may hold one. These two control characters cannot appear in a commit message.
_FIELD_SEPARATOR = "\x1f"
_RECORD_SEPARATOR = "\x1e"

#: The ``git log`` format every commit read shares: sha, author name, author email, author
#: date in strict ISO 8601, subject, body, each behind a separator no message holds, and one
#: record separator at the end. The author date rather than the committer date, because a
#: rebase rewrites the latter and the weekly summary wants the moment the work was done.
_COMMIT_TEMPLATE = (
    _FIELD_SEPARATOR.join(("%H", "%an", "%ae", "%aI", "%s", "%b")) + _RECORD_SEPARATOR
)


#: How many merge commits back along the default branch :meth:`WorkspaceManager.branch_commits`
#: looks for the one that merged a branch. A repository merging a pull request an hour keeps a
#: year in reach, and the read is one ``rev-list`` with no tree access.
_MERGE_SEARCH_DEPTH = 5000

#: How a merge commit's subject names the branch it merged, for the three writers that make
#: one: Bitbucket, GitHub, and git itself. A deleted branch leaves nothing else behind, so
#: the subject is how the weekly summary finds its commits after the forge removed it.
_MERGE_SUBJECTS = (
    re.compile(r"^Merged in (\S+) \(pull request #\d+\)"),
    re.compile(r"^Merge pull request #\d+ from [^/\s]+/(\S+)"),
    re.compile(r"^Merge branch '([^']+)'"),
)

#: The line starts git writes into a file it could not merge.
_CONFLICT_MARKERS = ("<<<<<<< ", "=======", ">>>>>>> ")


def _holds_conflict_markers(path: Path) -> bool:
    """Report whether a file still carries the markers git wrote for a conflict.

    :param path: The file.
    :returns: True when any line starts with a marker. A missing or binary file reads as
        clean, because git itself will refuse it on the continue.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError, UnicodeDecodeError:
        return False
    return any(line.startswith(_CONFLICT_MARKERS) for line in text.splitlines())


def _parse_commits(output: str) -> list[Commit]:
    """Turn the output of a ``git log`` in :data:`_COMMIT_TEMPLATE` into commits.

    One trap sits in the parse. Python counts the separator characters as whitespace, so
    any bare ``strip`` or ``rstrip`` eats a separator. A commit with no message body then
    arrives short by a field, because the trailing separator went with the newline. So this
    reads the record with ``partition``, which gives an empty string for an absent field
    instead of raising.

    :param output: What ``git log`` printed.
    :returns: The commits, in the order git printed them.
    """
    found: list[Commit] = []
    for record in output.split(_RECORD_SEPARATOR):
        cleaned = record.strip("\n")
        if _FIELD_SEPARATOR not in cleaned:
            continue
        sha, _, rest = cleaned.partition(_FIELD_SEPARATOR)
        author, _, rest = rest.partition(_FIELD_SEPARATOR)
        email, _, rest = rest.partition(_FIELD_SEPARATOR)
        when, _, rest = rest.partition(_FIELD_SEPARATOR)
        subject, _, body = rest.partition(_FIELD_SEPARATOR)
        found.append(
            Commit(
                sha=sha,
                author=author,
                email=email,
                authored_at=_parse_when(when),
                subject=subject,
                body=body.strip("\n"),
            )
        )
    return found


def _parse_when(text: str) -> datetime | None:
    """Read the author date ``%aI`` printed.

    :param text: The ISO 8601 text, such as ``2026-12-31T09:15:00-08:00``.
    :returns: The moment with its zone, or ``None`` for anything unreadable.
    """
    try:
        return datetime.fromisoformat(text.strip())
    except ValueError:
        return None


class GitError(ForgeError):
    """A git command failed.

    The message holds the command and the standard error output. It never holds the
    token, because no git command this module runs takes the token as an argument.
    """


class Commit(BaseModel):
    """One commit on a work branch.

    The commit message carries the trace. A reviewer reading a diff finds the plan step
    that asked for it and the target it advances, both from the trailers.
    """

    sha: str = Field(min_length=7)
    subject: str = ""
    body: str = ""
    author: str = Field(
        default="",
        description=(
            "Who wrote it, as git records the author name. A commit a person pushed by "
            "hand names that person, and the weekly summary says so."
        ),
    )
    email: str = Field(
        default="",
        description=(
            "The author email. The weekly summary tells sodbreak's own commits from a "
            "person's by comparing it with the configured committer email."
        ),
    )
    authored_at: datetime | None = Field(
        default=None,
        description="When the author made the commit. A rebase keeps this and moves the rest.",
    )
    branch: str = Field(
        default="",
        description="The branch the commit was read from, when a branch wide read set it.",
    )
    branch_deleted: bool = Field(
        default=False,
        description=(
            "The branch no longer exists on origin and the commit was read through the merge "
            "commit that brought it into the default branch."
        ),
    )

    def short_sha(self) -> str:
        """Return the abbreviated commit id.

        :returns: The first seven characters.
        """
        return self.sha[:7]

    def trailer(self, name: str) -> str | None:
        """Read one commit message trailer.

        ``Advances``, ``Plan-Step``, and ``Jira`` each appear once, so one value answers
        for them. Reading them back is how a cycle record joins up with a diff a person is
        looking at.

        ``Co-authored-by`` can appear twice, because a plan and a run can come from two
        models. Use :meth:`trailers` for that one. This method returns the last value and
        hides the rest.

        :param name: The trailer name, without the colon.
        :returns: The last value, or None when the message carries no such trailer.
        """
        prefix = f"{name}:"
        for line in reversed(self.body.splitlines()):
            if line.startswith(prefix):
                return line[len(prefix) :].strip()
        return None

    def trailers(self, name: str) -> list[str]:
        """Read every value one trailer name carries.

        ``Co-authored-by`` is the reason this exists. The Plan stage and the Act stage can
        run two different models, and each one earns its own line.

        :param name: The trailer name, without the colon.
        :returns: Every value, in message order. An absent trailer returns an empty list.
        """
        prefix = f"{name}:"
        return [
            line[len(prefix) :].strip()
            for line in self.body.splitlines()
            if line.startswith(prefix)
        ]


@dataclass(frozen=True, slots=True)
class Workspace:
    """One working tree, on one work branch, for one issue.

    :ivar path: The working tree root. The Act stage mounts this into the sandbox.
    :ivar branch: The work branch. Every write goes here, never to the default branch.
    :ivar name: The worktree directory name, normally the Jira issue key.
    """

    path: Path
    branch: str
    name: str


def repo_url_for(ref: RepoRef, configured: str = "", *, ssh: bool = False) -> str:
    """Return the URL git should clone.

    Four shapes exist, and ``forge.base_url`` picks between them. That value is the API
    root, and a self hosted install serves git from the same host, so it is also what
    says the repository is not on the hosted site.

    ==================== ==================================================
    Where                What git clones
    ==================== ==================================================
    GitHub, hosted       ``https://github.com/<org>/<repo>.git``
    GitHub Enterprise    ``<base_url minus /api/v3>/<org>/<repo>.git``
    Bitbucket Cloud      ``https://bitbucket.org/<org>/<repo>.git``
    Bitbucket Data Cen.  ``<base_url>/scm/<project>/<repo>.git``
    ==================== ==================================================

    Three of those lines are the reason this function exists. Bitbucket Data Center serves
    git under ``/scm``, and nothing else does. Bitbucket Cloud serves its API from
    ``api.bitbucket.org`` and its git from ``bitbucket.org``, so a Cloud base URL must not
    reach this URL at all. GitHub Enterprise Server serves its API under ``/api/v3`` and
    its git at the root, so a correct base URL carries a path that a clone URL must drop.

    With ``ssh`` the same four shapes come out over SSH instead, which is what a deploy key
    needs: ``git@github.com:<org>/<repo>.git``, ``git@bitbucket.org:<org>/<repo>.git``,
    ``git@<host>:<org>/<repo>.git`` for GitHub Enterprise, and
    ``ssh://git@<host>:7999/<project>/<repo>.git`` for Bitbucket Data Center, whose SSH
    service listens on its own port.

    :param ref: The repository.
    :param configured: ``forge.repo_url``. A value here wins, so a test can point at a
        scratch repository on disk and reach no network.
    :param ssh: Build the SSH form. A configured value still wins.
    :raises GitError: Nothing is configured and the kind has no hosted default.
    :returns: A URL or a local path that git accepts.
    """
    if configured:
        return configured
    if ref.kind not in CLONE_HOSTS:
        raise GitError(
            f"forge.kind is {ref.kind!r}, which has no hosted default. Set forge.repo_url."
        )
    self_hosted = bool(ref.base_url) and not (
        ref.kind == "bitbucket" and bitbucket_cloud(ref.base_url)
    )
    if ssh:
        return _ssh_url(ref, self_hosted=self_hosted)
    host = ref.base_url.rstrip("/") if self_hosted else CLONE_HOSTS[ref.kind]
    if ref.kind == "github":
        host = host.removesuffix(GITHUB_API_PREFIX)
    prefix = DATA_CENTER_GIT_PREFIX if ref.kind == "bitbucket" and self_hosted else ""
    return f"{host}{prefix}/{ref.org}/{ref.repo}.git"


def _ssh_url(ref: RepoRef, *, self_hosted: bool) -> str:
    """Build the SSH clone URL for one repository.

    :param ref: The repository.
    :param self_hosted: Whether ``base_url`` names a host of its own.
    :returns: The URL.
    """
    if not self_hosted:
        return f"git@{SSH_HOSTS[ref.kind]}:{ref.org}/{ref.repo}.git"
    host = ref.base_url.rstrip("/").removesuffix(GITHUB_API_PREFIX)
    host = re.sub(r"^https?://", "", host).split("/", 1)[0]
    if ref.kind == "bitbucket":
        return f"ssh://git@{host}:{DATA_CENTER_SSH_PORT}/{ref.org}/{ref.repo}.git"
    return f"git@{host}:{ref.org}/{ref.repo}.git"


def commit_message(
    subject: str,
    *,
    body: str = "",
    targets: Sequence[str] = (),
    step_ids: Sequence[str] = (),
    work_item_key: str = "",
    co_authors: Sequence[str] = (),
) -> str:
    """Build one conventional commit message, with the trace in the trailers.

    The format is required rather than suggested. A reviewer who reads a diff finds the
    plan step that asked for it, the target it advances, the issue that paid for it, and
    the model that wrote it. That is only true when every commit carries the same
    trailers, so platform code builds the message instead of the model.

    ::

        feat(api): require authentication on the cycle endpoints

        Advances: api-authn-authz, owasp-a01-access-control
        Plan-Step: step-3, step-4
        Jira: SOD-412
        Co-authored-by: Claude Opus 5.5 <noreply@anthropic.com>
        Co-authored-by: deepseek-v3 <noreply@fireworks.ai>

    This function writes the ``Co-authored-by`` values it receives and reads none of them.
    :func:`sodbreak.llm.authors.authors_for` builds them, and it drops a repeat. So two
    stages that ran one model get one line here.

    :param subject: The conventional commit subject line.
    :param body: The explanation, as one or more paragraphs.
    :param targets: The target ids this commit advances.
    :param step_ids: The plan steps this commit carries out.
    :param work_item_key: The Jira issue key.
    :param co_authors: One ``name <address>`` value per model that wrote the change.
    :raises GitError: The subject is empty.
    :returns: The message, with no trailing newline.
    """
    line = " ".join(subject.split())
    if not line:
        raise GitError("A commit needs a subject line")
    blocks = [line]
    if body.strip():
        blocks.append(body.strip())
    trailers = []
    if targets:
        trailers.append(f"Advances: {', '.join(targets)}")
    if step_ids:
        trailers.append(f"Plan-Step: {', '.join(step_ids)}")
    if work_item_key:
        trailers.append(f"Jira: {work_item_key}")
    trailers.extend(f"Co-authored-by: {author}" for author in co_authors if author.strip())
    if trailers:
        blocks.append("\n".join(trailers))
    return "\n\n".join(blocks)


def _write_private(path: Path, text: str) -> None:
    """Write a file nobody else can read, replacing what was there.

    :param path: The file.
    :param text: Its content.
    """
    if path.exists() and path.read_text(encoding="utf-8") == text:
        path.chmod(0o600)
        return
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    path.chmod(0o600)


def run_git(
    arguments: Sequence[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Run one git command and return its output.

    ``GIT_TERMINAL_PROMPT`` is 0 on every call. Without it a missing credential makes git
    wait on a prompt, and an unattended worker then hangs rather than fails.

    :param arguments: The git arguments, with no ``git`` at the front.
    :param cwd: The working directory.
    :param env: Extra environment variables, such as the credential token.
    :raises GitError: git is absent, or the command exited non-zero.
    :returns: The standard output, with trailing whitespace removed.
    """
    binary = shutil.which("git")
    if binary is None:
        raise GitError("git is not installed. mise install supplies it")
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    result = subprocess.run(  # the return code is read below
        [binary, *arguments],
        cwd=cwd,
        env=environment,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        printable = " ".join(["git", *arguments])
        detail = (result.stderr or result.stdout).strip()
        raise GitError(f"{printable} exited {result.returncode}: {detail}")
    return result.stdout.rstrip()


@dataclass(slots=True)
class WorkspaceManager:
    """Owns the mirror, the worktrees, and the push.

    Build this with :meth:`from_settings`. Every git operation in sodbreak goes through
    one of these methods, so the branch guard and the credential handling live in one
    place rather than in two forge implementations.

    :ivar ref: The repository, which names the default branch and the branch prefix.
    :ivar repo_url: What git clones.
    :ivar mirror_root: Where the bare mirrors live.
    :ivar worktree_root: Where the per issue working trees live.
    :ivar token: The forge credential. ``None`` suits a public repository and a local path.
    :ivar git_username: The user name git sends beside the token. See :data:`GIT_USERNAMES`.
    :ivar committer_name: Who the commits name as the author.
    :ivar committer_email: The address the commits carry. The identity passes through ``git
        -c``, so no global or repository git configuration changes.
    :ivar deploy_key: An SSH private key for git alone. It authenticates an SSH
        ``repo_url`` and nothing else. The forge API keeps using :attr:`token`.
    :ivar known_hosts: The ``known_hosts`` lines ssh verifies the forge against. The
        package ships the hosted forges, and a project adds a self hosted one.
    :ivar key_dir: Where the key and the hosts file are written for ssh to read. One
        private directory per mirror, removed by :meth:`close`.
    """

    ref: RepoRef
    repo_url: str
    mirror_root: Path = field(default_factory=lambda: Path("var/mirrors"))
    worktree_root: Path = field(default_factory=lambda: Path("var/worktrees"))
    token: SecretStr | None = None
    git_username: str = DEFAULT_GIT_USERNAME
    committer_name: str = "sodbreak"
    committer_email: str = "sodbreak@sodbreak.invalid"
    deploy_key: SecretStr | None = None
    known_hosts: str = ""
    key_dir: Path = field(default_factory=lambda: Path("var/keys"))

    @classmethod
    def from_settings(
        cls, settings: Settings, *, token: SecretStr | None = None
    ) -> WorkspaceManager:
        """Build the manager from the resolved settings.

        A deploy key picks the SSH clone URL when ``forge.repo_url`` is empty, so an owner
        who sets ``FORGE_DEPLOY_KEY`` and nothing else gets a working SSH clone. A
        configured ``repo_url`` still wins, and :meth:`check` then refuses a key beside an
        HTTPS URL rather than ignoring one of them.

        :param settings: The resolved settings.
        :param token: The forge credential. ``None`` reads the one that matches
            ``forge.kind``, so a GitHub repository uses the GitHub token.
        :raises ForgeAuthError: The credentials and the URL cannot work together. See
            :meth:`check`.
        :returns: The manager.
        """
        forge = settings.forge
        ref = RepoRef(
            kind=forge.kind,
            base_url=forge.base_url,
            org=forge.org or "local",
            repo=forge.repo or "repo",
            default_branch=forge.default_branch,
            branch_prefix=forge.branch_prefix,
        )
        if token is None:
            token = settings.bitbucket_token if forge.kind == "bitbucket" else settings.github_token
        deploy_key = settings.forge_deploy_key
        extra_hosts = (
            settings.forge_known_hosts.get_secret_value() if settings.forge_known_hosts else ""
        )
        manager = cls(
            ref=ref,
            repo_url=repo_url_for(ref, forge.repo_url, ssh=deploy_key is not None),
            mirror_root=forge.mirror_root,
            worktree_root=forge.worktree_root,
            token=token,
            git_username=forge.git_username or GIT_USERNAMES.get(forge.kind, DEFAULT_GIT_USERNAME),
            committer_name=forge.committer_name,
            committer_email=forge.committer_email,
            deploy_key=deploy_key,
            known_hosts=shipped_known_hosts() + (extra_hosts.strip() + "\n" if extra_hosts else ""),
            key_dir=forge.mirror_root.parent / "keys",
        )
        manager.check()
        return manager

    def check(self) -> None:
        """Refuse a credential that cannot work with this URL, with a sentence.

        Three pairings fail in ways git reports badly. A deploy key beside an HTTPS URL is
        never used, and git then asks for a token that may not exist. A deploy key on
        Bitbucket Cloud can fetch and never push, because Cloud access keys are read only,
        so the cycle dies at its first push with a permissions error that reads like a
        wrong key. And an SSH URL on a forge whose API needs a token still needs that
        token for the pull request, which is a separate credential and not this one's
        business, so that case is left to the forge client.

        :raises ForgeAuthError: One of the first two pairings.
        """
        if self.deploy_key is None:
            return
        if not self.uses_ssh():
            raise ForgeAuthError(
                f"FORGE_DEPLOY_KEY is set, but the clone URL is {self.repo_url}, which is not "
                "SSH. Clear forge.repo_url so the key picks the SSH form, set it to the SSH "
                "form yourself, or remove the key."
            )
        if self.ref.kind == "bitbucket" and bitbucket_cloud(self.ref.base_url):
            raise ForgeAuthError(
                "Bitbucket Cloud access keys cannot push, so a deploy key cannot carry a "
                "cycle. Set a repository access token as BITBUCKET_TOKEN instead and remove "
                "FORGE_DEPLOY_KEY."
            )

    def uses_ssh(self) -> bool:
        """Report whether git reaches this repository over SSH.

        :returns: True for an SSH clone URL.
        """
        return uses_ssh(self.repo_url)

    @property
    def key_path(self) -> Path:
        """Return the private directory the key and the hosts file are written to.

        :returns: The path, which may not exist yet.
        """
        return self.key_dir / self.ref.mirror_name()

    def _ssh_env(self) -> dict[str, str]:
        """Write the deploy key for ssh and point git at it.

        The key is written once per manager, to a directory nobody else can read, and
        rewritten whenever its content changed, so a rotated secret takes effect on the
        next git command. The files are mode 0600 in a 0700 directory, which is what ssh
        insists on before it will read a key at all.

        :returns: ``GIT_SSH_COMMAND``, or an empty mapping when no deploy key is set.
        """
        if self.deploy_key is None or not self.uses_ssh():
            return {}
        root = self.key_path
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        root.chmod(0o700)
        key_text = self.deploy_key.get_secret_value().strip() + "\n"
        key_file = root / "id"
        hosts_file = root / "known_hosts"
        _write_private(key_file, key_text)
        _write_private(hosts_file, self.known_hosts or shipped_known_hosts())
        return {"GIT_SSH_COMMAND": ssh_command(key_file, hosts_file)}

    def close(self) -> None:
        """Remove the key directory, if one was written.

        The fleet calls this when it drops or rebuilds a project, so a removed or rotated
        deploy key does not linger on disk.
        """
        shutil.rmtree(self.key_path, ignore_errors=True)

    @property
    def mirror_path(self) -> Path:
        """Return the bare mirror directory for this repository.

        :returns: The path, which may not exist yet.
        """
        return self.mirror_root / self.ref.mirror_name()

    def base_ref(self) -> str:
        """Return the ref a new work branch starts from.

        :returns: The remote tracking ref of the default branch.
        """
        return f"refs/remotes/origin/{self.ref.default_branch}"

    def _needs_credentials(self) -> bool:
        """Report whether the clone URL needs a credential helper.

        A local path and an SSH URL both authenticate some other way, so a helper for
        either would ask for a password that nothing wants.

        :returns: True for an HTTP or HTTPS URL with a token configured.
        """
        return self.token is not None and self.repo_url.startswith(("http://", "https://"))

    def _git_env(self) -> dict[str, str]:
        """Build the extra environment one git command needs.

        The error names the variable that matches ``forge.kind``. A git failure here reads
        as a bad token, and the real cause is often a token in the other forge's variable.

        :raises ForgeAuthError: The configured token is empty.
        :returns: The token under :data:`TOKEN_ENV`, ``GIT_SSH_COMMAND`` for a deploy key,
            or an empty mapping.
        """
        if self.uses_ssh():
            return self._ssh_env()
        if not self._needs_credentials():
            return {}
        variable = TOKEN_VARIABLES.get(self.ref.kind, "")
        return {TOKEN_ENV: token_value(self.token, variable=variable)}

    def _auth_arguments(self) -> list[str]:
        """Build the ``-c`` arguments that wire the credential helper.

        :returns: The arguments, or an empty list when no credential is needed.
        """
        if not self._needs_credentials():
            return []
        return ["-c", f"credential.helper={credential_helper(self.git_username)}"]

    def _git(self, *arguments: str, cwd: Path | None = None) -> str:
        """Run one git command against the mirror or a worktree.

        :param arguments: The git arguments.
        :param cwd: The working directory. ``None`` uses the mirror.
        :returns: The standard output.
        """
        return run_git(
            [*self._auth_arguments(), *arguments],
            cwd=cwd if cwd is not None else self.mirror_path,
            env=self._git_env(),
        )

    def ensure_mirror(self) -> Path:
        """Create the bare mirror if it is absent, then refresh it.

        The refspec is the load bearing line. See the module docstring.

        :returns: The mirror path.
        """
        path = self.mirror_path
        if not (path / "HEAD").exists():
            path.mkdir(parents=True, exist_ok=True)
            run_git(["init", "--bare", "--quiet", str(path)])
            run_git(["remote", "add", "origin", self.repo_url], cwd=path)
            run_git(
                ["config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*"],
                cwd=path,
            )
            run_git(["config", "gc.auto", "0"], cwd=path)
        elif run_git(["remote", "get-url", "origin"], cwd=path) != self.repo_url:
            # Two projects on one repository share this mirror, and one of them may have
            # moved to SSH for a deploy key. The mirror follows whoever fetches, so the
            # credential this manager holds is the one git uses.
            LOGGER.info("the mirror for %s now fetches from %s", self.ref.slug(), self.repo_url)
            run_git(["remote", "set-url", "origin", self.repo_url], cwd=path)
        self.refresh()
        return path

    def probe(self) -> str:
        """Ask the remote for the default branch, with this manager's credential.

        This touches no mirror and no worktree. It is what the settings page runs when a
        person presses Check access, so a wrong token or a key the forge does not know
        shows up as one sentence there rather than at the first cycle.

        :raises GitError: The remote refused, or the default branch is not there.
        :returns: The sha the default branch points at.
        """
        output = run_git(
            [
                *self._auth_arguments(),
                "ls-remote",
                self.repo_url,
                f"refs/heads/{self.ref.default_branch}",
            ],
            env=self._git_env(),
        )
        if not output:
            raise GitError(
                f"{self.repo_url} answered, but holds no branch {self.ref.default_branch!r}"
            )
        return output.split()[0]

    def refresh(self) -> None:
        """Fetch the remote branches and prune the ones that went away.

        This prunes remote tracking refs only. A work branch lives under ``refs/heads/``,
        which this never touches.
        """
        self._git("remote", "update", "--prune")

    def collect_garbage(self) -> None:
        """Pack the shared object store.

        Call this under the queue lease and nowhere else. Worktrees of one mirror share
        the object store, and two concurrent collections corrupt it.
        """
        self._git("gc", "--quiet")

    def worktree_path(self, name: str) -> Path:
        """Return the working tree directory for one issue.

        :param name: The worktree name, normally the Jira issue key.
        :returns: The path, which may not exist yet.
        """
        return self.worktree_root / self.ref.mirror_name().removesuffix(".git") / name

    def _ref_exists(self, ref: str) -> bool:
        """Report whether the mirror holds one ref.

        :param ref: The full ref name, such as ``refs/heads/sodbreak/SOD-412``.
        :returns: True when the ref exists.
        """
        try:
            self._git("show-ref", "--verify", "--quiet", ref)
        except GitError:
            return False
        return True

    def _branch_exists(self, branch: str) -> bool:
        """Report whether the mirror already holds one local branch.

        :param branch: The branch name.
        :returns: True when the ref exists.
        """
        return self._ref_exists(f"refs/heads/{branch}")

    def add(self, name: str, branch: str) -> Workspace:
        """Create the working tree for one issue, on its work branch.

        The call is idempotent. A worker that restarts mid cycle finds its own worktree
        and keeps the work in it, rather than resetting the branch and losing commits.

        :param name: The worktree name, normally the Jira issue key.
        :param branch: The work branch.
        :raises ProtectedBranchError: The branch is the default branch or misses the prefix.
        :raises GitError: A directory is in the way, or git refused.
        :returns: The workspace.
        """
        guard_branch(branch, self.ref)
        self.ensure_mirror()
        branch = self._existing_stem(branch)
        path = self.worktree_path(name)
        if path.exists():
            return self._adopt(path, branch, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        if self._branch_exists(branch):
            self._git("worktree", "add", str(path), branch)
        elif self._ref_exists(f"refs/remotes/origin/{branch}"):
            # Origin already holds the branch and the mirror has no local copy, which is
            # what an ephemeral worker on a fresh mirror sees. Start from origin's tip rather
            # than from the default branch, or the first push would be refused.
            self._git("worktree", "add", "-b", branch, str(path), f"refs/remotes/origin/{branch}")
        else:
            self._git("worktree", "add", "-b", branch, str(path), self.base_ref())
        self.exclude_scratch(path)
        return Workspace(path=path, branch=branch, name=name)

    def _existing_stem(self, branch: str) -> str:
        """Pick the bare legacy branch over ``.../default`` when the legacy one exists.

        Git cannot hold ``refs/heads/x`` and ``refs/heads/x/default`` at the same time, one
        being a file and the other a directory of the same name. An issue that an older
        build already worked on under the bare name keeps it; a fresh issue gets the new
        shape. The engine writes the answer back onto the item.

        :param branch: The branch the caller asked for.
        :returns: The stem when the mirror or origin holds it, else the branch unchanged.
        """
        from sodbreak.models.work import DEFAULT_BRANCH_LEAF

        suffix = f"/{DEFAULT_BRANCH_LEAF}"
        if not branch.endswith(suffix):
            return branch
        stem = branch.removesuffix(suffix)
        if self._branch_exists(stem) or self._ref_exists(f"refs/remotes/origin/{stem}"):
            LOGGER.info("origin already holds %s, so the cycle works there", stem)
            return stem
        return branch

    def _adopt(self, path: Path, branch: str, name: str) -> Workspace:
        """Reuse a working tree that is already on disk.

        :param path: The existing directory.
        :param branch: The branch the caller expects.
        :param name: The worktree name.
        :raises GitError: The directory is not a worktree, or it sits on another branch.
        :returns: The workspace.
        """
        try:
            current = run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=path)
        except GitError as exc:
            raise GitError(
                f"{path} exists and is not a git worktree. Remove it, or pick another name."
            ) from exc
        if current != branch:
            raise GitError(
                f"{path} is on branch {current!r}, and this cycle wants {branch!r}. "
                "Remove the worktree first."
            )
        return Workspace(path=path, branch=branch, name=name)

    def exclude_scratch(self, path: Path) -> Path:
        """Keep the harness scratch directory out of every commit.

        The harness writes to :data:`SCRATCH_DIR` inside the working directory. Inside a
        git worktree that path would land in a commit. So this appends it to
        ``info/exclude`` rather than to the repository's own ``.gitignore``, because
        sodbreak must not commit a change it did not plan.

        git resolves ``info/exclude`` against the common directory, so one write covers
        every worktree of the mirror.

        :param path: A working tree.
        :returns: The exclude file that now holds the entry.
        """
        common = Path(
            run_git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=path)
        )
        exclude = common / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        lines = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
        if SCRATCH_DIR not in lines:
            lines.append(SCRATCH_DIR)
            exclude.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return exclude

    def refresh_branch(self, workspace: Workspace) -> str | None:
        """Move the work branch forward to the commit origin holds.

        This exists for one case. A person clones the repository, checks the work branch
        out, fixes what the agent could not, and pushes. The mirror fetches that commit
        into ``refs/remotes/origin/``, and nothing moves ``refs/heads/`` onto it. So the
        next cycle starts from the old commit and the pushed fix stays invisible. A later
        push then fails as a non fast forward, because an ordinary push carries no force.

        This moves the branch forward. :meth:`discard_branch` throws it away instead.

        The reset is hard, so it discards every uncommitted edit in the working tree. That
        is the promise rather than a side effect. The caller asked for the commit origin
        holds, and a half merged tree is not that commit. So
        :func:`~sodbreak.forges.base.guard_branch` runs first, exactly as it does in
        :meth:`commit` and :meth:`push`.

        The clean drops the ``-x`` on purpose. :meth:`exclude_scratch` wrote
        :data:`SCRATCH_DIR` into ``info/exclude``, and a plain ``clean -fd`` leaves an
        ignored path alone. So the harness scratch directory survives the refresh.

        :param workspace: The workspace holding the branch.
        :raises ProtectedBranchError: The branch is the default branch or misses the prefix.
        :raises GitError: git refused the reset or the clean.
        :returns: The new short sha, or ``None`` when origin holds no such branch.
        """
        branch = guard_branch(workspace.branch, self.ref)
        self.ensure_mirror()
        ref = f"refs/remotes/origin/{branch}"
        if not self._ref_exists(ref):
            LOGGER.info(
                "origin holds no branch %s, so the worktree at %s keeps what it has",
                branch,
                workspace.path,
            )
            return None
        run_git(["reset", "--hard", ref], cwd=workspace.path)
        run_git(["clean", "-fd"], cwd=workspace.path)
        sha = run_git(["rev-parse", "--short", "HEAD"], cwd=workspace.path)
        LOGGER.info("the branch %s now reads %s, which is what origin holds", branch, sha)
        return sha

    def discard_branch(self, workspace: Workspace) -> str:
        """Throw the work branch away and start it again from the default branch.

        This is the opposite of :meth:`refresh_branch`, and it exists for the opposite
        case. A cycle can leave a branch worse than it found it. A half applied plan step,
        an abandoned refactor, or three commits that solve the wrong problem all land on
        the work branch, and every later cycle builds on them. The refresh cannot help,
        because it moves the branch forward onto what origin holds for that same branch.
        A person needs the branch thrown away instead.

        So this resets onto :meth:`base_ref`, which is the most recent commit of the origin
        default branch. :meth:`commits` reads ``base_ref()..HEAD``, so the branch then
        correctly reports no commits and the next cycle starts clean.

        The reset is hard, so it discards every commit on the branch and every uncommitted
        edit in the working tree. That is the promise rather than a side effect.
        :func:`~sodbreak.forges.base.guard_branch` runs first, so the default branch is
        still refused by name.

        The clean drops the ``-x`` for the same reason :meth:`refresh_branch` does, so the
        harness scratch directory survives.

        The next push rewinds the branch behind the commit origin holds, so it is a non
        fast forward. See :meth:`push` and its lease.

        :param workspace: The workspace holding the branch.
        :raises ProtectedBranchError: The branch is the default branch or misses the prefix.
        :raises GitError: git refused the reset or the clean.
        :returns: The new short sha, which is the default branch tip.
        """
        branch = guard_branch(workspace.branch, self.ref)
        self.ensure_mirror()
        run_git(["reset", "--hard", self.base_ref()], cwd=workspace.path)
        run_git(["clean", "-fd"], cwd=workspace.path)
        sha = run_git(["rev-parse", "--short", "HEAD"], cwd=workspace.path)
        LOGGER.info(
            "the branch %s now reads %s, which is the tip of %s",
            branch,
            sha,
            self.ref.default_branch,
        )
        return sha

    def remove(self, workspace: Workspace) -> None:
        """Remove one working tree and leave the branch alone.

        The branch survives on purpose. A pull request points at it, and a reviewer needs
        it until the merge.

        :param workspace: The workspace to remove.
        """
        self._git("worktree", "remove", "--force", str(workspace.path))

    def prune(self) -> None:
        """Forget worktrees whose directories went away.

        A crashed worker leaves a registration behind. Without this, git refuses to
        create the same worktree again.
        """
        self._git("worktree", "prune")

    def commit(
        self,
        workspace: Workspace,
        message: str,
        *,
        stage_all: bool = True,
        allow_empty: bool = False,
    ) -> Commit | None:
        """Commit the working tree onto the work branch.

        Three parts of this are deliberate.

        The identity passes through ``git -c``, so the call changes no global and no
        repository configuration. A worker that ran this twice would otherwise leave state
        behind in the mirror.

        The hooks are disabled twice over. ``--no-verify`` skips the pre-commit and the
        commit message hooks, and ``core.hooksPath`` points at a path with no hook in it.
        A hook is a script inside the repository, and the agent can write one. It would
        then run on the host rather than inside the sandbox, which is the one place a
        sandboxed agent could reach out. So no hook from the target repository runs here.

        An empty commit returns ``None`` rather than raising. An Act run that changed
        nothing is a result the Observe stage judges, not an error.

        :param workspace: The workspace to commit.
        :param message: The message, from :func:`commit_message`.
        :param stage_all: Stage every change, including a new file. The harness scratch
            directory stays out, because :meth:`exclude_scratch` already excluded it.
        :param allow_empty: Write a commit even when nothing changed.
        :raises ProtectedBranchError: The branch is the default branch.
        :raises GitError: git refused the commit.
        :returns: The new commit, or ``None`` when nothing was staged.
        """
        guard_branch(workspace.branch, self.ref)
        if stage_all:
            run_git(["add", "--all"], cwd=workspace.path)
        staged = run_git(["diff", "--cached", "--name-only"], cwd=workspace.path)
        if not staged and not allow_empty:
            return None
        arguments = [
            "-c",
            f"user.name={self.committer_name}",
            "-c",
            f"user.email={self.committer_email}",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "--no-verify",
        ]
        if allow_empty:
            arguments.append("--allow-empty")
        arguments += ["--message", message]
        run_git(arguments, cwd=workspace.path)
        return self.head(workspace)

    def head(self, workspace: Workspace) -> Commit:
        """Read the commit the work branch points at.

        :param workspace: The workspace to read.
        :raises GitError: The branch holds no commit.
        :returns: The commit.
        """
        output = run_git(["log", "-1", f"--format={_COMMIT_TEMPLATE}"], cwd=workspace.path)
        found = _parse_commits(output)
        if not found:  # pragma: no cover - git exits non-zero first, so run_git raises instead
            raise GitError(f"the branch {workspace.branch} holds no commit")
        return found[0]

    def _origin_sha(self, branch: str) -> str | None:
        """Read the commit origin held for one branch when the mirror last fetched.

        :param branch: The branch name.
        :returns: The full sha, or ``None`` when origin holds no such branch.
        """
        ref = f"refs/remotes/origin/{branch}"
        if not self._ref_exists(ref):
            return None
        return self._git("rev-parse", ref)

    def push(self, workspace: Workspace, *, force: bool = False) -> str:
        """Push the work branch.

        This runs in platform code, not in the agent's shell, and that is the point. The
        harness lists ``git push`` among the commands it asks about, and an ask is a
        prompt rather than a boundary.

        A normal push carries no force, so git refuses a non fast forward. That is the
        right default, and every cycle except one uses it.

        :meth:`discard_branch` rewinds the branch behind the commit origin holds, so the
        push after a discard is a non fast forward and git refuses it. ``force`` covers
        that one case, and it sends a lease rather than a bare force::

            --force-with-lease=refs/heads/<branch>:<the sha origin held at the last fetch>

        So the push lands only while origin still holds the commit the operator chose to
        discard. A person who pushed a fix to that branch meanwhile wins the race, the push
        fails, and the cycle reports the refusal rather than destroying their work.

        A branch origin does not hold yet needs no lease, because the push creates it. So
        ``force`` falls back to a plain push in that case rather than inventing a sha.

        :param workspace: The workspace holding the branch.
        :param force: Send the lease, because the branch was discarded.
        :raises ProtectedBranchError: The branch is the default branch.
        :raises GitError: git refused the push, which includes a lost lease.
        :returns: The branch that was pushed.
        """
        branch = guard_branch(workspace.branch, self.ref)
        arguments = ["push"]
        if force:
            held = self._origin_sha(branch)
            if held is None:
                LOGGER.info("origin holds no branch %s, so this push needs no lease", branch)
            else:
                arguments.append(f"--force-with-lease=refs/heads/{branch}:{held}")
                LOGGER.info("the push of %s carries a lease on %s", branch, held)
        arguments += ["origin", f"refs/heads/{branch}:refs/heads/{branch}"]
        self._git(*arguments, cwd=workspace.path)
        return branch

    def commits(self, workspace: Workspace) -> list[Commit]:
        """List the commits the work branch added.

        One trap sits in the parse. Python counts the four separator characters as
        whitespace, so any bare ``strip`` or ``rstrip`` eats a separator. A commit with no
        message body then arrives with two fields rather than three, because the trailing
        separator went with the newline. So this reads the record with ``partition``,
        which gives an empty string for an absent field instead of raising.

        :param workspace: The workspace to read.
        :returns: The commits, oldest first.
        """
        output = run_git(
            ["log", "--reverse", f"--format={_COMMIT_TEMPLATE}", f"{self.base_ref()}..HEAD"],
            cwd=workspace.path,
        )
        return _parse_commits(output)

    # --- every branch of an issue -----------------------------------------------------

    def branch_tips(self, prefix: str | None = None) -> dict[str, str]:
        """Ask origin which work branches exist and what each points at.

        This touches no mirror and no worktree, the way :meth:`probe` does, so a periodic
        sweep over a project that nobody pushed to costs one network round trip and no
        clone. The caller compares the answer with what it stored last time and reads the
        log only for an issue whose tips moved.

        :param prefix: The branch prefix to list under. ``None`` uses the repository's.
        :returns: Branch name to the sha it points at, for every branch under the prefix.
        """
        prefix = self.ref.branch_prefix if prefix is None else prefix
        output = run_git(
            [
                *self._auth_arguments(),
                "ls-remote",
                "--heads",
                self.repo_url,
                f"refs/heads/{prefix}*",
            ],
            env=self._git_env(),
        )
        tips: dict[str, str] = {}
        for line in output.splitlines():
            sha, _, ref = line.partition("\t")
            name = ref.strip().removeprefix("refs/heads/")
            if sha and name:
                tips[name] = sha.strip()
        return tips

    def branch_commits(self, branch: str) -> list[Commit]:
        """List the commits one origin branch added, merged or not.

        The plain answer is what the branch holds beyond the default branch. The moment its
        pull request merges that answer is empty, and the week would forget the work, so a
        branch with nothing beyond the default branch is looked for on the default branch's
        first parent line: the merge commit whose second parent is the branch tip brought
        the branch in, and the range between its two parents is what the branch added. A
        squash merge leaves the branch unmerged in git's eyes, so the plain answer still
        holds for it. A fast forward merge leaves no merge commit and no way to tell the
        branch's commits from the default branch's, so such a branch reads as empty. A
        branch the forge deleted after the merge is not here at all; :meth:`issue_commits`
        finds it by the branch name in the merge commit's subject.

        Call :meth:`ensure_mirror` or :meth:`refresh` first, so the mirror holds what origin
        holds. Each commit carries the branch it was read from.

        :param branch: The branch name, as origin spells it.
        :returns: The commits, oldest first. Empty when the mirror holds no such branch.
        """
        ref = f"refs/remotes/origin/{branch}"
        if not self._ref_exists(ref):
            return []
        span = f"{self.base_ref()}..{ref}"
        output = self._git("log", "--reverse", f"--format={_COMMIT_TEMPLATE}", span)
        if not output.strip():
            merged = self._merged_span(ref)
            if merged is not None:
                output = self._git("log", "--reverse", f"--format={_COMMIT_TEMPLATE}", merged)
        return [commit.model_copy(update={"branch": branch}) for commit in _parse_commits(output)]

    def _merged_branches(self) -> dict[str, str]:
        """Read every branch a merge commit on the default branch says it merged.

        One ``rev-list`` along the first parent line, bounded by :data:`_MERGE_SEARCH_DEPTH`,
        and the subject of each merge parsed against :data:`_MERGE_SUBJECTS`. A branch merged
        more than once keeps the newest merge, which is the first one the walk meets.

        :returns: Branch name to the ``first_parent..second_parent`` range of its merge.
        """
        listed = self._git(
            "rev-list",
            "--first-parent",
            "--merges",
            f"--max-count={_MERGE_SEARCH_DEPTH}",
            f"--format=%P{_FIELD_SEPARATOR}%s",
            self.base_ref(),
        )
        merged: dict[str, str] = {}
        for line in listed.splitlines():
            if line.startswith("commit ") or _FIELD_SEPARATOR not in line:
                continue
            parents, _, subject = line.partition(_FIELD_SEPARATOR)
            shas = parents.split()
            if len(shas) < 2:
                continue
            for pattern in _MERGE_SUBJECTS:
                match = pattern.match(subject.strip())
                if match:
                    merged.setdefault(match.group(1), f"{shas[0]}..{shas[1]}")
                    break
        return merged

    def _merged_span(self, ref: str) -> str | None:
        """Find the range a merged branch added, from the merge commit that brought it in.

        :param ref: The branch's remote tracking ref.
        :returns: ``first_parent..second_parent`` of the merge commit on the default
            branch's first parent line whose second parent is the branch tip, or ``None``
            when no such merge exists, which a fast forward leaves behind.
        """
        tip = self._git("rev-parse", ref)
        listed = self._git(
            "rev-list",
            "--first-parent",
            "--merges",
            "--parents",
            f"--max-count={_MERGE_SEARCH_DEPTH}",
            self.base_ref(),
        )
        for line in listed.splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[2] == tip:
                return f"{parts[1]}..{parts[2]}"
        return None

    def issue_commits(self, issue_key: str) -> list[Commit]:
        """List every commit on every branch of one issue, whoever made it.

        The branches are the ones :func:`~sodbreak.models.work.is_issue_branch` accepts
        under the repository's prefix: the one sodbreak works on, the bare legacy one, and
        any a person pushed beside them. A commit that sits on two branches is listed once,
        on the first branch in this order: ``/default``, the bare stem, then the rest by
        name. The weekly summary reads this before it writes the comment.

        This refreshes the mirror, so the answer is what origin holds now.

        :param issue_key: The Jira issue key.
        :returns: The commits, oldest first by author date.
        """
        from sodbreak.models.work import DEFAULT_BRANCH_LEAF, is_issue_branch

        self.ensure_mirror()
        prefix = self.ref.branch_prefix
        stem = f"{prefix}{issue_key.lower()}"
        listed = self._git(
            "for-each-ref", "--format=%(refname:strip=3)", f"refs/remotes/origin/{prefix}"
        )
        branches = [
            name
            for name in listed.splitlines()
            if name and is_issue_branch(name, issue_key, prefix)
        ]
        # A branch the forge deleted after its merge is gone from origin, and its merge
        # commit on the default branch still names it. Those read through the merge.
        gone = {
            name: span
            for name, span in self._merged_branches().items()
            if name not in branches and is_issue_branch(name, issue_key, prefix)
        }

        def rank(name: str) -> tuple[int, str]:
            if name == f"{stem}/{DEFAULT_BRANCH_LEAF}":
                return (0, name)
            if name == stem:
                return (1, name)
            return (2, name)

        seen: set[str] = set()
        found: list[Commit] = []
        for name in sorted(branches, key=rank):
            for commit in self.branch_commits(name):
                if commit.sha in seen:
                    continue
                seen.add(commit.sha)
                found.append(commit)
        for name in sorted(gone, key=rank):
            output = self._git("log", "--reverse", f"--format={_COMMIT_TEMPLATE}", gone[name])
            for commit in _parse_commits(output):
                if commit.sha in seen:
                    continue
                seen.add(commit.sha)
                found.append(commit.model_copy(update={"branch": name, "branch_deleted": True}))
        floor = datetime.min.replace(tzinfo=UTC)
        found.sort(key=lambda commit: commit.authored_at or floor)
        return found

    # --- the rebase --------------------------------------------------------------------

    def foreign_commits(self, workspace: Workspace) -> list[Commit]:
        """List the commits origin holds on the work branch that the worktree lacks.

        A person who cloned the repository, committed on the work branch, and pushed left
        commits the worktree never saw. The mirror fetched them into
        ``refs/remotes/origin/``, and this reads what sits there beyond the local tip. The
        rebase ask reports each one by author, so the weekly summary can say a person's
        own commit rode along.

        Call :meth:`refresh` first, or this reads what the mirror held at its last fetch.

        :param workspace: The workspace holding the branch.
        :returns: The commits, oldest first. Empty when origin holds no such branch or
            nothing beyond the worktree.
        """
        ref = f"refs/remotes/origin/{workspace.branch}"
        if not self._ref_exists(ref):
            return []
        output = run_git(
            ["log", "--reverse", f"--format={_COMMIT_TEMPLATE}", f"HEAD..{ref}"],
            cwd=workspace.path,
        )
        return _parse_commits(output)

    def fast_forward(self, workspace: Workspace) -> str | None:
        """Move the work branch forward onto the commit origin holds, keeping local commits.

        This differs from :meth:`refresh_branch` in one way that matters for a rebase. The
        refresh resets hard, so a local commit origin lacks would be thrown away. This
        merges fast forward only, so a worktree that holds a commit origin lacks refuses
        rather than losing it. A rebase that found such a worktree has nothing safe to do,
        and the refusal says so.

        :param workspace: The workspace holding the branch.
        :raises ProtectedBranchError: The branch is the default branch or misses the prefix.
        :raises GitError: The worktree holds a commit origin lacks, so no fast forward
            exists, or git refused.
        :returns: The new short sha, or ``None`` when origin holds no such branch.
        """
        branch = guard_branch(workspace.branch, self.ref)
        ref = f"refs/remotes/origin/{branch}"
        if not self._ref_exists(ref):
            return None
        try:
            run_git(["merge", "--ff-only", ref], cwd=workspace.path)
        except GitError as exc:
            raise GitError(
                f"the worktree of {branch} holds a commit origin lacks, so it cannot fast "
                f"forward onto what origin holds. Push or discard that commit first. {exc}"
            ) from exc
        sha = run_git(["rev-parse", "--short", "HEAD"], cwd=workspace.path)
        LOGGER.info("the branch %s fast forwarded to %s, which is what origin holds", branch, sha)
        return sha

    def rebase_onto_base(self, workspace: Workspace) -> list[str]:
        """Start rebasing the work branch onto the default branch.

        A clean rebase finishes here. One that conflicts stops at the first conflicting
        commit and returns the files in conflict, with the rebase left in progress for
        :meth:`rebase_continue` or :meth:`rebase_abort` to finish. No editor opens, because
        the rebase keeps every message as it is.

        :param workspace: The workspace holding the branch.
        :raises ProtectedBranchError: The branch is the default branch or misses the prefix.
        :raises GitError: git refused for a reason other than a conflict.
        :returns: The conflicted files, in name order. Empty means the rebase finished.
        """
        guard_branch(workspace.branch, self.ref)
        self.ensure_mirror()
        return self._rebase_step(workspace, ["rebase", self.base_ref()])

    def conflicted_files(self, workspace: Workspace) -> list[str]:
        """List the files a rebase in progress left in conflict.

        :param workspace: The workspace holding the branch.
        :returns: The paths, relative to the worktree, in name order.
        """
        output = run_git(["diff", "--name-only", "--diff-filter=U"], cwd=workspace.path)
        return sorted(line for line in output.splitlines() if line.strip())

    def rebase_in_progress(self, workspace: Workspace) -> bool:
        """Report whether the worktree sits in the middle of a rebase.

        :param workspace: The workspace holding the branch.
        :returns: True while a rebase waits on a continue or an abort.
        """
        for name in ("rebase-merge", "rebase-apply"):
            path = run_git(["rev-parse", "--git-path", name], cwd=workspace.path)
            if (workspace.path / path).exists():
                return True
        return False

    def rebase_continue(self, workspace: Workspace) -> list[str]:
        """Stage every resolution and carry the rebase on to the next commit.

        A conflict marker left in a file refuses the continue here, before anything is
        staged. ``git add`` would otherwise take the marked file as resolved and the rebase
        would commit the markers, which is the one outcome worse than an abandoned rebase.

        :param workspace: The workspace holding the branch.
        :raises GitError: A conflicted file still holds a marker, or git refused for a
            reason other than a further conflict.
        :returns: The files the next commit left in conflict. Empty means the rebase
            finished.
        """
        marked = [
            path
            for path in self.conflicted_files(workspace)
            if _holds_conflict_markers(workspace.path / path)
        ]
        if marked:
            raise GitError(f"conflict markers remain in {', '.join(marked)}")
        run_git(["add", "--all"], cwd=workspace.path)
        return self._rebase_step(workspace, ["rebase", "--continue"])

    def rebase_abort(self, workspace: Workspace) -> None:
        """Abandon a rebase in progress and put the branch back where it was.

        :param workspace: The workspace holding the branch.
        :raises GitError: No rebase is in progress, or git refused.
        """
        run_git(["rebase", "--abort"], cwd=workspace.path)
        LOGGER.info("the rebase of %s was abandoned, and the branch is as it was", workspace.branch)

    def _rebase_step(self, workspace: Workspace, arguments: list[str]) -> list[str]:
        """Run one rebase command and read what it left in conflict.

        The identity and the hook path travel the way :meth:`commit` sends them, because a
        rebase rewrites every commit and git needs a committer for each. The editor is
        ``true``, so no message prompt can hang an unattended worker.

        :param workspace: The workspace holding the branch.
        :param arguments: The git arguments, starting with ``rebase``.
        :raises GitError: git refused for a reason other than a conflict.
        :returns: The conflicted files. Empty means the rebase finished.
        """
        command = [
            "-c",
            f"user.name={self.committer_name}",
            "-c",
            f"user.email={self.committer_email}",
            "-c",
            "core.hooksPath=/dev/null",
            *arguments,
        ]
        try:
            run_git(command, cwd=workspace.path, env={"GIT_EDITOR": "true"})
        except GitError:
            conflicts = self.conflicted_files(workspace)
            if conflicts or self.rebase_in_progress(workspace):
                LOGGER.info(
                    "the rebase of %s stopped on %d conflicted file(s)",
                    workspace.branch,
                    len(conflicts),
                )
                return conflicts or ["(a commit stopped the rebase with no file in conflict)"]
            raise
        return []

    def diff(self, workspace: Workspace) -> str:
        """Return the change the work branch made, as a patch.

        The cycle writes this to the blob store, so a reviewer can read what one cycle
        did without a checkout.

        :param workspace: The workspace to read.
        :returns: A unified diff. An empty string means the branch changed nothing.
        """
        return run_git(["diff", f"{self.base_ref()}...HEAD"], cwd=workspace.path)

    def changed_files(self, workspace: Workspace) -> list[str]:
        """List the files the work branch changed.

        :param workspace: The workspace to read.
        :returns: The paths, relative to the working tree root.
        """
        output = run_git(
            ["diff", "--name-only", f"{self.base_ref()}...HEAD"],
            cwd=workspace.path,
        )
        return [line for line in output.splitlines() if line]

    def is_dirty(self, workspace: Workspace) -> bool:
        """Report whether the working tree holds uncommitted changes.

        The Act stage checks this after a run. An agent that edited files and committed
        nothing produced no pull request, and that is a failure worth naming.

        :param workspace: The workspace to read.
        :returns: True when a tracked file differs or an untracked file appeared.
        """
        return bool(run_git(["status", "--porcelain"], cwd=workspace.path))
