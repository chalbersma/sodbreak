"""Git forges: the pull request API, and the git working trees.

:mod:`sodbreak.forges.base` holds the contract. :mod:`sodbreak.forges.github` and
:mod:`sodbreak.forges.bitbucket` implement it, and :func:`forge_for` picks one from
``forge.kind``. :mod:`sodbreak.forges.workspace` owns every git operation, because both
forges speak the same git.

The human gate lives here. The agent commits, platform code pushes, and a person reviews
the pull request. :func:`sodbreak.forges.base.guard_branch` refuses the default branch by
name, and no prompt reaches it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sodbreak.forges.base import (
    Forge,
    ForgeAuthError,
    ForgeError,
    ForgeNotFoundError,
    ProtectedBranchError,
    PullRequest,
    PullRequestRequest,
    RepoRef,
    guard_branch,
)
from sodbreak.forges.bitbucket import BitbucketForge
from sodbreak.forges.github import GitHubForge
from sodbreak.forges.workspace import (
    Commit,
    GitError,
    Workspace,
    WorkspaceManager,
    commit_message,
)

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    import httpx

    from sodbreak.config import Settings

__all__ = [
    "BitbucketForge",
    "Commit",
    "Forge",
    "ForgeAuthError",
    "ForgeError",
    "ForgeNotFoundError",
    "GitError",
    "GitHubForge",
    "ProtectedBranchError",
    "PullRequest",
    "PullRequestRequest",
    "RepoRef",
    "Workspace",
    "WorkspaceManager",
    "commit_message",
    "forge_for",
    "guard_branch",
]


def forge_for(settings: Settings, *, client: httpx.AsyncClient | None = None) -> Forge:
    """Build the forge that ``forge.kind`` names.

    :param settings: The resolved settings.
    :param client: An HTTP client to use instead of a new one.
    :raises ForgeError: ``forge.kind`` names no implementation.
    :raises ForgeAuthError: The matching token is absent.
    :returns: The forge.
    """
    builders = {
        GitHubForge.kind: GitHubForge.from_settings,
        BitbucketForge.kind: BitbucketForge.from_settings,
    }
    builder = builders.get(settings.forge.kind)
    if builder is None:
        known = ", ".join(sorted(builders))
        raise ForgeError(f"forge.kind is {settings.forge.kind!r}. Known kinds: {known}")
    return builder(settings, client=client)
