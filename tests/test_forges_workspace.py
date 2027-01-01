"""Tests for the mirror, the worktrees, and the push gate.

These tests run real git against real directories under the pytest temporary path. A
mocked git would prove nothing here, because every claim in this module is a claim about
what git itself does.

Four properties carry the weight.

1. **A refresh never deletes a work branch.** The mirror fetches into
   ``refs/remotes/origin/*``, so ``--prune`` touches remote tracking refs only. A
   ``--mirror`` clone would prune every local branch the remote lacks, which is exactly
   the set of work branches.
2. **The push refuses the default branch.** This is the human gate, so it gets a direct
   test rather than an inherited one.
3. **The token never appears in an argument or in a config file.** It travels in the
   process environment, through a credential helper.
4. **Adding a worktree twice keeps the work.** A worker that restarts mid cycle must not
   reset the branch.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from sodbreak.config import load_settings
from sodbreak.forges.base import ProtectedBranchError, RepoRef
from sodbreak.forges.workspace import (
    DEFAULT_GIT_USERNAME,
    GIT_USERNAMES,
    SCRATCH_DIR,
    TOKEN_ENV,
    Commit,
    GitError,
    Workspace,
    WorkspaceManager,
    commit_message,
    credential_helper,
    repo_url_for,
    run_git,
)

requires_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def git(*arguments: str, cwd: Path) -> str:
    """Run one git command in a test fixture.

    :param arguments: The git arguments.
    :param cwd: The working directory.
    :returns: The standard output.
    """
    return run_git(list(arguments), cwd=cwd)


def commit_file(repo: Path, name: str, text: str, message: str) -> None:
    """Write one file and commit it.

    :param repo: The repository root.
    :param name: The file name.
    :param text: The file content.
    :param message: The commit message.
    """
    (repo / name).write_text(text, encoding="utf-8")
    git("add", name, cwd=repo)
    git("commit", "--quiet", "-m", message, cwd=repo)


@pytest.fixture
def upstream(tmp_path: Path) -> Path:
    """Build a small git repository that stands in for the forge.

    The identity and the default branch are set on the repository, not globally, so the
    test leaves no trace in the developer's git configuration.

    :param tmp_path: The pytest temporary directory.
    :returns: The repository root.
    """
    repo = tmp_path / "upstream"
    repo.mkdir()
    git("init", "--quiet", "--initial-branch=main", ".", cwd=repo)
    git("config", "user.email", "test@example.invalid", cwd=repo)
    git("config", "user.name", "sodbreak test", cwd=repo)
    git("config", "commit.gpgsign", "false", cwd=repo)
    commit_file(repo, "README.md", "# upstream\n", "chore: first commit")
    return repo


@pytest.fixture
def manager(tmp_path: Path, upstream: Path) -> WorkspaceManager:
    """Build a manager pointed at the scratch upstream repository.

    :param tmp_path: The pytest temporary directory.
    :param upstream: The stand-in forge repository.
    :returns: The manager.
    """
    return WorkspaceManager(
        ref=RepoRef(kind="github", org="acme", repo="widgets"),
        repo_url=str(upstream),
        mirror_root=tmp_path / "mirrors",
        worktree_root=tmp_path / "worktrees",
    )


class TestTheCloneUrl:
    """A URL comes from configuration, or from the hosted default for the kind."""

    def test_a_configured_url_wins(self) -> None:
        ref = RepoRef(org="acme", repo="widgets")
        assert repo_url_for(ref, "/tmp/scratch") == "/tmp/scratch"

    def test_github_has_a_hosted_default(self) -> None:
        ref = RepoRef(kind="github", org="acme", repo="widgets")
        assert repo_url_for(ref) == "https://github.com/acme/widgets.git"

    def test_bitbucket_has_a_hosted_default(self) -> None:
        ref = RepoRef(kind="bitbucket", org="acme", repo="widgets")
        assert repo_url_for(ref) == "https://bitbucket.org/acme/widgets.git"

    def test_an_unknown_kind_asks_for_a_url(self) -> None:
        """Guessing a URL for an unknown host would fail later and less clearly."""
        ref = RepoRef(kind="gitea", org="acme", repo="widgets")
        with pytest.raises(GitError, match=r"forge\.repo_url"):
            repo_url_for(ref)

    def test_bitbucket_data_center_serves_git_under_scm(self) -> None:
        """The defect this class missed. A Data Center clone needs the /scm prefix.

        The old code ignored ``base_url`` outright, so every Data Center cycle cloned from
        bitbucket.org instead. The clone either failed on a repository that does not exist
        there, or it succeeded against somebody else's repository of the same name.
        """
        ref = RepoRef(kind="bitbucket", base_url="https://git.example.invalid", org="SOD", repo="w")
        assert repo_url_for(ref) == "https://git.example.invalid/scm/SOD/w.git"

    def test_a_trailing_slash_does_not_double(self) -> None:
        ref = RepoRef(
            kind="bitbucket", base_url="https://git.example.invalid/", org="SOD", repo="w"
        )
        assert repo_url_for(ref) == "https://git.example.invalid/scm/SOD/w.git"

    def test_github_enterprise_serves_git_at_the_root(self) -> None:
        """Only Bitbucket Data Center uses a prefix."""
        ref = RepoRef(kind="github", base_url="https://git.example.invalid", org="acme", repo="w")
        assert repo_url_for(ref) == "https://git.example.invalid/acme/w.git"

    @pytest.mark.parametrize(
        "base_url",
        ["https://git.example.invalid/api/v3", "https://git.example.invalid/api/v3/"],
    )
    def test_the_github_enterprise_api_path_leaves_the_clone_url(self, base_url: str) -> None:
        """A correct GitHub Enterprise base URL carries a path that git must not see.

        That product serves its API under ``/api/v3`` and its git at the root. So the one
        value a person has to set for the API is wrong for a clone, and a clone that keeps
        the path answers 404.
        """
        ref = RepoRef(kind="github", base_url=base_url, org="acme", repo="w")
        assert repo_url_for(ref) == "https://git.example.invalid/acme/w.git"

    def test_the_api_path_strip_leaves_bitbucket_alone(self) -> None:
        """Bitbucket Data Center never serves an API under that path, so nothing changes."""
        ref = RepoRef(kind="bitbucket", base_url="https://git.example.invalid", org="SOD", repo="w")
        assert repo_url_for(ref) == "https://git.example.invalid/scm/SOD/w.git"

    @pytest.mark.parametrize("base_url", ["https://bitbucket.org", "https://api.bitbucket.org", ""])
    def test_a_cloud_base_url_never_reaches_the_clone_url(self, base_url: str) -> None:
        """Cloud serves its API from one host and its git from another.

        So a configured Cloud host is an API root, and putting it in a clone URL would
        reach a host that serves no git. The hosted site wins for every Cloud value.
        """
        ref = RepoRef(kind="bitbucket", base_url=base_url, org="acme", repo="widgets")
        assert repo_url_for(ref) == "https://bitbucket.org/acme/widgets.git"

    def test_the_clone_url_and_the_api_agree_on_the_product(self) -> None:
        """Two layers read `forge.base_url`, and a disagreement opens the wrong pull request.

        A clone from Data Center with an API call to Cloud would commit to one repository
        and open a pull request against another. Both read `bitbucket_cloud` now, so this
        test asserts the join rather than either half.
        """
        from sodbreak.forges.base import bitbucket_cloud
        from sodbreak.forges.workspace import DATA_CENTER_GIT_PREFIX

        for base_url in ("", "https://bitbucket.org", "https://git.example.invalid"):
            ref = RepoRef(kind="bitbucket", base_url=base_url, org="SOD", repo="w")
            prefixed = DATA_CENTER_GIT_PREFIX in repo_url_for(ref)
            assert prefixed is not bitbucket_cloud(base_url), base_url


class TestRunningGit:
    """One helper runs every git command, so one place sets the prompt behavior."""

    @requires_git
    def test_the_output_comes_back_stripped(self, upstream: Path) -> None:
        assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=upstream) == "main"

    @requires_git
    def test_a_failure_names_the_command_and_the_reason(self, upstream: Path) -> None:
        with pytest.raises(GitError, match="git rev-parse"):
            git("rev-parse", "--verify", "refs/heads/absent", cwd=upstream)

    @requires_git
    def test_the_terminal_prompt_is_off(self, tmp_path: Path) -> None:
        """An unattended worker must fail on a missing credential, not wait on a prompt."""
        with pytest.raises(GitError):
            run_git(["ls-remote", "https://127.0.0.1:1/absent.git"], cwd=tmp_path)

    def test_an_absent_binary_says_where_to_get_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("sodbreak.forges.workspace.shutil.which", lambda _: None)
        with pytest.raises(GitError, match="mise install"):
            run_git(["status"])


@requires_git
class TestTheMirror:
    """One bare mirror per repository, shared by every worktree."""

    def test_the_first_call_creates_it(self, manager: WorkspaceManager) -> None:
        path = manager.ensure_mirror()
        assert (path / "HEAD").exists()
        assert path == manager.mirror_path

    def test_a_second_call_is_harmless(self, manager: WorkspaceManager) -> None:
        first = manager.ensure_mirror()
        assert manager.ensure_mirror() == first

    def test_the_refspec_fetches_into_remote_tracking_refs(self, manager: WorkspaceManager) -> None:
        """This one line is what keeps a prune from deleting every work branch."""
        path = manager.ensure_mirror()
        configured = git("config", "remote.origin.fetch", cwd=path)
        assert configured == "+refs/heads/*:refs/remotes/origin/*"

    def test_the_default_branch_arrives_as_a_remote_ref(self, manager: WorkspaceManager) -> None:
        path = manager.ensure_mirror()
        assert git("rev-parse", "--verify", manager.base_ref(), cwd=path)

    def test_automatic_garbage_collection_is_off(self, manager: WorkspaceManager) -> None:
        """Worktrees share the object store, so two concurrent collections corrupt it."""
        path = manager.ensure_mirror()
        assert git("config", "gc.auto", cwd=path) == "0"

    def test_a_refresh_picks_up_a_new_upstream_commit(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        manager.ensure_mirror()
        commit_file(upstream, "second.txt", "two\n", "feat: a second commit")
        manager.refresh()
        log = git("log", "--oneline", manager.base_ref(), cwd=manager.mirror_path)
        assert "a second commit" in log

    def test_a_refresh_keeps_a_work_branch(self, manager: WorkspaceManager) -> None:
        """The failure this guards deletes a cycle's work and reports success."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "added.txt", "x\n", "feat: add a file")
        manager.refresh()
        assert manager.commits(workspace)

    def test_garbage_collection_runs_on_demand(self, manager: WorkspaceManager) -> None:
        manager.ensure_mirror()
        manager.collect_garbage()
        assert (manager.mirror_path / "objects").is_dir()


def commit_file_in(worktree: Path, name: str, text: str, message: str) -> None:
    """Commit one file inside a worktree, with a local identity.

    A worktree inherits the mirror's configuration, and the mirror holds no identity. So
    the commit needs one, and setting it locally keeps the test out of the developer's
    global configuration.

    :param worktree: The working tree root.
    :param name: The file name.
    :param text: The file content.
    :param message: The commit message.
    """
    git("config", "user.email", "agent@example.invalid", cwd=worktree)
    git("config", "user.name", "sodbreak agent", cwd=worktree)
    git("config", "commit.gpgsign", "false", cwd=worktree)
    commit_file(worktree, name, text, message)


@requires_git
class TestAddingAWorkspace:
    """One worktree per issue, on its own work branch."""

    def test_the_directory_and_the_branch_appear(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        assert workspace.path.is_dir()
        assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=workspace.path) == "sodbreak/sod-1"

    def test_the_working_tree_holds_the_upstream_files(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        assert (workspace.path / "README.md").exists()

    def test_the_path_carries_the_issue_key(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-7", "sodbreak/sod-7")
        assert workspace.path.name == "SOD-7"
        assert workspace.name == "SOD-7"

    def test_the_default_branch_is_refused(self, manager: WorkspaceManager) -> None:
        with pytest.raises(ProtectedBranchError, match="default branch"):
            manager.add("SOD-1", "main")

    def test_a_branch_without_the_prefix_is_refused(self, manager: WorkspaceManager) -> None:
        """The prefix is how a reviewer and the cleanup task find sodbreak's branches."""
        with pytest.raises(ProtectedBranchError, match="prefix"):
            manager.add("SOD-1", "feature/whatever")

    def test_two_issues_get_two_working_trees(self, manager: WorkspaceManager) -> None:
        first = manager.add("SOD-1", "sodbreak/sod-1")
        second = manager.add("SOD-2", "sodbreak/sod-2")
        assert first.path != second.path
        assert first.path.parent == second.path.parent

    def test_adding_twice_keeps_the_commits(self, manager: WorkspaceManager) -> None:
        """A worker that restarts mid cycle must not reset the branch."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "work.txt", "progress\n", "feat: progress")
        again = manager.add("SOD-1", "sodbreak/sod-1")
        assert again.path == workspace.path
        assert [commit.subject for commit in manager.commits(again)] == ["feat: progress"]

    def test_a_branch_from_a_previous_attempt_is_reused(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "work.txt", "progress\n", "feat: progress")
        manager.remove(workspace)
        reopened = manager.add("SOD-1", "sodbreak/sod-1")
        assert [commit.subject for commit in manager.commits(reopened)] == ["feat: progress"]

    def test_a_foreign_directory_in_the_way_is_an_error(self, manager: WorkspaceManager) -> None:
        path = manager.worktree_path("SOD-9")
        path.mkdir(parents=True)
        (path / "surprise.txt").write_text("not a worktree\n", encoding="utf-8")
        with pytest.raises(GitError, match="not a git worktree"):
            manager.add("SOD-9", "sodbreak/sod-9")

    def test_a_worktree_on_another_branch_is_an_error(self, manager: WorkspaceManager) -> None:
        manager.add("SOD-1", "sodbreak/sod-1")
        with pytest.raises(GitError, match="wants"):
            manager.add("SOD-1", "sodbreak/sod-1-retry")


@requires_git
class TestTheScratchExclusion:
    """The harness writes scratch files inside the working directory."""

    def test_the_entry_lands_in_the_exclude_file(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        exclude = manager.exclude_scratch(workspace.path)
        assert SCRATCH_DIR in exclude.read_text(encoding="utf-8").splitlines()

    def test_the_entry_lands_once(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        exclude = manager.exclude_scratch(workspace.path)
        manager.exclude_scratch(workspace.path)
        lines = exclude.read_text(encoding="utf-8").splitlines()
        assert lines.count(SCRATCH_DIR) == 1

    def test_git_actually_ignores_the_scratch_directory(self, manager: WorkspaceManager) -> None:
        """The claim is about git's behavior, so the test asks git."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        scratch = workspace.path / SCRATCH_DIR.rstrip("/")
        scratch.mkdir()
        (scratch / "state.json").write_text("{}\n", encoding="utf-8")
        assert manager.is_dirty(workspace) is False

    def test_the_repository_gitignore_stays_untouched(self, manager: WorkspaceManager) -> None:
        """The platform must not commit a change it did not plan."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        manager.exclude_scratch(workspace.path)
        assert not (workspace.path / ".gitignore").exists()


def push_to_origin(upstream: Path, branch: str, name: str, text: str, message: str) -> str:
    """Commit one file on a work branch inside the stand-in forge repository.

    This plays the part of a person who cloned the repository, fixed what the agent could
    not, and pushed. The stand-in forge is a normal repository with ``main`` checked out,
    so the helper moves off ``main`` and back again. ``switch -c`` creates the branch, and
    plain ``switch`` reuses one a push already put there.

    :param upstream: The stand-in forge repository root.
    :param branch: The work branch.
    :param name: The file name.
    :param text: The file content.
    :param message: The commit message.
    :returns: The short sha of the new commit.
    """
    try:
        git("switch", "--quiet", branch, cwd=upstream)
    except GitError:
        git("switch", "--quiet", "-c", branch, cwd=upstream)
    commit_file(upstream, name, text, message)
    sha = git("rev-parse", "--short", "HEAD", cwd=upstream)
    git("switch", "--quiet", "main", cwd=upstream)
    return sha


@requires_git
class TestRefreshingFromOrigin:
    """A person who fixed the branch by hand and pushed may ask a retry to start there.

    The whole feature exists because nothing else in this module moves a work branch. The
    mirror fetches a pushed commit into ``refs/remotes/origin/``, and ``refs/heads/`` stays
    where sodbreak left it.
    """

    def test_the_branch_moves_to_the_pushed_commit(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        sha = push_to_origin(upstream, "sodbreak/sod-1", "fix.txt", "by hand\n", "fix: by hand")
        assert manager.refresh_branch(workspace) == sha

    def test_the_pushed_file_lands_in_the_working_tree(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        push_to_origin(upstream, "sodbreak/sod-1", "fix.txt", "by hand\n", "fix: by hand")
        manager.refresh_branch(workspace)
        assert (workspace.path / "fix.txt").read_text(encoding="utf-8") == "by hand\n"

    def test_a_commit_the_agent_wrote_is_discarded(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        """The reset is hard, so the pushed commit wins outright."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "agent.txt", "broken\n", "feat: broken")
        push_to_origin(upstream, "sodbreak/sod-1", "fix.txt", "by hand\n", "fix: by hand")
        manager.refresh_branch(workspace)
        assert [commit.subject for commit in manager.commits(workspace)] == ["fix: by hand"]
        assert not (workspace.path / "agent.txt").exists()

    def test_an_uncommitted_edit_is_discarded(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        """A failed Act run leaves edits behind, and the caller asked for origin's commit."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        (workspace.path / "README.md").write_text("# edited\n", encoding="utf-8")
        push_to_origin(upstream, "sodbreak/sod-1", "fix.txt", "by hand\n", "fix: by hand")
        manager.refresh_branch(workspace)
        assert (workspace.path / "README.md").read_text(encoding="utf-8") == "# upstream\n"

    def test_an_untracked_file_is_discarded(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        (workspace.path / "scratch.txt").write_text("left over\n", encoding="utf-8")
        push_to_origin(upstream, "sodbreak/sod-1", "fix.txt", "by hand\n", "fix: by hand")
        manager.refresh_branch(workspace)
        assert not (workspace.path / "scratch.txt").exists()

    def test_the_harness_scratch_directory_survives(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        """The clean drops the ``-x``, so an excluded path stays. This is the reason why."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        scratch = workspace.path / SCRATCH_DIR.rstrip("/")
        scratch.mkdir()
        (scratch / "state.json").write_text("{}\n", encoding="utf-8")
        push_to_origin(upstream, "sodbreak/sod-1", "fix.txt", "by hand\n", "fix: by hand")
        manager.refresh_branch(workspace)
        assert (scratch / "state.json").exists()

    def test_an_unpushed_branch_is_not_an_error(self, manager: WorkspaceManager) -> None:
        """Nobody pushed, so there is nothing to move to. The cycle keeps what it has."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "agent.txt", "progress\n", "feat: progress")
        assert manager.refresh_branch(workspace) is None
        assert [commit.subject for commit in manager.commits(workspace)] == ["feat: progress"]

    def test_the_default_branch_is_refused(self, manager: WorkspaceManager) -> None:
        """A hard reset onto the default branch is exactly what the gate exists to stop."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        with pytest.raises(ProtectedBranchError, match="default branch"):
            manager.refresh_branch(Workspace(path=workspace.path, branch="main", name="SOD-1"))

    def test_a_branch_without_the_prefix_is_refused(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        with pytest.raises(ProtectedBranchError, match="prefix"):
            manager.refresh_branch(
                Workspace(path=workspace.path, branch="feature/whatever", name="SOD-1")
            )

    def test_a_branch_the_agent_pushed_refreshes_to_itself(self, manager: WorkspaceManager) -> None:
        """No person pushed, so the refresh is a no-op rather than a loss."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "agent.txt", "progress\n", "feat: progress")
        manager.push(workspace)
        before = git("rev-parse", "HEAD", cwd=workspace.path)
        manager.refresh_branch(workspace)
        assert git("rev-parse", "HEAD", cwd=workspace.path) == before


@requires_git
class TestDiscardingTheBranch:
    """A cycle can leave a branch worse than it found it, and a person wants it gone.

    This is the opposite move to the refresh. The refresh takes what origin holds for the
    same branch. The discard takes the default branch, so every commit on the work branch
    goes away.
    """

    def test_the_branch_reads_the_default_branch_tip(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "bad.txt", "wrong\n", "feat: the wrong thing")
        tip = git("rev-parse", "--short", "refs/remotes/origin/main", cwd=workspace.path)
        assert manager.discard_branch(workspace) == tip

    def test_every_commit_on_the_branch_goes_away(self, manager: WorkspaceManager) -> None:
        """``commits`` reads ``base_ref()..HEAD``, so a discarded branch reports nothing."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "one.txt", "1\n", "feat: one")
        commit_file(workspace.path, "two.txt", "2\n", "feat: two")
        manager.discard_branch(workspace)
        assert manager.commits(workspace) == []
        assert not (workspace.path / "one.txt").exists()
        assert not (workspace.path / "two.txt").exists()

    def test_an_uncommitted_edit_goes_away(self, manager: WorkspaceManager) -> None:
        """The hard reset is the promise rather than a side effect."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        (workspace.path / "README.md").write_text("# edited\n", encoding="utf-8")
        manager.discard_branch(workspace)
        assert (workspace.path / "README.md").read_text(encoding="utf-8") == "# upstream\n"

    def test_an_untracked_file_goes_away(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        (workspace.path / "scratch.txt").write_text("left over\n", encoding="utf-8")
        manager.discard_branch(workspace)
        assert not (workspace.path / "scratch.txt").exists()

    def test_the_harness_scratch_directory_survives(self, manager: WorkspaceManager) -> None:
        """The clean carries no ``-x``, so an excluded path stays. Same reason as the refresh."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        scratch = workspace.path / SCRATCH_DIR.rstrip("/")
        scratch.mkdir()
        (scratch / "state.json").write_text("{}\n", encoding="utf-8")
        manager.discard_branch(workspace)
        assert (scratch / "state.json").exists()

    def test_a_commit_a_person_pushed_to_the_default_branch_arrives(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        """The reset runs after the fetch, so the base is the most recent commit."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file(upstream, "later.txt", "later\n", "feat: later on main")
        manager.discard_branch(workspace)
        assert (workspace.path / "later.txt").read_text(encoding="utf-8") == "later\n"

    def test_the_default_branch_is_refused(self, manager: WorkspaceManager) -> None:
        """Resetting the default branch is exactly what the gate exists to stop."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        with pytest.raises(ProtectedBranchError, match="default branch"):
            manager.discard_branch(Workspace(path=workspace.path, branch="main", name="SOD-1"))

    def test_a_branch_without_the_prefix_is_refused(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        with pytest.raises(ProtectedBranchError, match="prefix"):
            manager.discard_branch(
                Workspace(path=workspace.path, branch="feature/whatever", name="SOD-1")
            )


@requires_git
class TestReadingTheWork:
    """The cycle record needs the commits, the diff, and the changed files."""

    def test_a_fresh_workspace_has_no_commits(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        assert manager.commits(workspace) == []

    def test_the_commits_come_back_oldest_first(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "one.txt", "1\n", "feat: one")
        commit_file(workspace.path, "two.txt", "2\n", "feat: two")
        assert [commit.subject for commit in manager.commits(workspace)] == [
            "feat: one",
            "feat: two",
        ]

    def test_a_commit_body_survives_the_parse(self, manager: WorkspaceManager) -> None:
        """The trailers carry the trace, so the body cannot be dropped."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        message = "feat(api): require auth\n\nAdvances: api-authn-authz\nJira: SOD-1\n"
        commit_file_in(workspace.path, "api.py", "x = 1\n", message)
        commit = manager.commits(workspace)[0]
        assert commit.trailer("Advances") == "api-authn-authz"
        assert commit.trailer("Jira") == "SOD-1"

    def test_the_diff_shows_the_change(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "new.py", "print('hi')\n", "feat: add a file")
        assert "+print('hi')" in manager.diff(workspace)

    def test_a_fresh_workspace_has_an_empty_diff(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        assert manager.diff(workspace) == ""

    def test_the_changed_files_are_listed(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "new.py", "x = 1\n", "feat: add a file")
        assert manager.changed_files(workspace) == ["new.py"]

    def test_no_change_lists_no_file(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        assert manager.changed_files(workspace) == []

    def test_an_uncommitted_edit_reads_as_dirty(self, manager: WorkspaceManager) -> None:
        """An agent that edited files and committed nothing produced no pull request."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        (workspace.path / "README.md").write_text("# changed\n", encoding="utf-8")
        assert manager.is_dirty(workspace) is True


class TestTheCommitMessage:
    """Platform code builds the message, so the trailers are guaranteed."""

    def test_the_subject_comes_first(self) -> None:
        assert commit_message("feat: add a thing").splitlines()[0] == "feat: add a thing"

    def test_an_empty_subject_is_refused(self) -> None:
        with pytest.raises(GitError, match="subject"):
            commit_message("   \n ")

    def test_a_multiline_subject_becomes_one_line(self) -> None:
        """Git treats the first line as the subject, so a newline would hide the rest."""
        assert commit_message("feat: one\ntwo") == "feat: one two"

    def test_every_trailer_appears_in_order(self) -> None:
        message = commit_message(
            "feat(api): require auth",
            body="The cycle endpoints were open.",
            targets=["api-authn-authz", "owasp-a01-access-control"],
            step_ids=["step-3", "step-4"],
            work_item_key="SOD-412",
        )
        assert message == (
            "feat(api): require auth\n\n"
            "The cycle endpoints were open.\n\n"
            "Advances: api-authn-authz, owasp-a01-access-control\n"
            "Plan-Step: step-3, step-4\n"
            "Jira: SOD-412"
        )

    def test_the_co_author_reads_last(self) -> None:
        """The trace comes first. A credit is the signature at the bottom."""
        message = commit_message(
            "feat(api): require auth",
            targets=["api-authn-authz"],
            step_ids=["step-3"],
            work_item_key="SOD-412",
            co_authors=["Claude Opus 5.5 <noreply@anthropic.com>"],
        )
        assert message.splitlines()[-1] == (
            "Co-authored-by: Claude Opus 5.5 <noreply@anthropic.com>"
        )

    def test_two_models_get_two_lines(self) -> None:
        """A plan and a run from two models credit both, which is what was asked for."""
        message = commit_message(
            "feat: x",
            co_authors=[
                "Claude Opus 5.5 <noreply@anthropic.com>",
                "deepseek-v3 <noreply@fireworks.ai>",
            ],
        )
        assert message == (
            "feat: x\n\n"
            "Co-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\n"
            "Co-authored-by: deepseek-v3 <noreply@fireworks.ai>"
        )

    def test_the_co_author_shares_the_trailer_block(self) -> None:
        """Git reads one block. A blank line above would end the trailers early."""
        message = commit_message(
            "feat: x",
            body="Why.",
            work_item_key="SOD-1",
            co_authors=["Claude Opus 5.5 <noreply@anthropic.com>"],
        )
        assert "SOD-1\nCo-authored-by:" in message

    def test_no_co_author_adds_no_line(self) -> None:
        """A test run credits nobody, so the message has to read the same as before."""
        assert commit_message("feat: x", work_item_key="SOD-1") == "feat: x\n\nJira: SOD-1"

    def test_a_blank_co_author_is_dropped(self) -> None:
        """An empty credit would read as a line git cannot parse."""
        assert commit_message("feat: x", co_authors=["", "   "]) == "feat: x"

    def test_the_trailers_round_trip_through_the_commit_model(self) -> None:
        """The message and the parser have to agree, or the audit trail breaks."""
        message = commit_message(
            "feat: x",
            targets=["zen-simple"],
            step_ids=["step-1"],
            work_item_key="SOD-9",
        )
        subject, _, body = message.partition("\n\n")
        commit = Commit(sha="0123456", subject=subject, body=body)
        assert commit.trailer("Advances") == "zen-simple"
        assert commit.trailer("Plan-Step") == "step-1"
        assert commit.trailer("Jira") == "SOD-9"

    def test_a_bare_subject_carries_no_trailer_block(self) -> None:
        assert commit_message("chore: tidy") == "chore: tidy"


@requires_git
class TestCommitting:
    """The Act stage commits in platform code, not in the agent's shell."""

    def test_the_commit_lands_on_the_work_branch(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        (workspace.path / "new.py").write_text("x = 1\n", encoding="utf-8")
        commit = manager.commit(workspace, commit_message("feat: add a file"))
        assert commit is not None
        assert commit.subject == "feat: add a file"
        assert manager.changed_files(workspace) == ["new.py"]

    def test_an_untracked_file_gets_staged(self, manager: WorkspaceManager) -> None:
        """An agent writes new files, so a commit that only staged edits would lose them."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        (workspace.path / "deep").mkdir()
        (workspace.path / "deep" / "new.py").write_text("x = 1\n", encoding="utf-8")
        manager.commit(workspace, commit_message("feat: add a file"))
        assert manager.changed_files(workspace) == ["deep/new.py"]

    def test_nothing_to_commit_returns_none(self, manager: WorkspaceManager) -> None:
        """An Act run that changed nothing is a result, not an error."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        assert manager.commit(workspace, commit_message("feat: nothing")) is None
        assert manager.commits(workspace) == []

    def test_an_empty_commit_lands_when_asked(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit = manager.commit(workspace, commit_message("chore: marker"), allow_empty=True)
        assert commit is not None
        assert [found.subject for found in manager.commits(workspace)] == ["chore: marker"]

    def test_the_caller_can_stage_the_commit_itself(self, manager: WorkspaceManager) -> None:
        """A later partial commit per plan step needs the index left alone."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        (workspace.path / "wanted.py").write_text("x = 1\n", encoding="utf-8")
        (workspace.path / "unwanted.py").write_text("y = 2\n", encoding="utf-8")
        git("add", "wanted.py", cwd=workspace.path)
        commit = manager.commit(workspace, commit_message("feat: add one file"), stage_all=False)
        assert commit is not None
        assert manager.changed_files(workspace) == ["wanted.py"]

    def test_nothing_staged_returns_none_when_the_caller_stages(
        self, manager: WorkspaceManager
    ) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        (workspace.path / "new.py").write_text("x = 1\n", encoding="utf-8")
        assert manager.commit(workspace, commit_message("feat: nothing"), stage_all=False) is None

    def test_a_head_with_no_commit_raises(self, manager: WorkspaceManager, tmp_path: Path) -> None:
        """A worker logs the error and moves on, rather than reading an empty sha."""
        empty = tmp_path / "empty"
        empty.mkdir()
        git("init", "--quiet", ".", cwd=empty)
        workspace = Workspace(path=empty, branch="sodbreak/sod-1", name="SOD-1")
        with pytest.raises(GitError):
            manager.head(workspace)

    def test_the_identity_comes_from_the_manager(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        (workspace.path / "new.py").write_text("x = 1\n", encoding="utf-8")
        manager.commit(workspace, commit_message("feat: add a file"))
        assert git("log", "-1", "--format=%an <%ae>", cwd=workspace.path) == (
            "sodbreak <sodbreak@sodbreak.invalid>"
        )

    def test_no_git_configuration_changes(self, manager: WorkspaceManager) -> None:
        """The identity passes through git -c, so a worker leaves no state behind."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        (workspace.path / "new.py").write_text("x = 1\n", encoding="utf-8")
        manager.commit(workspace, commit_message("feat: add a file"))
        with pytest.raises(GitError):
            git("config", "--local", "--get", "user.email", cwd=workspace.path)

    def test_the_trailers_survive_the_round_trip(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        (workspace.path / "api.py").write_text("x = 1\n", encoding="utf-8")
        manager.commit(
            workspace,
            commit_message(
                "feat(api): require auth",
                targets=["api-authn-authz"],
                step_ids=["step-2"],
                work_item_key="SOD-412",
            ),
        )
        commit = manager.commits(workspace)[0]
        assert commit.trailer("Advances") == "api-authn-authz"
        assert commit.trailer("Plan-Step") == "step-2"
        assert commit.trailer("Jira") == "SOD-412"

    def test_both_co_authors_survive_the_round_trip(self, manager: WorkspaceManager) -> None:
        """Git has to hand back two lines for one name, or the credit is lost."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        (workspace.path / "api.py").write_text("x = 1\n", encoding="utf-8")
        manager.commit(
            workspace,
            commit_message(
                "feat(api): require auth",
                work_item_key="SOD-412",
                co_authors=[
                    "Claude Opus 5.5 <noreply@anthropic.com>",
                    "deepseek-v3 <noreply@fireworks.ai>",
                ],
            ),
        )
        commit = manager.commits(workspace)[0]
        assert commit.trailers("Co-authored-by") == [
            "Claude Opus 5.5 <noreply@anthropic.com>",
            "deepseek-v3 <noreply@fireworks.ai>",
        ]

    def test_the_committer_is_sodbreak_and_not_the_model(self, manager: WorkspaceManager) -> None:
        """A co-author is a credit. The author stays the worker that ran the commit."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        (workspace.path / "api.py").write_text("x = 1\n", encoding="utf-8")
        manager.commit(
            workspace,
            commit_message("feat: x", co_authors=["Claude Opus 5.5 <noreply@anthropic.com>"]),
        )
        assert git("log", "-1", "--format=%an <%ae>", cwd=workspace.path) == (
            "sodbreak <sodbreak@sodbreak.invalid>"
        )

    def test_the_scratch_directory_stays_out(self, manager: WorkspaceManager) -> None:
        """The harness writes scratch inside the working tree, and it is not the plan."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        (workspace.path / SCRATCH_DIR).mkdir()
        (workspace.path / SCRATCH_DIR / "state.json").write_text("{}", encoding="utf-8")
        (workspace.path / "new.py").write_text("x = 1\n", encoding="utf-8")
        manager.commit(workspace, commit_message("feat: add a file"))
        assert manager.changed_files(workspace) == ["new.py"]

    def test_a_repository_hook_does_not_run(self, manager: WorkspaceManager) -> None:
        """A hook is a script the agent can write, and it would run outside the sandbox."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        hooks = (
            Path(git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=workspace.path))
            / "hooks"
        )
        hooks.mkdir(parents=True, exist_ok=True)
        hook = hooks / "pre-commit"
        marker = workspace.path / "the-hook-ran"
        hook.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        (workspace.path / "new.py").write_text("x = 1\n", encoding="utf-8")
        assert manager.commit(workspace, commit_message("feat: add a file")) is not None
        assert not marker.exists()

    def test_the_default_branch_is_refused(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        on_main = Workspace(path=workspace.path, branch="main", name="SOD-1")
        with pytest.raises(ProtectedBranchError, match="default branch"):
            manager.commit(on_main, commit_message("feat: nope"))

    def test_the_head_of_a_fresh_workspace_is_the_upstream_commit(
        self, manager: WorkspaceManager
    ) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        assert manager.head(workspace).subject == "chore: first commit"


class TestTheCommitModel:
    """Two helpers read what the commit message carries."""

    def test_the_short_sha_is_seven_characters(self) -> None:
        assert Commit(sha="0123456789abcdef").short_sha() == "0123456"

    def test_an_absent_trailer_returns_none(self) -> None:
        assert Commit(sha="0123456", body="no trailers here").trailer("Jira") is None

    def test_the_last_trailer_wins(self) -> None:
        """A rebase or an amend can leave two. The last one is the current one."""
        body = "Jira: SOD-1\nJira: SOD-2"
        assert Commit(sha="0123456", body=body).trailer("Jira") == "SOD-2"

    def test_every_co_author_reads_back(self) -> None:
        """Two models can write one commit, so one value per name is not enough."""
        body = (
            "Jira: SOD-1\n"
            "Co-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\n"
            "Co-authored-by: deepseek-v3 <noreply@fireworks.ai>"
        )
        assert Commit(sha="0123456", body=body).trailers("Co-authored-by") == [
            "Claude Opus 5.5 <noreply@anthropic.com>",
            "deepseek-v3 <noreply@fireworks.ai>",
        ]

    def test_the_plural_reader_keeps_message_order(self) -> None:
        """The plan ran first, so the president has to read first."""
        body = "Jira: SOD-1\nJira: SOD-2"
        assert Commit(sha="0123456", body=body).trailers("Jira") == ["SOD-1", "SOD-2"]

    def test_an_absent_trailer_reads_as_an_empty_list(self) -> None:
        assert Commit(sha="0123456", body="no trailers here").trailers("Jira") == []


@requires_git
class TestThePushGate:
    """The human gate. The agent commits, and platform code pushes."""

    def test_the_branch_reaches_the_upstream_repository(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "new.py", "x = 1\n", "feat: add a file")
        assert manager.push(workspace) == "sodbreak/sod-1"
        assert git("rev-parse", "--verify", "refs/heads/sodbreak/sod-1", cwd=upstream)

    def test_the_default_branch_is_refused(self, manager: WorkspaceManager) -> None:
        """A push to the default branch would skip the human review entirely."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        hijacked = Workspace(path=workspace.path, branch="main", name="SOD-1")
        with pytest.raises(ProtectedBranchError, match="default branch"):
            manager.push(hijacked)

    def test_the_default_branch_stays_where_it_was(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        """The refusal has to leave the upstream default branch untouched."""
        before = git("rev-parse", "refs/heads/main", cwd=upstream)
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "new.py", "x = 1\n", "feat: add a file")
        manager.push(workspace)
        assert git("rev-parse", "refs/heads/main", cwd=upstream) == before


@requires_git
class TestTheForcedPush:
    """A discarded branch sits behind origin, so the push needs a lease.

    The lease is the whole safety property. A person who pushed a fix to the work branch
    after the mirror last fetched wins the race, and the push fails rather than taking
    their commit away.
    """

    def test_an_ordinary_push_refuses_the_rewind(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        """This is why the force exists. Without it the feature does not work."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "bad.py", "x = 1\n", "feat: the wrong thing")
        manager.push(workspace)
        manager.discard_branch(workspace)
        with pytest.raises(GitError):
            manager.push(workspace)
        assert git("rev-parse", "--verify", "refs/heads/sodbreak/sod-1", cwd=upstream)

    def test_the_forced_push_lands_the_rewind(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "bad.py", "x = 1\n", "feat: the wrong thing")
        manager.push(workspace)
        manager.discard_branch(workspace)
        assert manager.push(workspace, force=True) == "sodbreak/sod-1"
        assert git("rev-parse", "refs/heads/sodbreak/sod-1", cwd=upstream) == git(
            "rev-parse", "refs/heads/main", cwd=upstream
        )

    def test_the_lease_names_the_commit_origin_held(
        self, manager: WorkspaceManager, caplog: pytest.LogCaptureFixture
    ) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "bad.py", "x = 1\n", "feat: the wrong thing")
        held = git("rev-parse", "HEAD", cwd=workspace.path)
        manager.push(workspace)
        manager.discard_branch(workspace)
        with caplog.at_level("INFO"):
            manager.push(workspace, force=True)
        assert f"carries a lease on {held}" in caplog.text

    def test_a_commit_pushed_after_the_fetch_stops_the_push(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        """The check that protects a person's own pushed fix."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "bad.py", "x = 1\n", "feat: the wrong thing")
        manager.push(workspace)
        manager.discard_branch(workspace)
        saved = push_to_origin(upstream, "sodbreak/sod-1", "fix.txt", "by hand\n", "fix: by hand")
        with pytest.raises(GitError):
            manager.push(workspace, force=True)
        assert git("rev-parse", "--short", "refs/heads/sodbreak/sod-1", cwd=upstream) == saved

    def test_a_branch_origin_never_saw_needs_no_lease(
        self, manager: WorkspaceManager, upstream: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A lease on a branch that does not exist would refuse every first push."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "new.py", "x = 1\n", "feat: add a file")
        with caplog.at_level("INFO"):
            assert manager.push(workspace, force=True) == "sodbreak/sod-1"
        assert "needs no lease" in caplog.text
        assert git("rev-parse", "--verify", "refs/heads/sodbreak/sod-1", cwd=upstream)

    def test_the_default_branch_is_refused_before_any_lease(
        self, manager: WorkspaceManager
    ) -> None:
        """The gate runs first, so a force cannot reach the default branch."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        hijacked = Workspace(path=workspace.path, branch="main", name="SOD-1")
        with pytest.raises(ProtectedBranchError, match="default branch"):
            manager.push(hijacked, force=True)


@requires_git
class TestRemovingAWorkspace:
    """Cleanup has to survive a crashed worker."""

    def test_removing_takes_the_directory_away(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        manager.remove(workspace)
        assert not workspace.path.exists()

    def test_removing_keeps_the_branch(self, manager: WorkspaceManager) -> None:
        """A pull request points at the branch, and a reviewer needs it until the merge."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        manager.remove(workspace)
        assert git("rev-parse", "--verify", "refs/heads/sodbreak/sod-1", cwd=manager.mirror_path)

    def test_pruning_recovers_from_a_deleted_directory(self, manager: WorkspaceManager) -> None:
        """A crashed worker leaves a registration behind, and git then refuses the name."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        shutil.rmtree(workspace.path)
        manager.prune()
        assert manager.add("SOD-1", "sodbreak/sod-1").path == workspace.path


class TestTheCredentialHandling:
    """A token in a URL lands in .git/config and in ps output."""

    def test_a_local_path_needs_no_helper(self, manager: WorkspaceManager) -> None:
        manager.token = SecretStr("secret-token")
        assert manager._auth_arguments() == []
        assert manager._git_env() == {}

    def test_an_https_url_gets_a_helper(self, tmp_path: Path) -> None:
        manager = WorkspaceManager(
            ref=RepoRef(org="acme", repo="widgets"),
            repo_url="https://github.com/acme/widgets.git",
            mirror_root=tmp_path / "mirrors",
            worktree_root=tmp_path / "worktrees",
            token=SecretStr("secret-token"),
        )
        expected = credential_helper(DEFAULT_GIT_USERNAME)
        assert manager._auth_arguments() == ["-c", f"credential.helper={expected}"]

    @pytest.mark.parametrize(
        ("kind", "username"), [("github", "x-access-token"), ("bitbucket", "x-token-auth")]
    )
    def test_the_kind_picks_the_user_name(
        self, monkeypatch: pytest.MonkeyPatch, no_config_file: Path, kind: str, username: str
    ) -> None:
        """Bitbucket Cloud refuses an access token under any other name.

        So a shared user name would clone on one forge and fail on the other. The failure
        reads as a bad token rather than as a wrong user name, which is why this is a test.
        """
        monkeypatch.setenv("SODBREAK_FORGE_KIND", kind)
        manager = WorkspaceManager.from_settings(load_settings(), token=SecretStr("t"))
        assert manager.git_username == username
        assert username in credential_helper(manager.git_username)

    def test_a_configured_user_name_wins(
        self, monkeypatch: pytest.MonkeyPatch, no_config_file: Path
    ) -> None:
        """A forge sodbreak never heard of needs an escape hatch."""
        monkeypatch.setenv("SODBREAK_FORGE_GIT_USERNAME", "someone")
        assert WorkspaceManager.from_settings(load_settings()).git_username == "someone"

    def test_every_known_kind_has_a_user_name(self) -> None:
        """`forge_for` and this mapping must agree, or one kind falls back in silence."""
        from sodbreak.forges.bitbucket import BitbucketForge
        from sodbreak.forges.github import GitHubForge

        assert set(GIT_USERNAMES) == {GitHubForge.kind, BitbucketForge.kind}

    def test_the_helper_holds_no_token(self) -> None:
        """The user name is not a secret. The token still travels in the environment."""
        assert "secret" not in credential_helper("x-token-auth")
        assert TOKEN_ENV in credential_helper("x-token-auth")

    def test_the_token_travels_in_the_environment(self, tmp_path: Path) -> None:
        manager = WorkspaceManager(
            ref=RepoRef(org="acme", repo="widgets"),
            repo_url="https://github.com/acme/widgets.git",
            mirror_root=tmp_path / "mirrors",
            worktree_root=tmp_path / "worktrees",
            token=SecretStr("secret-token"),
        )
        assert manager._git_env() == {TOKEN_ENV: "secret-token"}

    def test_no_argument_holds_the_token(self, tmp_path: Path) -> None:
        """This is the property that matters. The helper names the variable, not the value."""
        manager = WorkspaceManager(
            ref=RepoRef(org="acme", repo="widgets"),
            repo_url="https://github.com/acme/widgets.git",
            mirror_root=tmp_path / "mirrors",
            worktree_root=tmp_path / "worktrees",
            token=SecretStr("secret-token"),
        )
        assert all("secret-token" not in argument for argument in manager._auth_arguments())

    def test_an_https_url_with_no_token_gets_no_helper(self, tmp_path: Path) -> None:
        """A public repository needs no credential, and a helper would ask for one."""
        manager = WorkspaceManager(
            ref=RepoRef(org="acme", repo="widgets"),
            repo_url="https://github.com/acme/widgets.git",
            mirror_root=tmp_path / "mirrors",
            worktree_root=tmp_path / "worktrees",
        )
        assert manager._auth_arguments() == []


class TestBuildingFromSettings:
    """The manager reads the [forge] table, and nothing else reads it."""

    def test_the_paths_come_from_the_table(self, no_config_file: Path) -> None:
        settings = load_settings(
            None,
            forge={"org": "acme", "repo": "widgets", "repo_url": "/tmp/scratch"},
        )
        manager = WorkspaceManager.from_settings(settings)
        assert manager.repo_url == "/tmp/scratch"
        assert manager.mirror_root == Path("var/mirrors")
        assert manager.worktree_root == Path("var/worktrees")

    def test_an_unset_org_gets_a_local_placeholder(self, no_config_file: Path) -> None:
        """A scratch repository has no org, and a mirror path still needs a directory."""
        settings = load_settings(None, forge={"repo_url": "/tmp/scratch"})
        manager = WorkspaceManager.from_settings(settings)
        assert manager.mirror_path.as_posix().endswith("github/local/repo.git")

    def test_a_github_project_reads_the_github_token(self, no_config_file: Path) -> None:
        settings = load_settings(
            None,
            forge={"kind": "github", "repo_url": "/tmp/scratch"},
            github_token="gh-token",
            bitbucket_token="bb-token",
        )
        manager = WorkspaceManager.from_settings(settings)
        assert manager.token is not None
        assert manager.token.get_secret_value() == "gh-token"

    def test_a_bitbucket_project_reads_the_bitbucket_token(self, no_config_file: Path) -> None:
        settings = load_settings(
            None,
            forge={"kind": "bitbucket", "repo_url": "/tmp/scratch"},
            github_token="gh-token",
            bitbucket_token="bb-token",
        )
        manager = WorkspaceManager.from_settings(settings)
        assert manager.token is not None
        assert manager.token.get_secret_value() == "bb-token"

    def test_an_explicit_token_wins(self, no_config_file: Path) -> None:
        settings = load_settings(None, forge={"repo_url": "/tmp/scratch"}, github_token="gh-token")
        manager = WorkspaceManager.from_settings(settings, token=SecretStr("passed-in"))
        assert manager.token is not None
        assert manager.token.get_secret_value() == "passed-in"


@requires_git
class TestTheRebase:
    """The platform rebases, the agent only edits, and the push carries a lease."""

    @staticmethod
    def diverge(manager: WorkspaceManager, upstream: Path) -> Any:
        """Put one commit on the work branch and move main past it, with no conflict.

        :param manager: The workspace manager.
        :param upstream: The stand-in forge.
        :returns: The workspace.
        """
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "feature.txt", "feature\n", "feat: add the feature")
        manager.push(workspace)
        commit_file(upstream, "README.md", "# upstream\n\nmore\n", "docs: more on main")
        manager.refresh()
        return workspace

    def test_commits_carry_their_author(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "a.txt", "a\n", "feat: a")
        assert manager.head(workspace).author == "sodbreak agent"
        assert manager.commits(workspace)[0].author == "sodbreak agent"

    def test_a_clean_rebase_moves_the_branch_onto_main(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        workspace = self.diverge(manager, upstream)
        assert manager.rebase_onto_base(workspace) == []
        assert not manager.rebase_in_progress(workspace)
        parent = git("rev-parse", "HEAD~1", cwd=workspace.path)
        assert parent == git("rev-parse", "refs/heads/main", cwd=upstream)
        assert (workspace.path / "feature.txt").read_text(encoding="utf-8") == "feature\n"

    def test_a_conflict_stops_with_the_files_named(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "README.md", "# branch\n", "feat: branch readme")
        commit_file(upstream, "README.md", "# main\n", "docs: main readme")
        manager.refresh()
        assert manager.rebase_onto_base(workspace) == ["README.md"]
        assert manager.rebase_in_progress(workspace)
        assert manager.conflicted_files(workspace) == ["README.md"]
        assert "<<<<<<<" in (workspace.path / "README.md").read_text(encoding="utf-8")

    def test_a_resolution_continues_and_finishes(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "README.md", "# branch\n", "feat: branch readme")
        commit_file(upstream, "README.md", "# main\n", "docs: main readme")
        manager.refresh()
        manager.rebase_onto_base(workspace)
        (workspace.path / "README.md").write_text("# resolved\n", encoding="utf-8")
        assert manager.rebase_continue(workspace) == []
        assert not manager.rebase_in_progress(workspace)
        assert manager.head(workspace).subject == "feat: branch readme"
        assert (workspace.path / "README.md").read_text(encoding="utf-8") == "# resolved\n"

    def test_a_marker_left_behind_refuses_the_continue(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        """Git add would take the marked file as resolved and commit the markers."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "README.md", "# branch\n", "feat: branch readme")
        commit_file(upstream, "README.md", "# main\n", "docs: main readme")
        manager.refresh()
        manager.rebase_onto_base(workspace)
        with pytest.raises(GitError, match=r"conflict markers remain in README\.md"):
            manager.rebase_continue(workspace)
        assert manager.rebase_in_progress(workspace)

    def test_an_abort_puts_the_branch_back(self, manager: WorkspaceManager, upstream: Path) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "README.md", "# branch\n", "feat: branch readme")
        before = git("rev-parse", "HEAD", cwd=workspace.path)
        commit_file(upstream, "README.md", "# main\n", "docs: main readme")
        manager.refresh()
        manager.rebase_onto_base(workspace)
        manager.rebase_abort(workspace)
        assert not manager.rebase_in_progress(workspace)
        assert git("rev-parse", "HEAD", cwd=workspace.path) == before
        assert (workspace.path / "README.md").read_text(encoding="utf-8") == "# branch\n"

    def test_foreign_commits_name_what_a_person_pushed(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "a.txt", "a\n", "feat: a")
        manager.push(workspace)
        assert manager.foreign_commits(workspace) == []
        push_to_origin(upstream, "sodbreak/sod-1", "fix.txt", "by hand\n", "fix: by hand")
        manager.refresh()
        found = manager.foreign_commits(workspace)
        assert [commit.subject for commit in found] == ["fix: by hand"]
        assert found[0].author == "sodbreak test"

    def test_no_origin_branch_means_no_foreign_commit(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        assert manager.foreign_commits(workspace) == []
        assert manager.fast_forward(workspace) is None

    def test_a_fast_forward_takes_the_pushed_commit(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "a.txt", "a\n", "feat: a")
        manager.push(workspace)
        sha = push_to_origin(upstream, "sodbreak/sod-1", "fix.txt", "by hand\n", "fix: by hand")
        manager.refresh()
        assert manager.fast_forward(workspace) == sha
        assert (workspace.path / "fix.txt").exists()

    def test_a_diverged_worktree_refuses_the_fast_forward(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        """A local commit origin lacks has no safe fate, so nothing moves."""
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "a.txt", "a\n", "feat: a")
        manager.push(workspace)
        commit_file_in(workspace.path, "b.txt", "b\n", "feat: b, unpushed")
        push_to_origin(upstream, "sodbreak/sod-1", "fix.txt", "by hand\n", "fix: by hand")
        manager.refresh()
        before = git("rev-parse", "HEAD", cwd=workspace.path)
        with pytest.raises(GitError, match=r"cannot fast forward"):
            manager.fast_forward(workspace)
        assert git("rev-parse", "HEAD", cwd=workspace.path) == before

    def test_the_rebased_branch_pushes_with_a_lease(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        workspace = self.diverge(manager, upstream)
        manager.rebase_onto_base(workspace)
        with pytest.raises(GitError):
            manager.push(workspace)
        assert manager.push(workspace, force=True) == "sodbreak/sod-1"
        parent = git("rev-parse", "refs/heads/sodbreak/sod-1~1", cwd=upstream)
        assert parent == git("rev-parse", "refs/heads/main", cwd=upstream)


@requires_git
class TestEveryBranchOfAnIssue:
    """The weekly summary reads every branch of an issue, whoever pushed it."""

    def test_branch_tips_lists_every_work_branch_on_origin(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        push_to_origin(upstream, "sodbreak/sod-1/default", "a.txt", "a\n", "feat: a")
        push_to_origin(upstream, "sodbreak/sod-1/jane", "b.txt", "b\n", "fix: b")
        commit_file(upstream, "main.txt", "m\n", "docs: on main")
        tips = manager.branch_tips()
        assert set(tips) == {"sodbreak/sod-1/default", "sodbreak/sod-1/jane"}
        assert all(len(sha) == 40 for sha in tips.values())

    def test_a_deleted_branch_leaves_the_tips(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        push_to_origin(upstream, "sodbreak/sod-1/jane", "b.txt", "b\n", "fix: b")
        assert "sodbreak/sod-1/jane" in manager.branch_tips()
        git("branch", "-D", "sodbreak/sod-1/jane", cwd=upstream)
        assert manager.branch_tips() == {}

    def test_branch_commits_read_beyond_main_with_the_email_and_the_time(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        push_to_origin(upstream, "sodbreak/sod-1/jane", "b.txt", "b\n", "fix: b")
        manager.ensure_mirror()
        found = manager.branch_commits("sodbreak/sod-1/jane")
        assert [commit.subject for commit in found] == ["fix: b"]
        assert found[0].email == "test@example.invalid"
        assert found[0].authored_at is not None
        assert found[0].authored_at.tzinfo is not None
        assert found[0].branch == "sodbreak/sod-1/jane"

    def test_an_unknown_branch_has_no_commits(self, manager: WorkspaceManager) -> None:
        manager.ensure_mirror()
        assert manager.branch_commits("sodbreak/sod-1/nope") == []

    def test_issue_commits_take_every_shape_once_and_leave_other_issues_alone(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        """A commit shared by two branches counts on ``/default``, the first in rank."""
        push_to_origin(upstream, "sodbreak/sod-1/default", "a.txt", "a\n", "feat: a")
        git(
            "switch", "--quiet", "-c", "sodbreak/sod-1/jane", "sodbreak/sod-1/default", cwd=upstream
        )
        commit_file(upstream, "b.txt", "b\n", "fix: b")
        git("switch", "--quiet", "main", cwd=upstream)
        push_to_origin(upstream, "sodbreak/sod-1-note", "c.txt", "c\n", "docs: c")
        push_to_origin(upstream, "sodbreak/sod-2/default", "d.txt", "d\n", "feat: d")
        found = manager.issue_commits("SOD-1")
        assert {(commit.subject, commit.branch) for commit in found} == {
            ("feat: a", "sodbreak/sod-1/default"),
            ("fix: b", "sodbreak/sod-1/jane"),
            ("docs: c", "sodbreak/sod-1-note"),
        }
        assert len({commit.sha for commit in found}) == 3
        stamps = [commit.authored_at for commit in found]
        assert stamps == sorted(stamps)  # type: ignore[type-var]

    def test_issue_commits_are_empty_for_an_issue_with_no_branch(
        self, manager: WorkspaceManager
    ) -> None:
        assert manager.issue_commits("SOD-9") == []

    def test_a_merged_branch_still_yields_the_commits_it_added(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        """A merged pull request must not make the week forget the work."""
        push_to_origin(upstream, "sodbreak/sod-1/default", "a.txt", "a\n", "feat: a")
        push_to_origin(upstream, "sodbreak/sod-1/default", "b.txt", "b\n", "feat: b")
        commit_file(upstream, "main.txt", "m\n", "docs: on main meanwhile")
        git("merge", "--no-ff", "--no-edit", "sodbreak/sod-1/default", cwd=upstream)
        manager.ensure_mirror()
        found = manager.branch_commits("sodbreak/sod-1/default")
        assert [commit.subject for commit in found] == ["feat: a", "feat: b"]
        assert [commit.subject for commit in manager.issue_commits("SOD-1")] == [
            "feat: a",
            "feat: b",
        ]

    def test_a_branch_deleted_after_its_merge_is_read_through_the_merge_subject(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        """Bitbucket and GitHub delete a merged branch, and the merge commit still names it."""
        push_to_origin(upstream, "sodbreak/sod-1/jane", "a.txt", "a\n", "fix: a")
        push_to_origin(upstream, "sodbreak/sod-1/jane", "b.txt", "b\n", "fix: b")
        push_to_origin(upstream, "sodbreak/sod-2/x", "c.txt", "c\n", "feat: other issue")
        git("merge", "--no-ff", "--no-edit", "sodbreak/sod-1/jane", cwd=upstream)
        git("merge", "--no-ff", "--no-edit", "sodbreak/sod-2/x", cwd=upstream)
        git("branch", "-D", "sodbreak/sod-1/jane", cwd=upstream)
        git("branch", "-D", "sodbreak/sod-2/x", cwd=upstream)
        found = manager.issue_commits("SOD-1")
        assert [(c.subject, c.branch, c.branch_deleted) for c in found] == [
            ("fix: a", "sodbreak/sod-1/jane", True),
            ("fix: b", "sodbreak/sod-1/jane", True),
        ]

    def test_the_merge_subjects_of_both_forges_are_read(self, manager: WorkspaceManager) -> None:
        from sodbreak.forges.workspace import _MERGE_SUBJECTS

        subjects = {
            "Merged in sodbreak/is-5317-fix (pull request #26)": "sodbreak/is-5317-fix",
            "Merge pull request #7 from acme/sodbreak/sod-1/jane": "sodbreak/sod-1/jane",
            "Merge branch 'sodbreak/sod-1/jane'": "sodbreak/sod-1/jane",
            "Merge branch 'sodbreak/sod-1/jane' into main": "sodbreak/sod-1/jane",
        }
        for subject, branch in subjects.items():
            found = next(
                (p.match(subject).group(1) for p in _MERGE_SUBJECTS if p.match(subject)), None
            )
            assert found == branch, subject
        assert not any(p.match("feat: an ordinary commit") for p in _MERGE_SUBJECTS)

    def test_a_fast_forwarded_branch_reads_as_empty(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        """No merge commit means no way to tell the branch's commits from main's own."""
        push_to_origin(upstream, "sodbreak/sod-1/default", "a.txt", "a\n", "feat: a")
        git("merge", "--ff-only", "sodbreak/sod-1/default", cwd=upstream)
        manager.ensure_mirror()
        assert manager.branch_commits("sodbreak/sod-1/default") == []

    def test_add_takes_the_bare_legacy_branch_when_origin_holds_it(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        """Git cannot hold ``x`` and ``x/default`` together, so the one that exists wins."""
        push_to_origin(upstream, "sodbreak/sod-1", "a.txt", "a\n", "feat: a")
        workspace = manager.add("SOD-1", "sodbreak/sod-1/default")
        assert workspace.branch == "sodbreak/sod-1"
        assert (workspace.path / "a.txt").exists()

    def test_add_starts_the_new_shape_from_origin_when_origin_holds_it(
        self, manager: WorkspaceManager, upstream: Path
    ) -> None:
        """A fresh mirror, as an ephemeral worker has, must not start from main again."""
        push_to_origin(upstream, "sodbreak/sod-1/default", "a.txt", "a\n", "feat: a")
        workspace = manager.add("SOD-1", "sodbreak/sod-1/default")
        assert workspace.branch == "sodbreak/sod-1/default"
        assert (workspace.path / "a.txt").exists()

    def test_add_makes_the_new_shape_for_a_fresh_issue(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1/default")
        assert workspace.branch == "sodbreak/sod-1/default"
        assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=workspace.path) == workspace.branch

    def test_commits_carry_the_author_email_and_the_time(self, manager: WorkspaceManager) -> None:
        workspace = manager.add("SOD-1", "sodbreak/sod-1")
        commit_file_in(workspace.path, "a.txt", "a\n", "feat: a")
        found = manager.commits(workspace)
        assert found[0].email == "agent@example.invalid"
        assert found[0].authored_at is not None
        assert manager.head(workspace).email == "agent@example.invalid"
