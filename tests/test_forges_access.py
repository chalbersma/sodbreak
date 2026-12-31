"""Which credential reaches the repository, as the page, the CLI, and the preflight read it."""

from __future__ import annotations

from typing import Any

import pytest

from sodbreak.config import Settings
from sodbreak.forges.access import ForgeAccess, token_secret_name
from sodbreak.forges.base import ForgeAuthError

NOT_A_TOKEN = "not-a-real-token-value"
NOT_A_KEY = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\nnot-a-real-key\n-----END OPENSSH PRIVATE KEY-----\n"
)


def settings(**values: Any) -> Settings:
    """Build settings for one project, with the memory backend.

    :param values: Fields that replace the defaults.
    :returns: The settings.
    """
    forge = {"kind": "github", "org": "acme", "repo": "widgets"}
    forge.update(values.pop("forge", {}))
    return Settings(storage={"backend": "memory"}, forge=forge, **values)


class TestTheTokenName:
    def test_each_kind_names_its_secret(self) -> None:
        assert token_secret_name("github") == "GITHUB_TOKEN"
        assert token_secret_name("bitbucket") == "BITBUCKET_TOKEN"
        assert token_secret_name("gitea") == "GITHUB_TOKEN"


class TestOverHttps:
    def test_no_credential_at_all_warns_twice(self) -> None:
        access = ForgeAccess.resolve(settings(), set())
        assert access.transport == "https"
        assert access.clone_url == "https://github.com/acme/widgets.git"
        assert access.git_credential == "none"
        assert access.api_credential == "none"
        assert len(access.warnings) == 2
        assert not access.ok()

    def test_a_platform_token_carries_both(self) -> None:
        access = ForgeAccess.resolve(settings(github_token=NOT_A_TOKEN), set())
        assert access.git_credential == "platform token"
        assert access.git_source == "platform"
        assert access.api_credential == "platform token"
        assert access.ok()

    def test_a_project_token_reads_as_the_projects(self) -> None:
        """The derived settings already hold the project value. The names say whose it is."""
        access = ForgeAccess.resolve(settings(github_token=NOT_A_TOKEN), {"GITHUB_TOKEN"})
        assert access.git_source == "project"
        assert access.api_source == "project"
        assert access.git_credential == "project token"

    def test_the_bitbucket_token_is_the_one_that_counts(self) -> None:
        access = ForgeAccess.resolve(
            settings(forge={"kind": "bitbucket"}, github_token=NOT_A_TOKEN), set()
        )
        assert access.git_credential == "none"
        assert "BITBUCKET_TOKEN" in access.warnings[0]


class TestOverSsh:
    def test_a_deploy_key_picks_the_ssh_url(self) -> None:
        access = ForgeAccess.resolve(
            settings(forge_deploy_key=NOT_A_KEY, github_token=NOT_A_TOKEN), {"FORGE_DEPLOY_KEY"}
        )
        assert access.transport == "ssh"
        assert access.clone_url == "git@github.com:acme/widgets.git"
        assert access.git_credential == "project deploy key"
        assert access.api_credential == "platform token"
        assert access.ok()

    def test_a_key_with_no_token_warns_about_the_api(self) -> None:
        access = ForgeAccess.resolve(settings(forge_deploy_key=NOT_A_KEY), {"FORGE_DEPLOY_KEY"})
        assert access.git_credential == "project deploy key"
        assert access.api_credential == "none"
        assert len(access.warnings) == 1
        assert "pull request" in access.warnings[0]

    def test_an_ssh_url_with_no_key_warns(self) -> None:
        access = ForgeAccess.resolve(
            settings(
                forge={"repo_url": "git@github.com:acme/widgets.git"}, github_token=NOT_A_TOKEN
            ),
            set(),
        )
        assert access.transport == "ssh"
        assert access.git_credential == "the host's own ssh"
        assert "FORGE_DEPLOY_KEY" in access.warnings[0]

    def test_a_key_beside_an_https_url_is_a_warning(self) -> None:
        access = ForgeAccess.resolve(
            settings(
                forge={"repo_url": "https://github.com/acme/widgets.git"},
                forge_deploy_key=NOT_A_KEY,
                github_token=NOT_A_TOKEN,
            ),
            {"FORGE_DEPLOY_KEY"},
        )
        assert access.transport == "https"
        assert any("not SSH" in warning for warning in access.warnings)

    def test_a_key_on_bitbucket_cloud_cannot_push(self) -> None:
        access = ForgeAccess.resolve(
            settings(
                forge={"kind": "bitbucket"}, forge_deploy_key=NOT_A_KEY, bitbucket_token=NOT_A_TOKEN
            ),
            {"FORGE_DEPLOY_KEY"},
        )
        assert any("read only" in w or "cannot push" in w for w in access.warnings)

    def test_a_key_on_data_center_is_fine(self) -> None:
        access = ForgeAccess.resolve(
            settings(
                forge={
                    "kind": "bitbucket",
                    "base_url": "https://git.example.invalid",
                    "org": "SOD",
                },
                forge_deploy_key=NOT_A_KEY,
                bitbucket_token=NOT_A_TOKEN,
            ),
            {"FORGE_DEPLOY_KEY"},
        )
        assert access.clone_url == "ssh://git@git.example.invalid:7999/SOD/widgets.git"
        assert access.ok()


class TestLocal:
    def test_a_path_needs_nothing(self, tmp_path: Any) -> None:
        access = ForgeAccess.resolve(settings(forge={"repo_url": str(tmp_path)}), set())
        assert access.transport == "local"
        assert access.git_credential == "none needed"
        assert access.api_credential == "none"
        assert access.ok()


class TestRequire:
    def test_the_first_warning_raises(self) -> None:
        with pytest.raises(ForgeAuthError, match="token"):
            ForgeAccess.resolve(settings(), set()).require()

    def test_a_clean_picture_passes(self) -> None:
        ForgeAccess.resolve(settings(github_token=NOT_A_TOKEN), set()).require()
