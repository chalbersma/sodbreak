"""The GitHub implementation of the forge contract.

Three calls cover what the loop needs. Open a pull request, read one, and comment on one.
GitHub serves the comment from its issues API, because every pull request is also an
issue. That is the one place the path does not read the way a person would guess.

The plan noted a ``github`` extra in the harness that wraps GitHub's remote MCP server.
This module does not use it. Bitbucket needs an HTTP implementation anyway, and one
contract with two HTTP implementations beats one MCP path plus one HTTP path. The extra
also carries its own prompt injection warning, because its results hold text from anyone
who can open an issue.

:var API_ROOT: The hosted API, used when ``forge.base_url`` is empty.
:var API_VERSION: The API version header GitHub asks every client to send.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar

from sodbreak.forges.base import (
    TOKEN_VARIABLES,
    PullRequest,
    PullRequestRequest,
    RepoRef,
    guard_branch,
    token_value,
)
from sodbreak.forges.http import JsonClient

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    import httpx
    from pydantic import SecretStr

    from sodbreak.config import Settings

__all__ = ["API_ROOT", "API_VERSION", "GitHubForge"]

#: The hosted API root. GitHub Enterprise Server uses ``forge.base_url`` instead.
API_ROOT = "https://api.github.com"

#: GitHub asks every client to pin an API version. An unpinned client gets the newest one,
#: which may change a field name under a running worker.
API_VERSION = "2022-11-28"


@dataclass(slots=True)
class GitHubForge:
    """Open, read, and comment on a GitHub pull request.

    :ivar ref: The repository.
    :ivar token: The credential. The token needs no merge rights, because a person merges
        every pull request this opens.
    :ivar http: The JSON client. A test injects one, or respx intercepts the default.
    """

    kind: ClassVar[str] = "github"

    ref: RepoRef
    token: SecretStr | None = None
    http: JsonClient = field(init=False)
    client: httpx.AsyncClient | None = None

    def __post_init__(self) -> None:
        """Build the JSON client with the authorization header in place.

        :raises ForgeAuthError: No GitHub token is configured, or the configured one is
            empty. The message names :data:`~sodbreak.forges.base.TOKEN_VARIABLES`, because
            a Bitbucket token in the environment produces the identical symptom.
        """
        token = token_value(self.token, variable=TOKEN_VARIABLES[self.kind])
        self.http = JsonClient(
            base_url=self.ref.base_url or API_ROOT,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": API_VERSION,
                "Authorization": f"Bearer {token}",
            },
            client=self.client,
        )

    @classmethod
    def from_settings(
        cls, settings: Settings, *, client: httpx.AsyncClient | None = None
    ) -> GitHubForge:
        """Build the forge from the resolved settings.

        :param settings: The resolved settings.
        :param client: An HTTP client to use instead of a new one.
        :raises ForgeAuthError: No GitHub token is configured.
        :returns: The forge.
        """
        forge = settings.forge
        ref = RepoRef(
            kind="github",
            base_url=forge.base_url,
            org=forge.org,
            repo=forge.repo,
            default_branch=forge.default_branch,
            branch_prefix=forge.branch_prefix,
        )
        return cls(ref=ref, token=settings.github_token, client=client)

    def _repo_path(self, suffix: str) -> str:
        """Build a path under the repository.

        :param suffix: The part after ``/repos/<org>/<repo>``.
        :returns: The path.
        """
        return f"/repos/{self.ref.slug()}{suffix}"

    @staticmethod
    def _parse(payload: dict[str, Any]) -> PullRequest:
        """Read a GitHub pull request object.

        :param payload: The decoded JSON object.
        :returns: The pull request.
        """
        head = payload.get("head") or {}
        base = payload.get("base") or {}
        return PullRequest(
            number=int(payload["number"]),
            url=payload.get("html_url", ""),
            title=payload.get("title", ""),
            state=str(payload.get("state", "open")).lower(),
            source_branch=head.get("ref", ""),
            target_branch=base.get("ref", ""),
            draft=bool(payload.get("draft", False)),
        )

    async def open_pull_request(self, request: PullRequestRequest) -> PullRequest:
        """Open one pull request.

        :param request: The title, the body, and the two branches.
        :raises ProtectedBranchError: The source branch is protected or misses the prefix.
        :raises ForgeError: GitHub refused the call.
        :returns: The opened pull request.
        """
        guard_branch(request.source_branch, self.ref)
        payload = await self.http.request(
            "POST",
            self._repo_path("/pulls"),
            payload={
                "title": request.title,
                "body": request.body,
                "head": request.source_branch,
                "base": request.target_branch,
                "draft": request.draft,
            },
            what=f"opening a pull request on {self.ref.slug()}",
        )
        return self._parse(payload)

    async def get_pull_request(self, number: int) -> PullRequest:
        """Read one pull request.

        :param number: The pull request number.
        :raises ForgeNotFoundError: No pull request carries that number.
        :returns: The pull request.
        """
        payload = await self.http.request(
            "GET",
            self._repo_path(f"/pulls/{number}"),
            what=f"reading pull request {number} on {self.ref.slug()}",
        )
        return self._parse(payload)

    async def repository(self) -> str:
        """Read the repository, to prove the token reaches it.

        :raises ForgeError: The token cannot see the repository, or it does not exist.
        :returns: The repository's full name, as the forge spells it.
        """
        payload = await self.http.request(
            "GET", self._repo_path(""), what=f"reading repository {self.ref.slug()}"
        )
        return str(payload.get("full_name") or self.ref.slug())

    async def comment(self, number: int, body: str) -> str:
        """Add one comment to a pull request.

        The path says ``issues`` rather than ``pulls``, and that is not a mistake. Every
        GitHub pull request is also an issue, and the pull request comment endpoint posts
        a review comment against a diff line instead.

        :param number: The pull request number.
        :param body: The comment text, as markdown.
        :returns: The comment id, as a string.
        """
        payload = await self.http.request(
            "POST",
            self._repo_path(f"/issues/{number}/comments"),
            payload={"body": body},
            what=f"commenting on pull request {number} on {self.ref.slug()}",
        )
        return str(payload.get("id", ""))

    async def close(self) -> None:
        """Release the HTTP connections."""
        await self.http.close()
