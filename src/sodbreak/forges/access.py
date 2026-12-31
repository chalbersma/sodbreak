"""Which credential reaches the repository, said once so three readers agree.

A project reaches its repository twice. git fetches and pushes, over HTTPS with a token or
over SSH with a deploy key. The forge API opens the pull request, with a token and nothing
else. The credential for each can come from the platform environment or from the project's
own secret store, and an owner reading the settings page wants to know which, without
decoding a table of variable names.

:class:`ForgeAccess` is that answer. The project settings page renders it as two rows with
a badge each, the command line prints it, and the worker preflight reads its warnings so a
pairing that cannot work sets the project aside with the sentence rather than failing at the
first fetch. All three read the same object, so they cannot disagree.
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from sodbreak.forges.base import ForgeAuthError, RepoRef, bitbucket_cloud
from sodbreak.forges.workspace import GitError, WorkspaceManager, repo_url_for, uses_ssh

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Collection

    from sodbreak.config import Settings

__all__ = ["ForgeAccess", "probe_api", "probe_git", "token_secret_name"]


def probe_git(settings: Settings) -> str:
    """Prove the git credential reaches the repository.

    The key, when there is one, is written to a temporary directory and removed again, so
    the web process can run this on a read only root filesystem and leaves nothing behind.

    :param settings: The project's own settings.
    :raises ForgeAuthError: The credentials and the URL cannot work together.
    :raises GitError: The remote refused.
    :returns: The sha the default branch points at.
    """
    manager = WorkspaceManager.from_settings(settings)
    scratch = Path(tempfile.mkdtemp(prefix="sodbreak-probe-"))
    try:
        return replace(manager, key_dir=scratch).probe()
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def probe_api(settings: Settings) -> str:
    """Prove the API token reaches the repository.

    :param settings: The project's own settings.
    :raises ForgeError: The token is absent, or the forge refused.
    :returns: The repository's full name, as the forge spells it.
    """
    from sodbreak.forges import forge_for

    async def read() -> str:
        forge = forge_for(settings)
        try:
            return await forge.repository()
        finally:
            await forge.close()

    return asyncio.run(read())


def token_secret_name(kind: str) -> str:
    """Return the project secret name that carries the forge token for one kind.

    :param kind: ``forge.kind``.
    :returns: ``BITBUCKET_TOKEN`` or ``GITHUB_TOKEN``.
    """
    return "BITBUCKET_TOKEN" if kind == "bitbucket" else "GITHUB_TOKEN"


@dataclass(frozen=True, slots=True)
class ForgeAccess:
    """How one project reaches its repository.

    :ivar transport: ``ssh``, ``https``, or ``local`` for a path on disk.
    :ivar clone_url: What git clones.
    :ivar git_credential: What git authenticates with, as a phrase: ``project deploy
        key``, ``platform token``, ``the host's own ssh``, ``none``, or ``none needed``.
    :ivar git_source: ``project``, ``platform``, or ``none``. The badge reads this.
    :ivar api_credential: What the forge API authenticates with: ``project token``,
        ``platform token``, or ``none``.
    :ivar api_source: ``project``, ``platform``, or ``none``.
    :ivar warnings: Every reason this cannot work, each a sentence. Empty means it can.
    """

    transport: str
    clone_url: str
    git_credential: str
    git_source: str
    api_credential: str
    api_source: str
    warnings: tuple[str, ...] = ()

    def ok(self) -> bool:
        """Say whether a cycle can fetch, push, and open a pull request.

        :returns: True when there is no warning.
        """
        return not self.warnings

    @classmethod
    def resolve(cls, settings: Settings, project_secrets: Collection[str]) -> ForgeAccess:
        """Work out the picture for one project.

        :param settings: The project's own settings, as :meth:`Settings.for_project`
            derives them, so a project secret has already replaced the platform value.
        :param project_secrets: The names the project's secret store holds. They say which
            values came from the project rather than the environment.
        :returns: The picture.
        """
        forge = settings.forge
        token_name = token_secret_name(forge.kind)
        token = settings.bitbucket_token if forge.kind == "bitbucket" else settings.github_token
        token_source = (
            "project" if token_name in project_secrets else "platform" if token else "none"
        )
        key = settings.forge_deploy_key
        key_source = (
            "project" if "FORGE_DEPLOY_KEY" in project_secrets else "platform" if key else "none"
        )
        warnings: list[str] = []

        ref = RepoRef(
            kind=forge.kind,
            base_url=forge.base_url,
            org=forge.org or "local",
            repo=forge.repo or "repo",
            default_branch=forge.default_branch,
            branch_prefix=forge.branch_prefix,
        )
        try:
            clone_url = repo_url_for(ref, forge.repo_url, ssh=key is not None)
        except GitError as exc:
            clone_url = ""
            warnings.append(str(exc))

        if uses_ssh(clone_url):
            transport = "ssh"
        elif clone_url.startswith(("http://", "https://")):
            transport = "https"
        else:
            transport = "local"

        if transport == "ssh":
            if key is not None:
                git_credential, git_source = f"{key_source} deploy key", key_source
            else:
                git_credential, git_source = "the host's own ssh", "none"
                warnings.append(
                    "The clone URL is SSH and no deploy key is set, so git uses whatever ssh "
                    "the host supplies. Set FORGE_DEPLOY_KEY, or use an HTTPS URL with a token."
                )
        elif transport == "https":
            if token is not None:
                git_credential, git_source = f"{token_source} token", token_source
            else:
                git_credential, git_source = "none", "none"
                warnings.append(
                    f"No {forge.kind} token is set, so git cannot fetch a private repository "
                    f"or push at all. Set {token_name} on this project or in the environment."
                )
        else:
            git_credential, git_source = "none needed", "none"

        if key is not None and transport != "ssh" and clone_url:
            warnings.append(
                f"FORGE_DEPLOY_KEY is set, but the clone URL is {clone_url}, which is not SSH. "
                "Clear forge.repo_url so the key picks the SSH form, or remove the key."
            )
        if key is not None and forge.kind == "bitbucket" and bitbucket_cloud(forge.base_url):
            warnings.append(
                "Bitbucket Cloud access keys cannot push, so a deploy key cannot carry a "
                f"cycle. Set a repository access token as {token_name} instead."
            )

        if token is not None:
            api_credential, api_source = f"{token_source} token", token_source
        else:
            api_credential, api_source = "none", "none"
            if transport != "local":
                warnings.append(
                    f"No {forge.kind} token is set, so no pull request can be opened. A "
                    f"deploy key covers git alone. Set {token_name} on this project or in the "
                    "environment."
                )

        return cls(
            transport=transport,
            clone_url=clone_url,
            git_credential=git_credential,
            git_source=git_source,
            api_credential=api_credential,
            api_source=api_source,
            warnings=tuple(warnings),
        )

    def require(self) -> None:
        """Raise the first warning as an error.

        :raises ForgeAuthError: The picture holds a warning.
        """
        if self.warnings:
            raise ForgeAuthError(self.warnings[0])
