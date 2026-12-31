"""The Bitbucket implementation of the forge contract, for Cloud and for Data Center.

One class covers both products, because the difference is mechanical. The path prefix
differs, the request body differs, and the response field names differ. Nothing else
does.

| What | Cloud | Data Center |
| --- | --- | --- |
| Prefix | ``/2.0/repositories/<org>/<repo>`` | ``/rest/api/1.0/projects/<org>/repos/<repo>`` |
| Collection | ``pullrequests`` | ``pull-requests`` |
| Source branch | ``source.branch.name`` | ``fromRef.id``, a full ref |
| Body field | ``description`` | ``description`` |
| Comment body | ``content.raw`` | ``text`` |
| Web URL | ``links.html.href`` | ``links.self[0].href`` |
| Draft | not supported | ``draft`` in the body |

:attr:`BitbucketForge.cloud` picks the dialect, through
:func:`~sodbreak.forges.base.bitbucket_cloud`. An empty ``forge.base_url`` means Cloud,
because Data Center always has a host name of its own. A base URL naming ``bitbucket.org``
means Cloud too. That name serves git and the web site rather than the API, so this module
sends every Cloud request to :data:`CLOUD_ROOT` and ignores the configured host.

``forge.org`` carries a different thing on each product. Cloud wants the workspace id, and
Data Center wants the project key. :func:`~sodbreak.forges.workspace.repo_url_for` reads
the same field, and Data Center serves git from ``/scm/<project>``.

One note on the credential. This module sends a bearer token, which suits a Data Center
HTTP access token and a Bitbucket Cloud API token. A Cloud app password needs basic
authentication instead, and ``possible_todo.md`` records that gap.

:var CLOUD_ROOT: The hosted Bitbucket Cloud API.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar

from sodbreak.forges.base import (
    TOKEN_VARIABLES,
    PullRequest,
    PullRequestRequest,
    RepoRef,
    bitbucket_cloud,
    guard_branch,
    token_value,
)
from sodbreak.forges.http import JsonClient

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    import httpx
    from pydantic import SecretStr

    from sodbreak.config import Settings

__all__ = ["CLOUD_ROOT", "BitbucketForge"]

#: The hosted Cloud API root. Data Center uses ``forge.base_url``.
CLOUD_ROOT = "https://api.bitbucket.org"


@dataclass(slots=True)
class BitbucketForge:
    """Open, read, and comment on a Bitbucket pull request.

    :ivar ref: The repository. On Data Center, ``org`` is the project key.
    :ivar token: The credential.
    :ivar http: The JSON client. A test injects one, or respx intercepts the default.
    """

    kind: ClassVar[str] = "bitbucket"

    ref: RepoRef
    token: SecretStr | None = None
    http: JsonClient = field(init=False)
    client: httpx.AsyncClient | None = None

    def __post_init__(self) -> None:
        """Build the JSON client with the authorization header in place.

        Cloud always talks to :data:`CLOUD_ROOT`, even when ``forge.base_url`` names
        ``bitbucket.org``. That name serves git and the web site, and it serves no API. So
        a configured Cloud host is a site name rather than an API root, and honoring it
        would send every ``/2.0/`` path to a web server.

        :raises ForgeAuthError: No Bitbucket token is configured, or the configured one is
            empty. The message names :data:`~sodbreak.forges.base.TOKEN_VARIABLES`, because
            a GitHub token in the environment produces the identical symptom.
        """
        token = token_value(self.token, variable=TOKEN_VARIABLES[self.kind])
        self.http = JsonClient(
            base_url=CLOUD_ROOT if self.cloud else self.ref.base_url,
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {token}",
            },
            client=self.client,
        )

    @classmethod
    def from_settings(
        cls, settings: Settings, *, client: httpx.AsyncClient | None = None
    ) -> BitbucketForge:
        """Build the forge from the resolved settings.

        :param settings: The resolved settings.
        :param client: An HTTP client to use instead of a new one.
        :raises ForgeAuthError: No Bitbucket token is configured.
        :returns: The forge.
        """
        forge = settings.forge
        ref = RepoRef(
            kind="bitbucket",
            base_url=forge.base_url,
            org=forge.org,
            repo=forge.repo,
            default_branch=forge.default_branch,
            branch_prefix=forge.branch_prefix,
        )
        return cls(ref=ref, token=settings.bitbucket_token, client=client)

    @property
    def cloud(self) -> bool:
        """Report which Bitbucket product this talks to.

        :returns: True for Bitbucket Cloud. False for Data Center.
        """
        return bitbucket_cloud(self.ref.base_url)

    def _pull_requests_path(self, suffix: str = "") -> str:
        """Build the pull request collection path for this product.

        :param suffix: The part after the collection, such as ``/42/comments``.
        :returns: The path.
        """
        if self.cloud:
            return f"/2.0/repositories/{self.ref.slug()}/pullrequests{suffix}"
        return f"/rest/api/1.0/projects/{self.ref.org}/repos/{self.ref.repo}/pull-requests{suffix}"

    def _parse(self, payload: dict[str, Any]) -> PullRequest:
        """Read a Bitbucket pull request object from either product.

        :param payload: The decoded JSON object.
        :returns: The pull request.
        """
        state = str(payload.get("state", "OPEN")).lower()
        if self.cloud:
            source = (payload.get("source") or {}).get("branch") or {}
            target = (payload.get("destination") or {}).get("branch") or {}
            links = payload.get("links") or {}
            url = (links.get("html") or {}).get("href", "")
            return PullRequest(
                number=int(payload["id"]),
                url=url,
                title=payload.get("title", ""),
                state=state,
                source_branch=source.get("name", ""),
                target_branch=target.get("name", ""),
            )
        self_links = (payload.get("links") or {}).get("self") or [{}]
        return PullRequest(
            number=int(payload["id"]),
            url=self_links[0].get("href", ""),
            title=payload.get("title", ""),
            state=state,
            source_branch=(payload.get("fromRef") or {}).get("displayId", ""),
            target_branch=(payload.get("toRef") or {}).get("displayId", ""),
            draft=bool(payload.get("draft", False)),
        )

    def _open_payload(self, request: PullRequestRequest) -> dict[str, Any]:
        """Build the request body for this product.

        :param request: The title, the body, and the two branches.
        :returns: The JSON body.
        """
        if self.cloud:
            return {
                "title": request.title,
                "description": request.body,
                "source": {"branch": {"name": request.source_branch}},
                "destination": {"branch": {"name": request.target_branch}},
            }
        return {
            "title": request.title,
            "description": request.body,
            "draft": request.draft,
            "fromRef": {"id": f"refs/heads/{request.source_branch}"},
            "toRef": {"id": f"refs/heads/{request.target_branch}"},
        }

    async def open_pull_request(self, request: PullRequestRequest) -> PullRequest:
        """Open one pull request.

        :param request: The title, the body, and the two branches.
        :raises ProtectedBranchError: The source branch is protected or misses the prefix.
        :raises ForgeError: Bitbucket refused the call.
        :returns: The opened pull request.
        """
        guard_branch(request.source_branch, self.ref)
        payload = await self.http.request(
            "POST",
            self._pull_requests_path(),
            payload=self._open_payload(request),
            what=f"opening a pull request on {self.ref.slug()}",
        )
        return self._parse(payload)

    async def get_pull_request(self, number: int) -> PullRequest:
        """Read one pull request.

        :param number: The pull request id.
        :raises ForgeNotFoundError: No pull request carries that id.
        :returns: The pull request.
        """
        payload = await self.http.request(
            "GET",
            self._pull_requests_path(f"/{number}"),
            what=f"reading pull request {number} on {self.ref.slug()}",
        )
        return self._parse(payload)

    async def repository(self) -> str:
        """Read the repository, to prove the token reaches it.

        :raises ForgeError: The token cannot see the repository, or it does not exist.
        :returns: The repository's full name, as the forge spells it.
        """
        if self.cloud:
            path = f"/2.0/repositories/{self.ref.slug()}"
        else:
            path = f"/rest/api/1.0/projects/{self.ref.org}/repos/{self.ref.repo}"
        payload = await self.http.request("GET", path, what=f"reading repository {self.ref.slug()}")
        if self.cloud:
            return str(payload.get("full_name") or self.ref.slug())
        project = payload.get("project") or {}
        key = project.get("key") if isinstance(project, dict) else None
        return f"{key or self.ref.org}/{payload.get('slug') or self.ref.repo}"

    async def comment(self, number: int, body: str) -> str:
        """Add one comment to a pull request.

        :param number: The pull request id.
        :param body: The comment text, as markdown.
        :returns: The comment id, as a string.
        """
        content = {"content": {"raw": body}} if self.cloud else {"text": body}
        payload = await self.http.request(
            "POST",
            self._pull_requests_path(f"/{number}/comments"),
            payload=content,
            what=f"commenting on pull request {number} on {self.ref.slug()}",
        )
        return str(payload.get("id", ""))

    async def close(self) -> None:
        """Release the HTTP connections."""
        await self.http.close()
