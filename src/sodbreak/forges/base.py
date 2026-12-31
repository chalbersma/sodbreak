"""The forge contract: open a pull request, read one, and comment on one.

A forge is GitHub or Bitbucket. :class:`Forge` is a :class:`typing.Protocol`, so neither
implementation inherits from it and neither depends on the other.

The contract covers the remote API only. It holds no ``clone``, no ``create_branch``, and
no ``push``, and the reason is worth stating. Those three are git, not a forge API, and
both forges speak the same git. Two copies of one ``git clone`` call would drift.
:mod:`sodbreak.forges.workspace` owns every git operation instead, and it enforces the
branch guard that this module defines.

The branch guard is the one rule in this layer that is a boundary rather than a
convenience. The agent commits, and platform code pushes. So :func:`guard_branch` runs
before a push and before a pull request, and it refuses the default branch by name. An
agent cannot talk its way past it, because no prompt reaches it.
"""

from __future__ import annotations

from importlib import resources
from typing import Protocol, runtime_checkable
from urllib.parse import quote

from pydantic import BaseModel, Field, SecretStr

__all__ = [
    "BITBUCKET_CLOUD_HOST",
    "TOKEN_VARIABLES",
    "Forge",
    "ForgeAuthError",
    "ForgeError",
    "ForgeNotFoundError",
    "ProtectedBranchError",
    "PullRequest",
    "PullRequestRequest",
    "RepoRef",
    "bitbucket_cloud",
    "guard_branch",
    "raise_for_status",
    "shipped_known_hosts",
    "token_value",
]

#: The host Bitbucket Cloud serves from. Both its API and its git sit under this name, at
#: ``api.bitbucket.org`` and ``bitbucket.org``. Data Center always has a host of its own.
BITBUCKET_CLOUD_HOST = "bitbucket.org"

#: The environment variable that holds each forge's credential, keyed by ``forge.kind``.
#: :func:`token_value` names the right one in its error, because setting the other one
#: produces the identical symptom.
TOKEN_VARIABLES = {
    "github": "SODBREAK_GITHUB_TOKEN",
    "bitbucket": "SODBREAK_BITBUCKET_TOKEN",
}


def shipped_known_hosts() -> str:
    """Return the ``known_hosts`` lines the package ships.

    They cover ``github.com`` and ``bitbucket.org``, read from each forge's own publication
    over HTTPS, so a deploy key on a hosted forge verifies the host with no secret of its
    own. A self hosted forge is not here. Its owner supplies its lines as
    ``FORGE_KNOWN_HOSTS``, and sodbreak never falls back to accepting an unknown host.

    :returns: The lines, comments dropped, ending in a newline.
    """
    text = resources.files("sodbreak.forges").joinpath("known_hosts").read_text(encoding="utf-8")
    lines = [line for line in text.splitlines() if line.strip() and not line.startswith("#")]
    return "\n".join(lines) + "\n"


def bitbucket_cloud(base_url: str) -> bool:
    """Report which Bitbucket product a base URL names.

    Two layers need this answer and they must agree. :mod:`sodbreak.forges.bitbucket` picks
    the API dialect with it, and :func:`sodbreak.forges.workspace.repo_url_for` picks the
    clone path. A disagreement would open a pull request against a repository that the
    cycle cloned from somewhere else.

    The test is the host rather than the whole URL, because Cloud answers on two names.
    ``api.bitbucket.org`` serves the API and ``bitbucket.org`` serves git and the web site.
    A person setting this value reaches for either one, and both mean Cloud.

    :param base_url: ``forge.base_url``. Empty means Cloud, which is the hosted default.
    :returns: True for Bitbucket Cloud. False for Bitbucket Data Center.
    """
    if not base_url:
        return True
    host = base_url.split("//")[-1].split("/")[0].split(":")[0].casefold()
    return host == BITBUCKET_CLOUD_HOST or host.endswith(f".{BITBUCKET_CLOUD_HOST}")


class ForgeError(Exception):
    """A forge call failed."""


class ForgeAuthError(ForgeError):
    """The forge rejected the credential.

    A missing token and an expired token both land here. The message never holds the
    token, because the token arrives as a :class:`pydantic.SecretStr`.
    """


class ForgeNotFoundError(ForgeError):
    """The forge holds no such repository or pull request."""


class ProtectedBranchError(ForgeError):
    """A write aimed at a branch the platform refuses to touch.

    This is the human gate. The default branch takes a commit through a reviewed pull
    request and through nothing else.
    """


class RepoRef(BaseModel):
    """Which repository the loop works on.

    :ivar kind: ``github`` or ``bitbucket``.
    :ivar base_url: The API root. Empty selects the hosted default for the kind.
    :ivar default_branch: The branch no write may target.
    :ivar branch_prefix: Every work branch starts with this.
    """

    kind: str = Field(default="github", min_length=1)
    base_url: str = ""
    org: str = Field(min_length=1, description="The GitHub owner or the Bitbucket workspace.")
    repo: str = Field(min_length=1)
    default_branch: str = "main"
    branch_prefix: str = "sodbreak/"

    def slug(self) -> str:
        """Return the ``org/repo`` pair.

        :returns: The slug, as both forges spell it in a URL path.
        """
        return f"{self.org}/{self.repo}"

    def branch_url(self, branch: str) -> str:
        """Return the page a person opens to read one branch on the forge.

        Four shapes, picked the way :func:`sodbreak.forges.workspace.repo_url_for` picks the
        clone URL: GitHub hosted, GitHub Enterprise under its base URL with ``/api/v3``
        dropped, Bitbucket Cloud, and Bitbucket Data Center, whose branch page takes the ref
        as a query value and so needs the slashes escaped.

        :param branch: The branch name, as origin spells it.
        :returns: The URL. Empty for a forge kind this does not know.
        """
        if self.kind == "github":
            host = (self.base_url.rstrip("/").removesuffix("/api/v3")) or "https://github.com"
            return f"{host}/{self.slug()}/tree/{quote(branch, safe='/')}"
        if self.kind == "bitbucket":
            if bitbucket_cloud(self.base_url):
                return f"https://bitbucket.org/{self.slug()}/branch/{quote(branch, safe='/')}"
            at = quote(f"refs/heads/{branch}", safe="")
            base = self.base_url.rstrip("/")
            return f"{base}/projects/{self.org}/repos/{self.repo}/browse?at={at}"
        return ""

    def mirror_name(self) -> str:
        """Return the directory name of the bare mirror for this repository.

        :returns: A path fragment, such as ``github/acme/widgets.git``.
        """
        return f"{self.kind}/{self.org}/{self.repo}.git"


class PullRequestRequest(BaseModel):
    """What the platform asks a forge to open.

    :ivar source_branch: The work branch. :func:`guard_branch` checks it first.
    :ivar target_branch: Where the change goes. Normally the default branch.
    """

    title: str = Field(min_length=1)
    body: str = ""
    source_branch: str = Field(min_length=1)
    target_branch: str = Field(min_length=1)
    draft: bool = Field(
        default=False,
        description="Open the pull request as a draft. Bitbucket Cloud ignores this.",
    )


class PullRequest(BaseModel):
    """One pull request, as the two forges agree on it.

    Both forges return far more than this. The loop needs the number to comment on, the
    URL to show a person, and the state to decide whether the work is still open.
    """

    number: int = Field(ge=1, description="The pull request id. Both forges use an integer.")
    url: str = ""
    title: str = ""
    state: str = Field(default="open", description="The forge's own word, lowercased.")
    source_branch: str = ""
    target_branch: str = ""
    draft: bool = False


def guard_branch(branch: str, ref: RepoRef, *, require_prefix: bool = True) -> str:
    """Refuse a write that targets a branch the platform protects.

    Two checks run. A branch that matches :attr:`RepoRef.default_branch` is refused
    outright. A branch that misses :attr:`RepoRef.branch_prefix` is refused too, because
    the prefix is what tells a reviewer and a cleanup task which branches sodbreak owns.

    The prefix check is skippable. A read, such as the refresh of a mirror, touches the
    default branch legitimately.

    :param branch: The branch the caller wants to write to.
    :param ref: The repository, which names the default branch and the prefix.
    :param require_prefix: Require the configured work branch prefix.
    :raises ProtectedBranchError: The branch is the default branch, or it misses the prefix.
    :returns: The unchanged branch name, so a caller can wrap an argument in this call.
    """
    if not branch.strip():
        raise ProtectedBranchError("a write needs a branch name, and this one is empty")
    if branch == ref.default_branch:
        raise ProtectedBranchError(
            f"{branch!r} is the default branch of {ref.slug()}. sodbreak never writes to it. "
            "A change reaches it through a reviewed pull request."
        )
    if require_prefix and not branch.startswith(ref.branch_prefix):
        raise ProtectedBranchError(
            f"{branch!r} misses the work branch prefix {ref.branch_prefix!r}. "
            "The prefix is how a reviewer and the cleanup task find sodbreak's branches."
        )
    return branch


def token_value(token: SecretStr | None, *, variable: str = "") -> str:
    """Read a secret, and refuse an absent one.

    :param token: The configured credential.
    :param variable: The environment variable that holds it. Naming it turns the error
        into an instruction, which matters because the two forges read two variables and
        a blank one reads exactly like an unset one.
    :raises ForgeAuthError: No token is configured, or the configured one is empty.
    :returns: The plain token.
    """
    name = variable or "the forge token variable"
    if token is None:
        raise ForgeAuthError(
            f"no forge token is configured. Export {name} in .envrc, which direnv loads "
            "and git ignores. Then restart, because a running container keeps the "
            "environment it started with"
        )
    value = token.get_secret_value()
    if not value:
        raise ForgeAuthError(f"{name} is set and empty. A blank export is not a token")
    return value


def raise_for_status(status: int, body: str, *, what: str) -> None:
    """Turn an HTTP failure into the right :class:`ForgeError`.

    The body gets truncated. A forge error page can run to kilobytes, and a log line that
    long hides the failure rather than reporting it.

    :param status: The HTTP status code.
    :param body: The response body.
    :param what: What the call was doing, for the message.
    :raises ForgeAuthError: The status is 401 or 403.
    :raises ForgeNotFoundError: The status is 404.
    :raises ForgeError: Any other status at or above 400.
    """
    if status < 400:
        return
    detail = body.strip().replace("\n", " ")[:300]
    message = f"{what} failed with HTTP {status}: {detail}"
    if status in (401, 403):
        raise ForgeAuthError(message)
    if status == 404:
        raise ForgeNotFoundError(message)
    raise ForgeError(message)


@runtime_checkable
class Forge(Protocol):
    """The remote API of one git forge.

    Every method is async, because the web process and the worker both run the loop
    through asyncio and a blocking HTTP call would stall the event loop.
    """

    kind: str
    ref: RepoRef

    async def open_pull_request(self, request: PullRequestRequest) -> PullRequest:
        """Open one pull request.

        :param request: The title, the body, and the two branches.
        :raises ProtectedBranchError: The source branch is protected or misses the prefix.
        :raises ForgeError: The forge refused the call.
        :returns: The opened pull request.
        """
        ...

    async def get_pull_request(self, number: int) -> PullRequest:
        """Read one pull request.

        :param number: The pull request id.
        :raises ForgeNotFoundError: No pull request carries that id.
        :returns: The pull request.
        """
        ...

    async def comment(self, number: int, body: str) -> str:
        """Add one comment to a pull request.

        :param number: The pull request id.
        :param body: The comment text, as markdown.
        :returns: The comment id the forge assigned, as a string.
        """
        ...

    async def repository(self) -> str:
        """Read the repository, to prove the credential reaches it.

        :raises ForgeError: The credential cannot see the repository.
        :returns: The repository's full name, as the forge spells it.
        """
        ...

    async def close(self) -> None:
        """Release the HTTP connections.

        A worker builds one forge per cycle, so leaving sockets open leaks them.
        """
        ...
