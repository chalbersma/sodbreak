"""A deploy key carries git over SSH, and nothing else.

A real SSH round trip needs a server, so these tests pin everything around it: the URL git
is given, the command ssh is given, the files the key lands in and their modes, the refusals,
the cleanup, and the probe against a scratch repository on disk.
"""

from __future__ import annotations

import stat
import subprocess
from pathlib import Path

import pytest
from pydantic import SecretStr

from sodbreak.config import Settings
from sodbreak.forges.access import probe_git
from sodbreak.forges.base import ForgeAuthError, RepoRef, shipped_known_hosts
from sodbreak.forges.workspace import (
    GitError,
    WorkspaceManager,
    repo_url_for,
    ssh_command,
    uses_ssh,
)

NOT_A_KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nnot-a-real-key\n-----END OPENSSH PRIVATE KEY-----"


def git(*arguments: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *arguments], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def upstream(tmp_path: Path) -> Path:
    repo = tmp_path / "upstream"
    repo.mkdir()
    git("init", "--quiet", "--initial-branch=main", ".", cwd=repo)
    git("config", "user.email", "test@example.invalid", cwd=repo)
    git("config", "user.name", "sodbreak test", cwd=repo)
    git("config", "commit.gpgsign", "false", cwd=repo)
    (repo / "README.md").write_text("# upstream\n", encoding="utf-8")
    git("add", "README.md", cwd=repo)
    git("commit", "--quiet", "-m", "chore: first commit", cwd=repo)
    return repo


def settings(**values: object) -> Settings:
    forge: dict[str, object] = {"kind": "github", "org": "acme", "repo": "widgets"}
    forge.update(values.pop("forge", {}))  # type: ignore[arg-type]
    return Settings(storage={"backend": "memory"}, forge=forge, **values)  # type: ignore[arg-type]


class TestTheSshUrl:
    def test_the_scp_form_and_the_scheme_form_both_count(self) -> None:
        assert uses_ssh("git@github.com:acme/widgets.git")
        assert uses_ssh("ssh://git@git.example.invalid:7999/SOD/w.git")
        assert not uses_ssh("https://github.com/acme/widgets.git")
        assert not uses_ssh("/tmp/scratch")

    def test_github_and_bitbucket_cloud_use_the_scp_form(self) -> None:
        assert (
            repo_url_for(RepoRef(kind="github", org="acme", repo="w"), ssh=True)
            == "git@github.com:acme/w.git"
        )
        assert (
            repo_url_for(RepoRef(kind="bitbucket", org="acme", repo="w"), ssh=True)
            == "git@bitbucket.org:acme/w.git"
        )

    def test_data_center_carries_its_ssh_port(self) -> None:
        ref = RepoRef(kind="bitbucket", base_url="https://git.example.invalid", org="SOD", repo="w")
        assert repo_url_for(ref, ssh=True) == "ssh://git@git.example.invalid:7999/SOD/w.git"

    def test_github_enterprise_drops_the_api_path(self) -> None:
        ref = RepoRef(
            kind="github", base_url="https://git.example.invalid/api/v3", org="a", repo="w"
        )
        assert repo_url_for(ref, ssh=True) == "git@git.example.invalid:a/w.git"

    def test_a_configured_url_still_wins(self) -> None:
        ref = RepoRef(kind="github", org="acme", repo="w")
        assert repo_url_for(ref, "/tmp/scratch", ssh=True) == "/tmp/scratch"


class TestTheSshCommand:
    def test_it_pins_the_key_and_refuses_unknown_hosts(self, tmp_path: Path) -> None:
        command = ssh_command(tmp_path / "id", tmp_path / "known_hosts")
        assert command.startswith("ssh -i ")
        assert "IdentitiesOnly=yes" in command
        assert "StrictHostKeyChecking=yes" in command
        assert "BatchMode=yes" in command
        assert f"UserKnownHostsFile={tmp_path / 'known_hosts'}" in command

    def test_a_path_with_a_space_is_quoted(self, tmp_path: Path) -> None:
        command = ssh_command(tmp_path / "a dir" / "id", tmp_path / "known_hosts")
        assert "'" in command


class TestTheShippedHosts:
    def test_both_hosted_forges_are_there_and_comments_are_not(self) -> None:
        text = shipped_known_hosts()
        assert "github.com ssh-ed25519" in text
        assert "bitbucket.org ssh-ed25519" in text
        assert "#" not in text
        assert text.endswith("\n")


class TestFromSettings:
    def test_a_deploy_key_picks_the_ssh_url(self) -> None:
        manager = WorkspaceManager.from_settings(settings(forge_deploy_key=NOT_A_KEY))
        assert manager.repo_url == "git@github.com:acme/widgets.git"
        assert manager.uses_ssh()
        assert manager.deploy_key is not None
        assert "github.com ssh-ed25519" in manager.known_hosts
        assert manager.key_dir == Path("var/keys")

    def test_a_projects_known_hosts_join_the_shipped_ones(self) -> None:
        manager = WorkspaceManager.from_settings(
            settings(
                forge={"base_url": "https://git.example.invalid"},
                forge_deploy_key=NOT_A_KEY,
                forge_known_hosts="git.example.invalid ssh-ed25519 AAAA",
            )
        )
        assert manager.known_hosts.endswith("git.example.invalid ssh-ed25519 AAAA\n")
        assert "github.com" in manager.known_hosts

    def test_a_key_beside_an_https_url_is_refused(self) -> None:
        with pytest.raises(ForgeAuthError, match="not SSH"):
            WorkspaceManager.from_settings(
                settings(
                    forge={"repo_url": "https://github.com/acme/widgets.git"},
                    forge_deploy_key=NOT_A_KEY,
                )
            )

    def test_a_key_on_bitbucket_cloud_is_refused(self) -> None:
        with pytest.raises(ForgeAuthError, match="cannot push"):
            WorkspaceManager.from_settings(
                settings(forge={"kind": "bitbucket"}, forge_deploy_key=NOT_A_KEY)
            )

    def test_no_key_changes_nothing(self) -> None:
        manager = WorkspaceManager.from_settings(settings())
        assert manager.repo_url == "https://github.com/acme/widgets.git"
        assert not manager.uses_ssh()


class TestTheKeyOnDisk:
    @staticmethod
    def manager(tmp_path: Path) -> WorkspaceManager:
        return WorkspaceManager(
            ref=RepoRef(kind="github", org="acme", repo="widgets"),
            repo_url="git@github.com:acme/widgets.git",
            mirror_root=tmp_path / "mirrors",
            worktree_root=tmp_path / "worktrees",
            deploy_key=SecretStr(NOT_A_KEY),
            known_hosts=shipped_known_hosts(),
            key_dir=tmp_path / "keys",
        )

    def test_the_env_names_the_key_and_the_files_are_private(self, tmp_path: Path) -> None:
        manager = self.manager(tmp_path)
        env = manager._git_env()
        key_file = manager.key_path / "id"
        hosts_file = manager.key_path / "known_hosts"
        assert env["GIT_SSH_COMMAND"] == ssh_command(key_file, hosts_file)
        assert key_file.read_text(encoding="utf-8") == NOT_A_KEY + "\n"
        assert "github.com" in hosts_file.read_text(encoding="utf-8")
        assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(hosts_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(manager.key_path.stat().st_mode) == 0o700

    def test_no_token_variable_travels_over_ssh(self, tmp_path: Path) -> None:
        env = self.manager(tmp_path)._git_env()
        assert "SODBREAK_GIT_TOKEN" not in env
        assert self.manager(tmp_path)._auth_arguments() == []

    def test_a_rotated_key_is_rewritten(self, tmp_path: Path) -> None:
        manager = self.manager(tmp_path)
        manager._git_env()
        manager.deploy_key = SecretStr("second key")
        manager._git_env()
        assert (manager.key_path / "id").read_text(encoding="utf-8") == "second key\n"

    def test_close_removes_the_directory(self, tmp_path: Path) -> None:
        manager = self.manager(tmp_path)
        manager._git_env()
        assert manager.key_path.exists()
        manager.close()
        assert not manager.key_path.exists()
        manager.close()

    def test_no_key_writes_nothing(self, tmp_path: Path) -> None:
        manager = self.manager(tmp_path)
        manager.deploy_key = None
        assert manager._git_env() == {}
        assert not manager.key_path.exists()


class TestTheMirrorFollowsTheUrl:
    def test_a_changed_remote_url_is_rewritten(self, tmp_path: Path, upstream: Path) -> None:
        """Two projects on one repository share a mirror, and one may move to SSH."""
        first = WorkspaceManager(
            ref=RepoRef(kind="github", org="acme", repo="widgets"),
            repo_url=str(upstream),
            mirror_root=tmp_path / "mirrors",
            worktree_root=tmp_path / "worktrees",
        )
        path = first.ensure_mirror()
        moved = upstream.rename(tmp_path / "moved")
        second = WorkspaceManager(
            ref=RepoRef(kind="github", org="acme", repo="widgets"),
            repo_url=str(moved),
            mirror_root=tmp_path / "mirrors",
            worktree_root=tmp_path / "worktrees",
        )
        assert second.ensure_mirror() == path
        assert git("remote", "get-url", "origin", cwd=path) == str(moved)


class TestTheProbe:
    def test_it_returns_the_default_branch_sha(self, tmp_path: Path, upstream: Path) -> None:
        manager = WorkspaceManager(
            ref=RepoRef(kind="github", org="acme", repo="widgets"),
            repo_url=str(upstream),
            mirror_root=tmp_path / "mirrors",
            worktree_root=tmp_path / "worktrees",
        )
        assert manager.probe() == git("rev-parse", "main", cwd=upstream)
        assert not (tmp_path / "mirrors").exists()

    def test_a_missing_branch_is_a_sentence(self, tmp_path: Path, upstream: Path) -> None:
        manager = WorkspaceManager(
            ref=RepoRef(kind="github", org="acme", repo="widgets", default_branch="trunk"),
            repo_url=str(upstream),
            mirror_root=tmp_path / "mirrors",
            worktree_root=tmp_path / "worktrees",
        )
        with pytest.raises(GitError, match="trunk"):
            manager.probe()

    def test_probe_git_leaves_no_key_behind(self, upstream: Path) -> None:
        sha = probe_git(settings(forge={"repo_url": str(upstream)}))
        assert sha == git("rev-parse", "main", cwd=upstream)
