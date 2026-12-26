"""Tests for the forge contract and the two HTTP implementations.

respx intercepts httpx, so these tests open no socket and need no token of any value.

Three properties carry the weight.

1. **The branch guard runs before the HTTP call.** A pull request from the default branch
   must fail with no request sent, because the guard is the human gate rather than a
   validation nicety.
2. **Both products map onto one** :class:`~sodbreak.forges.base.PullRequest`. The loop
   reads one shape, and the forge modules absorb the field name differences.
3. **A failure says what failed.** A 401 and a 404 are different problems with different
   fixes, so they raise different exceptions.
"""

from __future__ import annotations

import httpx
import pytest
import respx
from pydantic import SecretStr

from sodbreak.config import Settings, load_settings
from sodbreak.forges import forge_for
from sodbreak.forges.base import (
    TOKEN_VARIABLES,
    ForgeAuthError,
    ForgeError,
    ForgeNotFoundError,
    ProtectedBranchError,
    PullRequest,
    PullRequestRequest,
    RepoRef,
    guard_branch,
    raise_for_status,
    token_value,
)
from sodbreak.forges.bitbucket import CLOUD_ROOT, BitbucketForge
from sodbreak.forges.github import API_ROOT, API_VERSION, GitHubForge
from sodbreak.forges.http import JsonClient

TOKEN = SecretStr("not-a-real-token")

DC_ROOT = "https://bitbucket.example.invalid"


def a_request(branch: str = "sodbreak/sod-1", *, draft: bool = False) -> PullRequestRequest:
    """Build a pull request to open.

    :param branch: The source branch.
    :param draft: Ask for a draft. Bitbucket Cloud has no draft, so it sends no field.
    :returns: The request.
    """
    return PullRequestRequest(
        title="feat(api): require authentication",
        body="Advances: api-authn-authz\nJira: SOD-1",
        source_branch=branch,
        target_branch="main",
        draft=draft,
    )


@pytest.fixture
def github() -> GitHubForge:
    """Build a GitHub forge with a throwaway token.

    :returns: The forge.
    """
    return GitHubForge(ref=RepoRef(kind="github", org="acme", repo="widgets"), token=TOKEN)


@pytest.fixture
def cloud() -> BitbucketForge:
    """Build a Bitbucket Cloud forge.

    :returns: The forge.
    """
    return BitbucketForge(ref=RepoRef(kind="bitbucket", org="acme", repo="widgets"), token=TOKEN)


@pytest.fixture
def data_center() -> BitbucketForge:
    """Build a Bitbucket Data Center forge.

    :returns: The forge.
    """
    return BitbucketForge(
        ref=RepoRef(kind="bitbucket", base_url=DC_ROOT, org="SOD", repo="widgets"),
        token=TOKEN,
    )


class TestTheBranchGuard:
    """The one rule in this layer that is a boundary rather than a convenience."""

    def test_a_work_branch_passes(self) -> None:
        ref = RepoRef(org="acme", repo="widgets")
        assert guard_branch("sodbreak/sod-1", ref) == "sodbreak/sod-1"

    def test_the_default_branch_is_refused(self) -> None:
        ref = RepoRef(org="acme", repo="widgets")
        with pytest.raises(ProtectedBranchError, match="default branch"):
            guard_branch("main", ref)

    def test_a_renamed_default_branch_is_refused_too(self) -> None:
        """The rule reads the configured name. It does not look for the word main."""
        ref = RepoRef(org="acme", repo="widgets", default_branch="trunk")
        with pytest.raises(ProtectedBranchError, match="default branch"):
            guard_branch("trunk", ref)

    def test_a_missing_prefix_is_refused(self) -> None:
        ref = RepoRef(org="acme", repo="widgets")
        with pytest.raises(ProtectedBranchError, match="prefix"):
            guard_branch("feature/whatever", ref)

    def test_the_prefix_check_is_skippable(self) -> None:
        """A read of the default branch is legitimate. A write to it is not."""
        ref = RepoRef(org="acme", repo="widgets")
        assert guard_branch("release/1.2", ref, require_prefix=False) == "release/1.2"

    def test_an_empty_branch_is_refused(self) -> None:
        """An empty name would make a git push target the current branch instead."""
        ref = RepoRef(org="acme", repo="widgets")
        with pytest.raises(ProtectedBranchError, match="empty"):
            guard_branch("  ", ref)


class TestTheRepositoryReference:
    """Two path fragments every caller needs."""

    def test_the_slug_joins_the_pair(self) -> None:
        assert RepoRef(org="acme", repo="widgets").slug() == "acme/widgets"

    def test_the_mirror_name_carries_the_kind(self) -> None:
        """Two forges may hold a repository with one name, so the kind is part of the path."""
        ref = RepoRef(kind="bitbucket", org="acme", repo="widgets")
        assert ref.mirror_name() == "bitbucket/acme/widgets.git"


class TestTheTokenReader:
    """An absent token must fail with a message that says what to do."""

    def test_a_present_token_comes_back(self) -> None:
        assert token_value(SecretStr("abc")) == "abc"

    def test_an_absent_token_names_the_fix(self) -> None:
        with pytest.raises(ForgeAuthError, match="direnv"):
            token_value(None)

    def test_an_empty_token_is_also_a_failure(self) -> None:
        """An unset environment variable arrives as an empty string, not as None."""
        with pytest.raises(ForgeAuthError, match="empty"):
            token_value(SecretStr(""))

    @pytest.mark.parametrize("token", [None, SecretStr("")])
    def test_the_error_names_the_variable(self, token: SecretStr | None) -> None:
        """Both failures must name the variable, because the two look identical.

        A token in the wrong forge's variable reads exactly like an unset one. So the
        message has to say which variable the running configuration reads.
        """
        with pytest.raises(ForgeAuthError, match="SODBREAK_BITBUCKET_TOKEN"):
            token_value(token, variable=TOKEN_VARIABLES["bitbucket"])

    def test_every_known_kind_has_a_variable(self) -> None:
        """A new forge must land in the mapping, or its error names nothing useful."""
        assert set(TOKEN_VARIABLES) == {GitHubForge.kind, BitbucketForge.kind}

    def test_each_forge_names_its_own_variable(self) -> None:
        """The two forges read two variables, so each error must name the right one."""
        ref = RepoRef(kind="bitbucket", org="acme", repo="widgets")
        with pytest.raises(ForgeAuthError, match="SODBREAK_BITBUCKET_TOKEN"):
            BitbucketForge(ref=ref, token=SecretStr(""))
        with pytest.raises(ForgeAuthError, match="SODBREAK_GITHUB_TOKEN"):
            GitHubForge(ref=ref.model_copy(update={"kind": "github"}), token=SecretStr(""))


class TestTheStatusMapping:
    """A 401 and a 404 need different fixes, so they raise different exceptions."""

    def test_a_success_raises_nothing(self) -> None:
        assert raise_for_status(201, "{}", what="a call") is None

    @pytest.mark.parametrize("status", [401, 403])
    def test_a_credential_failure_is_an_auth_error(self, status: int) -> None:
        with pytest.raises(ForgeAuthError):
            raise_for_status(status, "Bad credentials", what="a call")

    def test_a_missing_resource_is_a_not_found_error(self) -> None:
        with pytest.raises(ForgeNotFoundError):
            raise_for_status(404, "Not Found", what="a call")

    def test_any_other_failure_is_a_forge_error(self) -> None:
        with pytest.raises(ForgeError, match="HTTP 422"):
            raise_for_status(422, "Validation failed", what="a call")

    def test_a_long_body_gets_truncated(self) -> None:
        """A forge error page runs to kilobytes, and a log line that long hides the fault."""
        with pytest.raises(ForgeError) as failure:
            raise_for_status(500, "x" * 5000, what="a call")
        assert len(str(failure.value)) < 400


class TestTheJsonClient:
    """The shared plumbing. Both forges hold one of these."""

    def test_the_client_is_built_on_the_first_call(self) -> None:
        """A forge built during configuration must not hold a socket pool open."""
        client = JsonClient(base_url=API_ROOT)
        assert client.client is None
        assert client.ensure_client() is client.ensure_client()

    async def test_closing_releases_the_client(self) -> None:
        client = JsonClient(base_url=API_ROOT)
        client.ensure_client()
        await client.close()
        assert client.client is None

    async def test_closing_an_unused_client_is_harmless(self) -> None:
        client = JsonClient(base_url=API_ROOT)
        await client.close()
        assert client.client is None

    def test_a_body_that_is_not_json_says_so(self) -> None:
        """A login page answering 200 is a misrouted call, not a pull request."""
        response = httpx.Response(200, text="<html>login</html>")
        with pytest.raises(ForgeError, match="not JSON"):
            JsonClient.decode(response, what="a call")

    def test_a_json_array_is_not_an_object(self) -> None:
        response = httpx.Response(200, json=[1, 2, 3])
        with pytest.raises(ForgeError, match="not a JSON object"):
            JsonClient.decode(response, what="a call")


GITHUB_PULL = {
    "number": 42,
    "html_url": "https://github.com/acme/widgets/pull/42",
    "title": "feat(api): require authentication",
    "state": "OPEN",
    "draft": False,
    "head": {"ref": "sodbreak/sod-1"},
    "base": {"ref": "main"},
}


class TestTheGitHubForge:
    """Three calls cover what the loop needs."""

    async def test_opening_a_pull_request(
        self, respx_mock: respx.MockRouter, github: GitHubForge
    ) -> None:
        route = respx_mock.post(f"{API_ROOT}/repos/acme/widgets/pulls").mock(
            return_value=httpx.Response(201, json=GITHUB_PULL)
        )
        pull = await github.open_pull_request(a_request())
        assert route.called
        assert pull == PullRequest(
            number=42,
            url="https://github.com/acme/widgets/pull/42",
            title="feat(api): require authentication",
            state="open",
            source_branch="sodbreak/sod-1",
            target_branch="main",
        )

    async def test_the_payload_names_head_and_base(
        self, respx_mock: respx.MockRouter, github: GitHubForge
    ) -> None:
        route = respx_mock.post(f"{API_ROOT}/repos/acme/widgets/pulls").mock(
            return_value=httpx.Response(201, json=GITHUB_PULL)
        )
        await github.open_pull_request(a_request())
        sent = route.calls.last.request
        assert b'"head":"sodbreak/sod-1"' in sent.content
        assert b'"base":"main"' in sent.content

    async def test_the_api_version_is_pinned(
        self, respx_mock: respx.MockRouter, github: GitHubForge
    ) -> None:
        """An unpinned client gets the newest version, which may rename a field."""
        route = respx_mock.post(f"{API_ROOT}/repos/acme/widgets/pulls").mock(
            return_value=httpx.Response(201, json=GITHUB_PULL)
        )
        await github.open_pull_request(a_request())
        assert route.calls.last.request.headers["x-github-api-version"] == API_VERSION

    async def test_the_default_branch_sends_no_request(
        self, respx_mock: respx.MockRouter, github: GitHubForge
    ) -> None:
        """The guard runs first. A refused push must reach no forge at all."""
        route = respx_mock.post(f"{API_ROOT}/repos/acme/widgets/pulls")
        with pytest.raises(ProtectedBranchError):
            await github.open_pull_request(a_request(branch="main"))
        assert not route.called

    async def test_reading_a_pull_request(
        self, respx_mock: respx.MockRouter, github: GitHubForge
    ) -> None:
        respx_mock.get(f"{API_ROOT}/repos/acme/widgets/pulls/42").mock(
            return_value=httpx.Response(200, json=GITHUB_PULL)
        )
        assert (await github.get_pull_request(42)).number == 42

    async def test_an_absent_pull_request_raises(
        self, respx_mock: respx.MockRouter, github: GitHubForge
    ) -> None:
        respx_mock.get(f"{API_ROOT}/repos/acme/widgets/pulls/99").mock(
            return_value=httpx.Response(404, json={"message": "Not Found"})
        )
        with pytest.raises(ForgeNotFoundError):
            await github.get_pull_request(99)

    async def test_a_bad_token_raises_an_auth_error(
        self, respx_mock: respx.MockRouter, github: GitHubForge
    ) -> None:
        respx_mock.get(f"{API_ROOT}/repos/acme/widgets/pulls/42").mock(
            return_value=httpx.Response(401, json={"message": "Bad credentials"})
        )
        with pytest.raises(ForgeAuthError):
            await github.get_pull_request(42)

    async def test_commenting_uses_the_issues_path(
        self, respx_mock: respx.MockRouter, github: GitHubForge
    ) -> None:
        """The pull request comment endpoint posts against a diff line instead."""
        route = respx_mock.post(f"{API_ROOT}/repos/acme/widgets/issues/42/comments").mock(
            return_value=httpx.Response(201, json={"id": 777})
        )
        assert await github.comment(42, "a question for a human") == "777"
        assert route.called

    async def test_a_draft_flag_passes_through(
        self, respx_mock: respx.MockRouter, github: GitHubForge
    ) -> None:
        route = respx_mock.post(f"{API_ROOT}/repos/acme/widgets/pulls").mock(
            return_value=httpx.Response(201, json={**GITHUB_PULL, "draft": True})
        )
        request = a_request().model_copy(update={"draft": True})
        assert (await github.open_pull_request(request)).draft is True
        assert b'"draft":true' in route.calls.last.request.content

    async def test_an_enterprise_base_url_wins(self, respx_mock: respx.MockRouter) -> None:
        forge = GitHubForge(
            ref=RepoRef(kind="github", base_url=DC_ROOT, org="acme", repo="widgets"),
            token=TOKEN,
        )
        respx_mock.get(f"{DC_ROOT}/repos/acme/widgets/pulls/42").mock(
            return_value=httpx.Response(200, json=GITHUB_PULL)
        )
        assert (await forge.get_pull_request(42)).number == 42

    async def test_closing_releases_the_client(
        self, respx_mock: respx.MockRouter, github: GitHubForge
    ) -> None:
        github.http.ensure_client()
        await github.close()
        assert github.http.client is None


CLOUD_PULL = {
    "id": 7,
    "title": "feat(api): require authentication",
    "state": "OPEN",
    "source": {"branch": {"name": "sodbreak/sod-1"}},
    "destination": {"branch": {"name": "main"}},
    "links": {"html": {"href": "https://bitbucket.org/acme/widgets/pull-requests/7"}},
}

DC_PULL = {
    "id": 7,
    "title": "feat(api): require authentication",
    "state": "OPEN",
    "fromRef": {"id": "refs/heads/sodbreak/sod-1", "displayId": "sodbreak/sod-1"},
    "toRef": {"id": "refs/heads/main", "displayId": "main"},
    "links": {"self": [{"href": f"{DC_ROOT}/projects/SOD/repos/widgets/pull-requests/7"}]},
}


class TestWhichBitbucketProduct:
    """An empty base URL means Cloud. Data Center always has a host of its own."""

    def test_no_base_url_is_cloud(self, cloud: BitbucketForge) -> None:
        assert cloud.cloud is True

    def test_the_hosted_api_url_is_cloud_too(self) -> None:
        forge = BitbucketForge(
            ref=RepoRef(kind="bitbucket", base_url=CLOUD_ROOT, org="acme", repo="widgets"),
            token=TOKEN,
        )
        assert forge.cloud is True

    def test_another_host_is_data_center(self, data_center: BitbucketForge) -> None:
        assert data_center.cloud is False

    @pytest.mark.parametrize(
        "base_url",
        [
            "https://bitbucket.org",
            "https://bitbucket.org/",
            "https://BITBUCKET.ORG",
            "https://api.bitbucket.org/2.0",
        ],
    )
    def test_the_site_name_is_cloud_as_well(self, base_url: str) -> None:
        """A person setting this value reaches for the site, not the API root.

        The old test was ``CLOUD_ROOT in base_url``, so ``https://bitbucket.org`` read as
        Data Center. Every path then carried the ``/rest/api/1.0`` prefix, and the request
        went to a web server. The error reads as a 404 on a repository that exists.
        """
        forge = BitbucketForge(
            ref=RepoRef(kind="bitbucket", base_url=base_url, org="acme", repo="widgets"),
            token=TOKEN,
        )
        assert forge.cloud is True

    def test_a_cloud_forge_ignores_the_configured_host(self) -> None:
        """``bitbucket.org`` serves git and the web site. It serves no API."""
        forge = BitbucketForge(
            ref=RepoRef(
                kind="bitbucket", base_url="https://bitbucket.org", org="acme", repo="widgets"
            ),
            token=TOKEN,
        )
        assert forge.http.base_url == CLOUD_ROOT

    def test_a_data_center_forge_keeps_its_host(self, data_center: BitbucketForge) -> None:
        assert data_center.http.base_url == DC_ROOT


class TestTheBitbucketCloudForge:
    """Cloud nests the branches and puts a comment under content.raw."""

    async def test_opening_a_pull_request(
        self, respx_mock: respx.MockRouter, cloud: BitbucketForge
    ) -> None:
        route = respx_mock.post(f"{CLOUD_ROOT}/2.0/repositories/acme/widgets/pullrequests").mock(
            return_value=httpx.Response(201, json=CLOUD_PULL)
        )
        pull = await cloud.open_pull_request(a_request())
        assert route.called
        assert pull.number == 7
        assert pull.source_branch == "sodbreak/sod-1"
        assert pull.target_branch == "main"
        assert pull.url.endswith("/pull-requests/7")

    async def test_the_payload_nests_the_branches(
        self, respx_mock: respx.MockRouter, cloud: BitbucketForge
    ) -> None:
        route = respx_mock.post(f"{CLOUD_ROOT}/2.0/repositories/acme/widgets/pullrequests").mock(
            return_value=httpx.Response(201, json=CLOUD_PULL)
        )
        await cloud.open_pull_request(a_request())
        assert route.calls.last.request.content.count(b'"branch"') == 2

    async def test_reading_a_pull_request(
        self, respx_mock: respx.MockRouter, cloud: BitbucketForge
    ) -> None:
        respx_mock.get(f"{CLOUD_ROOT}/2.0/repositories/acme/widgets/pullrequests/7").mock(
            return_value=httpx.Response(200, json=CLOUD_PULL)
        )
        assert (await cloud.get_pull_request(7)).state == "open"

    async def test_commenting_uses_the_raw_content_field(
        self, respx_mock: respx.MockRouter, cloud: BitbucketForge
    ) -> None:
        route = respx_mock.post(
            f"{CLOUD_ROOT}/2.0/repositories/acme/widgets/pullrequests/7/comments"
        ).mock(return_value=httpx.Response(201, json={"id": 11}))
        assert await cloud.comment(7, "a question") == "11"
        assert b'"raw":"a question"' in route.calls.last.request.content

    async def test_the_default_branch_sends_no_request(
        self, respx_mock: respx.MockRouter, cloud: BitbucketForge
    ) -> None:
        route = respx_mock.post(f"{CLOUD_ROOT}/2.0/repositories/acme/widgets/pullrequests")
        with pytest.raises(ProtectedBranchError):
            await cloud.open_pull_request(a_request(branch="main"))
        assert not route.called

    async def test_closing_releases_the_client(self, cloud: BitbucketForge) -> None:
        cloud.http.ensure_client()
        await cloud.close()
        assert cloud.http.client is None


class TestTheBitbucketDataCenterForge:
    """Data Center uses a different prefix, full refs, and a plain text comment."""

    async def test_opening_a_pull_request(
        self, respx_mock: respx.MockRouter, data_center: BitbucketForge
    ) -> None:
        route = respx_mock.post(
            f"{DC_ROOT}/rest/api/1.0/projects/SOD/repos/widgets/pull-requests"
        ).mock(return_value=httpx.Response(201, json=DC_PULL))
        pull = await data_center.open_pull_request(a_request())
        assert route.called
        assert pull.number == 7
        assert pull.source_branch == "sodbreak/sod-1"

    async def test_the_payload_sends_full_refs(
        self, respx_mock: respx.MockRouter, data_center: BitbucketForge
    ) -> None:
        """``fromRef.id`` is a ref, not a branch name. A bare name fails validation."""
        route = respx_mock.post(
            f"{DC_ROOT}/rest/api/1.0/projects/SOD/repos/widgets/pull-requests"
        ).mock(return_value=httpx.Response(201, json=DC_PULL))
        await data_center.open_pull_request(a_request())
        assert b'"id":"refs/heads/sodbreak/sod-1"' in route.calls.last.request.content

    async def test_the_url_comes_from_the_self_link(
        self, respx_mock: respx.MockRouter, data_center: BitbucketForge
    ) -> None:
        respx_mock.get(f"{DC_ROOT}/rest/api/1.0/projects/SOD/repos/widgets/pull-requests/7").mock(
            return_value=httpx.Response(200, json=DC_PULL)
        )
        pull = await data_center.get_pull_request(7)
        assert pull.url.endswith("/pull-requests/7")

    async def test_a_response_with_no_links_still_parses(
        self, respx_mock: respx.MockRouter, data_center: BitbucketForge
    ) -> None:
        """A minimal response must not raise. The URL is for a person, not for the loop."""
        respx_mock.get(f"{DC_ROOT}/rest/api/1.0/projects/SOD/repos/widgets/pull-requests/7").mock(
            return_value=httpx.Response(200, json={"id": 7, "state": "MERGED"})
        )
        pull = await data_center.get_pull_request(7)
        assert pull.url == ""
        assert pull.state == "merged"

    async def test_commenting_uses_the_text_field(
        self, respx_mock: respx.MockRouter, data_center: BitbucketForge
    ) -> None:
        route = respx_mock.post(
            f"{DC_ROOT}/rest/api/1.0/projects/SOD/repos/widgets/pull-requests/7/comments"
        ).mock(return_value=httpx.Response(201, json={"id": 11}))
        assert await data_center.comment(7, "a question") == "11"
        assert b'"text":"a question"' in route.calls.last.request.content

    async def test_the_payload_carries_the_draft_flag(
        self, respx_mock: respx.MockRouter, data_center: BitbucketForge
    ) -> None:
        """Data Center takes a draft. Cloud has no draft at all, so Cloud sends none."""
        route = respx_mock.post(
            f"{DC_ROOT}/rest/api/1.0/projects/SOD/repos/widgets/pull-requests"
        ).mock(return_value=httpx.Response(201, json={**DC_PULL, "draft": True}))
        pull = await data_center.open_pull_request(a_request(draft=True))
        assert b'"draft":true' in route.calls.last.request.content
        assert pull.draft is True

    async def test_a_cloud_payload_carries_no_draft_flag(
        self, respx_mock: respx.MockRouter, cloud: BitbucketForge
    ) -> None:
        """Cloud refuses an unknown field on some endpoints, so sending one is a risk."""
        route = respx_mock.post(f"{CLOUD_ROOT}/2.0/repositories/acme/widgets/pullrequests").mock(
            return_value=httpx.Response(201, json=CLOUD_PULL)
        )
        await cloud.open_pull_request(a_request(draft=True))
        assert b"draft" not in route.calls.last.request.content


class TestBuildingAForge:
    """One function reads ``forge.kind``, and the rest of the platform reads the Protocol."""

    def _settings(self, no_config_file: object, **forge: object) -> Settings:
        """Load settings with a forge table and both tokens set.

        :param no_config_file: The temporary working directory fixture.
        :param forge: Values for the ``[forge]`` table.
        :returns: The settings.
        """
        return load_settings(
            None,
            forge={"org": "acme", "repo": "widgets", **forge},
            github_token="gh-token",
            bitbucket_token="bb-token",
        )

    def test_github_is_the_default(self, no_config_file: object) -> None:
        forge = forge_for(self._settings(no_config_file))
        assert isinstance(forge, GitHubForge)

    def test_bitbucket_comes_from_the_kind(self, no_config_file: object) -> None:
        forge = forge_for(self._settings(no_config_file, kind="bitbucket"))
        assert isinstance(forge, BitbucketForge)

    def test_an_unknown_kind_lists_the_known_ones(self, no_config_file: object) -> None:
        with pytest.raises(ForgeError, match=r"bitbucket, github"):
            forge_for(self._settings(no_config_file, kind="gitea"))

    def test_the_built_forge_satisfies_the_protocol(self, no_config_file: object) -> None:
        """Nothing inherits from the Protocol, so this is the only check there is."""
        forge = forge_for(self._settings(no_config_file))
        assert forge.ref.slug() == "acme/widgets"
        assert forge.kind == "github"

    def test_a_missing_token_fails_at_build_time(self, no_config_file: object) -> None:
        """Failing here beats failing after a cycle has already done the work."""
        settings = load_settings(None, forge={"org": "acme", "repo": "widgets"})
        with pytest.raises(ForgeAuthError):
            forge_for(settings)
