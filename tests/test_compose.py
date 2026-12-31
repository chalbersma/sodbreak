"""Cover the local stack definition.

`compose.yaml` holds no Python, so nothing imports it and no other test reads it. These tests
read it as data instead. Each one guards a rule that a person can undo with a one line edit
and no visible failure.

Four of the rules are the interesting ones. DynamoDB Local empties itself without `-sharedDb`.
The Act sandbox mounts nothing useful unless the worker path matches the host path. A
published port that drops its `127.0.0.1` prefix reaches the whole network. And a credential
written as a literal would reach git, which is the one failure the project refuses outright.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from sodbreak.config import Settings, single_underscore_aliases
from sodbreak.llm.providers import PROVIDERS

if TYPE_CHECKING:
    from collections.abc import Iterator

#: The repository root. The compose file and the Dockerfile both sit against it.
ROOT = Path(__file__).resolve().parent.parent

#: Every service the stack runs. ``sandbox`` is the odd one: it builds an image and runs
#: nothing, because the worker starts a container from that image per Act run.
SERVICES = ("dynamodb", "seaweedfs", "storage-init", "web", "worker", "sandbox")

#: The two commands the Act allowlist names that no image installs. The target repository
#: supplies both through ``uv run``, which is what a developer on a uv project does. A pinned
#: copy in the sandbox image would shadow the version the target repository locked.
FROM_TARGET_REPO = frozenset({"pytest", "ruff"})

#: The read only commands the Debian base already carries. coreutils supplies the first five,
#: debianutils supplies ``which``, and ``grep`` is its own package. Every Debian image holds
#: all three, because each one is Required priority. So the Dockerfile installs none of them,
#: and `make sandbox-shell` confirmed each one resolves under ``/usr/bin``.
#:
#: This list only ever reads. ``find``, ``xargs``, ``sed``, and ``awk`` sit in the same
#: packages and stay off the allowlist, because each one runs another program and the harness
#: gate reads the first token alone.
FROM_BASE_IMAGE = frozenset({"ls", "cat", "head", "tail", "wc", "which", "grep"})

#: Every mise tool whose key is not the name of the binary it installs. A key carries a package
#: name, and a package may install a command under another name. The sandbox image symlinks
#: whatever ``mise bin-paths`` holds, so the binary name is what `allowed_commands` must match.
#:
#: Each entry was read off a real install rather than guessed. ``pymarkdownlnt`` is the one that
#: surprises, because the package installs ``pymarkdown`` and ``pymarkdownlnt`` both.
TOOL_BINARIES = {
    "ripgrep": "rg",
    "pymarkdownlnt": "pymarkdown",
}

#: The services that reach the stores through boto3.
CLIENTS = ("storage-init", "web", "worker")

#: Every environment name that may hold a credential. Each one has to read the shell rather
#: than carry a value. The two store credentials stay out of this tuple on purpose, because
#: DynamoDB Local and SeaweedFS accept any key and boto3 refuses to sign with none.
CREDENTIALS = (
    "ANTHROPIC_API_KEY",
    "FIREWORKS_API_KEY",
    "OLLAMA_API_KEY",
    "LITELLM_API_KEY",
    "AWS_BEARER_TOKEN_BEDROCK",
    "SODBREAK_JIRA_TOKEN",
    "SODBREAK_GITHUB_TOKEN",
    "SODBREAK_BITBUCKET_TOKEN",
    "SODBREAK_WEB_SECRET_KEY",
    "SODBREAK_API_TOKEN_KEY",
    "SODBREAK_SECRETS_KEY",
    "SODBREAK_OIDC_CLIENT_SECRET",
)

#: Every value the stack forwards from the shell that is not a credential and not a model
#: setting. Each one is an ordinary string that the application prints, so no secret field
#: covers it. Both the web process and the worker read every name, because the Settings page
#: reports what the stack resolved.
#:
#: The three groom names carry the one defect this list exists to catch. The worker needs
#: them to file an issue at all, and `SODBREAK_JIRA_AUTO_FILE_FRAMEWORK=true` in a shell did
#: nothing for hours, because no service named it here.
PRIVATE_NAMES = (
    "SODBREAK_JIRA_URL",
    "SODBREAK_JIRA_PROJECT_KEY",
    "SODBREAK_JIRA_EPIC",
    "SODBREAK_JIRA_FRAMEWORK_TYPE",
    "SODBREAK_JIRA_AUTO_FILE_FRAMEWORK",
    "SODBREAK_JIRA_MAX_FRAMEWORK_ISSUES",
    "SODBREAK_JIRA_REFILE_AFTER_DAYS",
    "SODBREAK_FORGE_KIND",
    "SODBREAK_FORGE_ORG",
    "SODBREAK_FORGE_REPO",
    "SODBREAK_FORGE_BASE_URL",
    "SODBREAK_FORGE_REPO_URL",
)

#: Every environment name a model provider reads. ``llm/providers.py`` is the source, so a
#: new provider arrives here with no edit to this file. The worker has to name every one of
#: them, because the worker is the process that calls a model.
MODEL_NAMES = tuple(sorted({arg.env_var for spec in PROVIDERS.values() for arg in spec.args}))


@pytest.fixture(scope="module")
def compose() -> dict[str, Any]:
    """Parse the compose file.

    :returns: The whole document.
    """
    return yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def dockerfile() -> str:
    """Read the Dockerfile.

    :returns: The whole text.
    """
    return (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def makefile() -> str:
    """Read the Makefile.

    `compose.yaml` reads several values from the environment, and make is what fills them.
    So a rule about one of those values belongs to both files.

    :returns: The whole text.
    """
    return (ROOT / "Makefile").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def mise_tools() -> set[str]:
    """Read every tool name mise installs into the sandbox image.

    The sandbox stage loads `mise.toml` and `mise.sandbox.toml` together, so this reads both.

    A key is a package name, and two things can make it differ from the binary name. A key may
    carry a ``backend:`` prefix when the tool has no plain registry entry, as ``pypi:cfn-lint``
    does. And a package may install a command under another name, as ``pymarkdownlnt`` does.
    So this strips the prefix and then reads TOOL_BINARIES.

    :returns: The tool names, as binaries.
    """
    names: set[str] = set()
    for name in ("mise.toml", "mise.sandbox.toml"):
        parsed = tomllib.loads((ROOT / name).read_text(encoding="utf-8"))
        for key in parsed.get("tools", {}):
            package = key.rpartition(":")[2]
            names.add(TOOL_BINARIES.get(package, package))
    return names


def stage(dockerfile: str, name: str) -> str:
    """Cut one build stage out of the Dockerfile.

    :param dockerfile: The whole text.
    :param name: The stage name, as written after ``AS``.
    :returns: The text from that stage to the next one, or to the end.
    """
    after = dockerfile.split(f"AS {name}\n")[-1]
    head, _, _ = after.partition("\nFROM ")
    return head


def ports(service: dict[str, Any]) -> Iterator[str]:
    """Yield every published port of one service.

    :param service: One service block.
    :yields: The port mapping, as written.
    """
    yield from service.get("ports", [])


class TestTheServices:
    """Hold the service list steady."""

    @pytest.mark.parametrize("name", SERVICES)
    def test_the_stack_defines_it(self, compose: dict[str, Any], name: str) -> None:
        """A renamed service breaks a documented command, such as `stack-logs web`.

        :param compose: The parsed compose file.
        :param name: The service name.
        """
        assert name in compose["services"]

    def test_the_stack_defines_nothing_else(self, compose: dict[str, Any]) -> None:
        """A service added without a doc entry fails here, so the page stays true."""
        assert set(compose["services"]) == set(SERVICES)

    def test_both_data_volumes_exist(self, compose: dict[str, Any]) -> None:
        """Without a named volume, `stack-down` would discard every record."""
        assert set(compose["volumes"]) == {"dynamodb-data", "seaweedfs-data"}


class TestTheRecordStore:
    """Cover the three DynamoDB Local arguments that are not optional."""

    def test_it_runs_with_shared_db(self, compose: dict[str, Any]) -> None:
        """Without the flag, the file name holds the access key and the region.

        A changed key then opens an empty database, and every record appears to vanish. That
        reads as data loss rather than as a configuration mistake.
        """
        assert "-sharedDb" in compose["services"]["dynamodb"]["command"]

    def test_the_volume_matches_the_db_path(self, compose: dict[str, Any]) -> None:
        """`-dbPath ./data` resolves against the working directory, not against the root."""
        service = compose["services"]["dynamodb"]
        assert service["working_dir"] == "/home/dynamodblocal"
        assert "dynamodb-data:/home/dynamodblocal/data" in service["volumes"]

    def test_telemetry_stays_off(self, compose: dict[str, Any]) -> None:
        """A local run must not report to AWS."""
        assert "-disableTelemetry" in compose["services"]["dynamodb"]["command"]


class TestTheBlobStore:
    """Keep the object store pullable from a clean clone."""

    def test_it_runs_no_gated_image(self, compose: dict[str, Any]) -> None:
        """MinIO gates its image behind a registry login, on Docker Hub and on quay.io.

        A stack that needs a login is not a stack a person starts from a clean clone. This
        test fails a well meaning revert to the MinIO image. The file still names MinIO in a
        comment, which records the reason, so this reads the images rather than the text.

        :param compose: The parsed compose file.
        """
        images = [s.get("image", "") for s in compose["services"].values()]
        assert not [image for image in images if "minio" in image.lower()]

    def test_the_s3_gateway_port_matches_the_endpoint(self, compose: dict[str, Any]) -> None:
        """SeaweedFS answers S3 on 8333, and it serves three other ports that are not S3.

        A wrong port here reaches a live service that speaks a different protocol, so the
        error reads as a confusing parse failure rather than as a refused connection.
        """
        env = compose["services"]["web"]["environment"]
        assert env["AWS_ENDPOINT_URL_S3"].endswith(":8333")
        assert "127.0.0.1:8333:8333" in compose["services"]["seaweedfs"]["ports"]


class TestTheEndpointSwitch:
    """Point boto3 at the local services through the environment alone."""

    @pytest.mark.parametrize("name", CLIENTS)
    def test_the_service_reaches_both_stores(self, compose: dict[str, Any], name: str) -> None:
        """The application never passes endpoint_url, so these two variables are the switch.

        :param compose: The parsed compose file.
        :param name: The service name.
        """
        env = compose["services"][name]["environment"]
        assert env["AWS_ENDPOINT_URL_DYNAMODB"] == "http://dynamodb:8000"
        assert env["AWS_ENDPOINT_URL_S3"] == "http://seaweedfs:8333"

    @pytest.mark.parametrize("name", CLIENTS)
    def test_the_service_names_the_dynamo_backend(self, compose: dict[str, Any], name: str) -> None:
        """The memory backend would start cleanly and hold nothing, which hides the problem.

        :param compose: The parsed compose file.
        :param name: The service name.
        """
        assert compose["services"][name]["environment"]["SODBREAK_STORAGE_BACKEND"] == "dynamo"

    def test_no_service_hardcodes_a_real_aws_endpoint(self, compose: dict[str, Any]) -> None:
        """An amazonaws.com endpoint here would send local evidence to a real account."""
        assert "amazonaws.com" not in (ROOT / "compose.yaml").read_text(encoding="utf-8")


class TestTheWebService:
    """Serve the dashboard where a browser can reach it."""

    def test_it_binds_every_interface(self, compose: dict[str, Any]) -> None:
        """`sodbreak serve` defaults to 127.0.0.1, which a container refuses from outside."""
        assert compose["services"]["web"]["environment"]["SODBREAK_WEB_HOST"] == "0.0.0.0"

    def test_it_waits_for_the_stores(self, compose: dict[str, Any]) -> None:
        """A web process that starts first reports every page as a server error."""
        depends = compose["services"]["web"]["depends_on"]
        assert depends["storage-init"]["condition"] == "service_completed_successfully"


class TestTheWorkerService:
    """Cover the two rules the Act sandbox imposes."""

    def test_the_worker_path_matches_the_host_path(self, compose: dict[str, Any]) -> None:
        """The host daemon resolves the sandbox mount, not the worker container.

        `DockerContainer` receives ``--volume <root>:/work``, and ``root`` is a path the
        worker computed. A path such as /app/var means nothing to the host daemon, so it
        mounts an empty directory and the agent reads no code at all.
        """
        worker = compose["services"]["worker"]
        assert worker["working_dir"] == "${PWD}"
        assert "${PWD}/var:${PWD}/var" in worker["volumes"]

    def test_the_roots_are_absolute(self, compose: dict[str, Any]) -> None:
        """A relative root would resolve inside the container and break the same mount."""
        env = compose["services"]["worker"]["environment"]
        assert env["SODBREAK_FORGE_MIRROR_ROOT"] == "${PWD}/var/mirrors"
        assert env["SODBREAK_FORGE_WORKTREE_ROOT"] == "${PWD}/var/worktrees"

    def test_make_resolves_every_symlink_out_of_the_path(self, makefile: str) -> None:
        """`${PWD}` above has to name one path, and bash does not guarantee that.

        bash sets ``PWD`` to the path a person typed, so a ``cd`` through a symlink leaves a
        logical path in it. Both paths name one directory on the host, and the container sees
        only the physical one, because the symlink does not exist inside it.

        git turns that difference into a stuck cycle. A worktree records an absolute path in
        two files, so one created under a logical path writes a ``gitdir:`` the container
        cannot resolve. The next cycle reports ``not a git repository`` and refuses the
        worktree it wrote itself. A person then has to run ``git worktree repair`` by hand.
        """
        assert "export PWD := $(shell pwd -P)" in makefile

    def test_it_mounts_the_docker_socket(self, compose: dict[str, Any]) -> None:
        """`DockerContainer` runs the docker executable, so the socket is required.

        This test records a deliberate choice rather than a safe default. The socket grants
        control of the host daemon. `docs/running-locally.md` carries the warning, and the
        alternative is to run the worker on the host.
        """
        assert (
            "/var/run/docker.sock:/var/run/docker.sock"
            in (compose["services"]["worker"]["volumes"])
        )

    def test_it_asks_for_the_docker_sandbox(self, compose: dict[str, Any]) -> None:
        """Keep the agent inside a container.

        The local sandbox runs the agent with no isolation at all, and an unattended run
        must not do that.
        """
        assert compose["services"]["worker"]["environment"]["SODBREAK_ACT_SANDBOX"] == "docker"


class TestTheSecrets:
    """Keep every credential out of the tracked file."""

    @pytest.mark.parametrize("name", CREDENTIALS)
    def test_the_value_reads_the_shell(self, compose: dict[str, Any], name: str) -> None:
        """Read every credential from the shell, which direnv fills from .envrc.

        git ignores that file. A literal here would reach git, and the gitleaks hook would be
        the last line of defense rather than the second one.

        Two forms pass. ``${NAME:-}`` reads the shell and sends an empty string when the
        shell holds nothing. A bare ``NAME:`` reads the shell and sends nothing at all. The
        worker uses the second form, because an empty string beats the mounted configuration
        file and an unset variable does not.

        :param compose: The parsed compose file.
        :param name: The environment name.
        """
        found = [
            (service_name, value)
            for service_name, service in compose["services"].items()
            for key, value in (service.get("environment") or {}).items()
            if key == name
        ]
        assert found, f"{name} reaches no service"
        for service_name, value in found:
            assert value is None or value.startswith("${"), (
                f"{name} carries a literal value in {service_name}"
            )

    def test_every_published_port_binds_to_loopback(self, compose: dict[str, Any]) -> None:
        """A bare "8000:8000" answers every host on your network.

        The stack signs every request in as the dev user, so the prefix is what keeps it
        private.
        """
        for name, service in compose["services"].items():
            for mapping in ports(service):
                assert mapping.startswith("127.0.0.1:"), f"{name} publishes {mapping} widely"

    def test_the_build_context_drops_the_env_file(self) -> None:
        """A file in the build context reaches the image even when no COPY names it."""
        ignored = (ROOT / ".dockerignore").read_text(encoding="utf-8").split()
        assert ".envrc" in ignored
        assert "var/" in ignored


class TestTheImageTargets:
    """Hold the compose file and the Dockerfile together."""

    @pytest.mark.parametrize(
        ("service", "target"),
        [("web", "web"), ("worker", "worker"), ("sandbox", "sandbox")],
    )
    def test_the_target_exists(
        self, compose: dict[str, Any], dockerfile: str, service: str, target: str
    ) -> None:
        """A compose file naming an absent target fails at build time, not at review time.

        :param compose: The parsed compose file.
        :param dockerfile: The Dockerfile text.
        :param service: The service name.
        :param target: The build target it asks for.
        """
        assert compose["services"][service]["build"]["target"] == target
        assert f"AS {target}\n" in dockerfile

    def test_only_the_worker_carries_the_docker_client(self, dockerfile: str) -> None:
        """The web image has no reason to hold it, and a smaller surface is the point.

        The sandbox image must not hold it either. A client inside the sandbox would reach
        the socket the worker mounts, and the agent would then start a container of its own.
        """
        assert "dockercli" in stage(dockerfile, "worker")
        for name in ("web", "sandbox", "tools"):
            assert "dockercli" not in stage(dockerfile, name), f"{name} carries a docker client"

    def test_the_project_installs_as_a_wheel(self, dockerfile: str) -> None:
        """An editable install points at /app/src, which the runtime stage never copies.

        The venv then holds the console script and no package, so the build reports success
        and every container exits with `ModuleNotFoundError: No module named 'sodbreak'`.
        """
        assert "--no-editable" in dockerfile

    def test_the_builder_copies_every_metadata_file(self, dockerfile: str) -> None:
        """`pyproject.toml` names files that hatchling reads, and a missing one fails late.

        The build error is `OSError: License file does not exist`, raised from inside
        hatchling during `uv sync`. It names no Dockerfile line, so it reads as a packaging
        problem rather than as a missing COPY.
        """
        builder = dockerfile.split("AS builder\n")[-1].split("AS runtime\n")[0]
        for name in ("pyproject.toml", "uv.lock", "README.md", "LICENSE"):
            assert name in builder, f"the builder never copies {name}"

    def test_the_builder_installs_the_cluster_extra(self, dockerfile: str) -> None:
        """The dispatcher creates Jobs with the Kubernetes client, which is an extra.

        A worker image without it fails the first `sodbreak dispatch` with a message naming an
        install step nobody can run inside a pod, so the builder has to carry it.
        """
        builder = stage(dockerfile, "builder")
        installs = [line for line in builder.splitlines() if "uv sync" in line]
        assert len(installs) == 2
        assert all("--extra cluster" in line for line in installs)

    def test_the_tool_base_carries_ssh(self, dockerfile: str) -> None:
        """A deploy key runs ssh from the worker pod, so the client has to be in the image."""
        assert "openssh-client" in stage(dockerfile, "tools")

    def test_the_tool_base_carries_git(self, dockerfile: str) -> None:
        """Install git in the image, because it is a runtime dependency.

        `forges.workspace` runs git from platform code. The plan keeps the push out of the
        agent's shell, so the platform process needs the binary itself.
        """
        assert "git" in stage(dockerfile, "tools")

    def test_more_than_one_gunicorn_worker_needs_preload(self, dockerfile: str) -> None:
        """Two workers with no `--preload` break every form, and the failure looks random.

        Each worker imports `sodbreak.web.wsgi` itself without it, so each one generates its
        own Flask secret key when SODBREAK_WEB_SECRET_KEY is unset. Worker A signs the
        session cookie and worker B cannot read it, so flask-wtf reports `The CSRF session
        token is missing` and the button answers 400. The stack found this. Dropping the flag
        or raising the worker count alone brings it straight back.
        """
        web_stage = dockerfile.split("AS web\n")[-1].split("AS worker\n")[0]
        assert '"--workers", "2"' in web_stage, "the worker count moved, so recheck this rule"
        assert '"--preload"' in web_stage


class TestMiseOwnsEveryToolVersion:
    """Keep one tool list behind a laptop and every image.

    `mise.toml` pins python, uv, and gitleaks. The Dockerfile's `tools` stage installs from it,
    and every other stage builds on that one. So a version bump is one edit in one file, and a
    developer cannot run a different python from the one a container runs.
    """

    def test_every_run_target_builds_on_the_tool_base(self, dockerfile: str) -> None:
        """A run target that starts from its own base image holds its own tool versions.

        That is the drift this whole arrangement exists to stop. A stage may sit several
        levels above `tools`, so this follows each FROM line to the bottom. `mise` and
        `dockercli` are excluded, because nothing runs them. They exist to be copied out of.
        """
        parents = {name: source for source, name in re.findall(r"FROM (\S+) AS (\S+)", dockerfile)}
        for target in ("web", "worker", "sandbox"):
            name = target
            while name in parents and name != "tools":
                name = parents[name]
            assert name == "tools", f"{target} builds on {name} rather than on the tool base"

    def test_the_mise_version_matches_the_config(self, dockerfile: str) -> None:
        """Pin mise in two places, because mise installs tools and is not one itself.

        The Dockerfile names an image tag. `mise.toml` names a `min_version`, which makes an
        older local mise refuse the file rather than resolve a different version of something.
        Nothing holds the two together except this test.
        """
        found = re.search(r"^FROM ghcr\.io/jdx/mise:(\S+) AS mise$", dockerfile, re.MULTILINE)
        assert found, "the Dockerfile names no pinned mise image"
        parsed = tomllib.loads((ROOT / "mise.toml").read_text(encoding="utf-8"))
        assert parsed["min_version"] == found.group(1)

    @pytest.mark.parametrize("name", ["mise.lock", "mise.sandbox.lock"])
    def test_the_lock_file_is_committed(self, name: str) -> None:
        """A loose pin plus no lock file means the image and the laptop drift by a patch.

        `python = "3.14"` is a floor. `mise install` resolves it to whatever patch is newest on
        the day it runs, so a container built today differs from a laptop set up last month.
        This already happened once: the first build of the `tools` stage installed 3.14.11
        against a host holding 3.14.10.

        :param name: The lock file name.
        """
        assert (ROOT / name).is_file(), f"{name} is missing, so run `make tools-lock`"

    def test_the_lock_file_is_recorded(self) -> None:
        """Ask for the lock file, because mise writes none without the setting."""
        parsed = tomllib.loads((ROOT / "mise.toml").read_text(encoding="utf-8"))
        assert parsed["settings"]["lockfile"] is True

    @pytest.mark.parametrize("name", ["mise.toml", "mise.lock"])
    def test_the_build_copies_it(self, dockerfile: str, name: str) -> None:
        """A build that copies the config and not the lock file resolves versions afresh.

        :param dockerfile: The Dockerfile text.
        :param name: The file name.
        """
        assert name in stage(dockerfile, "tools")

    def test_the_mise_binary_leaves_no_layer(self, dockerfile: str) -> None:
        """The binary weighs 174 MB and it is needed while one command runs.

        A `COPY --from=mise` would add that weight to every image below, because a layer is
        additive and a later delete does not shrink it. A bind mount leaves nothing behind.
        """
        assert "COPY --from=mise" not in dockerfile
        assert "--mount=type=bind,from=mise" in dockerfile

    def test_the_images_use_no_shim(self, dockerfile: str) -> None:
        """A shim resolves its version by walking up from the current directory.

        Two images run somewhere else. `compose.yaml` gives the worker `working_dir: ${PWD}`,
        and the sandbox runs in /work, which holds somebody else's repository. The shim then
        reports `no version is set for shim: python` and exits 1, from an image whose
        `mise install` succeeded. A symlink to the real binary carries no lookup.
        """
        assert "/mise/shims" not in stage(dockerfile, "tools")
        assert 'PATH="/opt/bin:$PATH"' in stage(dockerfile, "tools")


class TestTheActSandbox:
    """Hold the command allowlist and the sandbox image together.

    This is the defect the class exists for, and it already cost a cycle. `allowed_commands`
    named six commands and `container_image` was `python:3.14-slim-trixie`, which provided one.
    The agent wrote a correct change, could not run `pytest`, `ruff`, or `git diff --check`,
    and reported two of three plan steps as failed. The pull request was real and the Act stage
    said FAILED.
    """

    @pytest.fixture
    def allowed(self) -> list[str]:
        """Read the command allowlist from the shipped configuration.

        :returns: Every allowed command.
        """
        return list(Settings().act.allowed_commands)

    def test_the_default_image_is_the_built_one(self) -> None:
        """A stock image cannot satisfy the allowlist, so the default must not name one."""
        assert Settings().act.container_image == "sodbreak-sandbox:local"

    def test_the_compose_file_builds_that_image(self, compose: dict[str, Any]) -> None:
        """A default naming an image nothing builds fails at the first Act run."""
        assert compose["services"]["sandbox"]["image"] == Settings().act.container_image

    def test_the_sandbox_builds_but_never_runs(self, compose: dict[str, Any]) -> None:
        """The worker starts a container per Act run, so a service would hold an idle one.

        A profile keeps it out of `docker compose up` and still lets `make sandbox-build`
        name it. The entry stays in this file so one build definition serves every image.
        """
        sandbox = compose["services"]["sandbox"]
        assert sandbox["profiles"] == ["sandbox"]
        assert "command" not in sandbox
        assert "depends_on" not in sandbox

    def test_the_sandbox_image_exists_before_the_stack_starts(self) -> None:
        """The worker runs `docker run` against the host daemon, so the host needs the image.

        An image built only inside the worker would not be there. `legacy-stack-up` therefore
        depends on `sandbox-build`, and dropping that makes the first Act run fail on a missing
        image.
        """
        makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
        assert "legacy-stack-up: sandbox-build" in makefile

    def test_every_allowed_command_has_a_source(
        self, dockerfile: str, mise_tools: set[str], allowed: list[str]
    ) -> None:
        """A command with no source in the image costs a plan step, silently.

        The agent still writes the change. It then fails the acceptance criteria that ask it
        to run the tests, and the stage reports FAILED next to a real pull request. Nothing in
        a log names the missing binary, because the agent reports it in prose.

        Four sources are legitimate. mise installs some, apt installs what mise does not
        package, the Debian base already carries the read only commands, and the target
        repository supplies the rest through `uv run`.
        """
        sandbox = stage(dockerfile, "sandbox") + stage(dockerfile, "tools")
        apt = re.search(r"apt-get install[^&]*", sandbox)
        assert apt, "the tool base installs nothing through apt"
        for command in allowed:
            sources = {
                "mise": command in mise_tools,
                "apt": command in apt.group(0).split(),
                "target repo": command in FROM_TARGET_REPO,
                "base image": command in FROM_BASE_IMAGE,
            }
            assert any(sources.values()), (
                f"the allowlist names {command!r} and no image installs it. Add it to "
                f"mise.sandbox.toml, or to the apt line, or to FROM_TARGET_REPO, or to "
                f"FROM_BASE_IMAGE"
            )

    def test_every_alias_names_a_real_tool(self) -> None:
        """A stale alias hides a missing binary rather than reporting one.

        TOOL_BINARIES rewrites a package name into a command name. An entry for a tool no mise
        file installs would add that command to the source set for free, so the allowlist check
        above would pass against an image that carries nothing.
        """
        keys: set[str] = set()
        for name in ("mise.toml", "mise.sandbox.toml"):
            parsed = tomllib.loads((ROOT / name).read_text(encoding="utf-8"))
            keys.update(key.rpartition(":")[2] for key in parsed.get("tools", {}))
        for package in TOOL_BINARIES:
            assert package in keys, f"TOOL_BINARIES names {package!r} and no mise file pins it"

    def test_the_linters_run_under_make(self, mise_tools: set[str]) -> None:
        """The Act stage checks its own work with a `make` target, and make needs the binary.

        A program make starts is a child process rather than a tool call, so the harness gate
        never reads its name. The allowlist therefore cannot supply one of these. Only the
        image can. See src/sodbreak/act/checks.py.
        """
        for command in ("shellcheck", "hadolint", "tflint", "helm", "cfn-lint", "pymarkdown"):
            assert command in mise_tools, (
                f"a make target runs {command!r} and mise.sandbox.toml does not install it"
            )

    def test_the_sandbox_loads_the_overlay(self, dockerfile: str) -> None:
        """Without MISE_ENV the sandbox installs mise.toml alone, so ripgrep never arrives."""
        assert "MISE_ENV=sandbox mise install" in stage(dockerfile, "sandbox")

    def test_the_sandbox_clears_the_pinned_interpreter(self, dockerfile: str) -> None:
        """The target repository picks its own python, and it is not this project.

        `tools` sets UV_PYTHON to the interpreter mise.toml pins. uv reads that as an override
        that beats the target repository's own `.python-version`, so a repository pinned to
        3.12 would run its tests on 3.14 and report a failure that is not its own.
        """
        sandbox = stage(dockerfile, "sandbox")
        assert "UV_PYTHON=" in sandbox
        assert "UV_PYTHON_DOWNLOADS=automatic" in sandbox

    def test_the_sandbox_accepts_a_foreign_owner(self, dockerfile: str) -> None:
        """Trust the mounted tree, because git refuses a repository owned by another uid.

        The mounted worktree belongs to the host user whenever the worker runs on the host
        rather than in a container. git then reports `detected dubious ownership` and the
        agent loses `git status` and `git diff --check`.
        """
        assert "safe.directory" in stage(dockerfile, "sandbox")

    def test_the_sandbox_carries_no_application_code(self, dockerfile: str) -> None:
        """Two reasons, and the second is the one that matters.

        The worker image puts `/app/.venv/bin` first on PATH, so `uv run pytest` inside another
        repository could resolve this project's own pytest against that repository's code. And
        the container is the boundary the harness documentation asks for, so an image holding
        the platform's code is the wrong thing to hand an agent that reads Jira text.
        """
        sandbox = stage(dockerfile, "sandbox")
        assert ".venv" not in sandbox
        assert "COPY src/" not in sandbox


class TestThePrivateValues:
    """Carry the Jira site and the forge coordinates without baking them into an image.

    These values are private rather than secret. The tracked configuration file leaves each
    one blank, because this repository is public. `config/sodbreak.local.toml` holds them,
    git ignores that file, and `.dockerignore` keeps it out of every image. So the stack
    reaches it through a read only mount at run time.
    """

    @pytest.mark.parametrize("service", ("web", "worker"))
    def test_the_service_mounts_the_configuration_directory(
        self, compose: dict[str, Any], service: str
    ) -> None:
        """A container with no mount reads no file and runs on the model defaults alone.

        The worker is the one that bit. It runs with ``working_dir: ${PWD}``, so a relative
        path such as ``config/sodbreak.toml`` resolved against a directory holding nothing.

        :param compose: The parsed compose file.
        :param service: The service name.
        """
        mounts = compose["services"][service].get("volumes") or []
        found = [mount for mount in mounts if mount.endswith("/config:ro")]
        assert found, f"{service} mounts no config directory"

    def test_the_worker_mount_matches_its_working_directory(self, compose: dict[str, Any]) -> None:
        """A relative path resolves against the working directory, so the two must agree."""
        worker = compose["services"]["worker"]
        root = worker["working_dir"]
        assert f"{root}/config:{root}/config:ro" in worker["volumes"]

    def test_the_image_never_carries_the_ignored_file(self) -> None:
        """An image can be pushed, so a private value baked into one leaks the same way."""
        ignored = (ROOT / ".dockerignore").read_text(encoding="utf-8").split()
        assert "*.local.toml" in ignored

    @pytest.mark.parametrize("service", ("web", "worker"))
    @pytest.mark.parametrize("name", PRIVATE_NAMES)
    def test_the_service_passes_the_name_through_unset(
        self, compose: dict[str, Any], service: str, name: str
    ) -> None:
        """This is the rule a one line edit undoes with no visible failure.

        A service that names no variable receives none, whatever the developer's shell holds.
        That is the defect the Settings page reported: it read the mounted file and printed an
        empty Jira site, because the `web` service forwarded nothing.

        The form matters too. ``${NAME:-}`` sends an empty string rather than nothing, and an
        empty string beats the mounted configuration file. A Jira site in
        `config/sodbreak.local.toml` would then lose to a variable nobody set, and the worker
        would refuse to start for a reason no file explains.

        :param compose: The parsed compose file.
        :param service: The service name.
        :param name: The environment name.
        """
        environment = compose["services"][service]["environment"]
        assert name in environment, f"{service} does not forward {name}"
        assert environment[name] is None, f"{service} sends an empty string for {name}"

    def test_the_dashboard_holds_no_jira_credential(self, compose: dict[str, Any]) -> None:
        """A process gets the credentials it uses, and the dashboard uses none.

        ``create_app`` builds its :class:`~sodbreak.jira.feedback.FeedbackChannel` with no
        client, so the web process never calls Jira. A human answer lands in the record store
        and the worker posts it on the next poll. So the Settings page reports ``jira_token``
        as null in that container, and that reading is correct rather than a defect.
        """
        environment = compose["services"]["web"]["environment"]
        assert "SODBREAK_JIRA_TOKEN" not in environment
        assert "SODBREAK_JIRA_USER" not in environment


class TestTheVariableNames:
    """Keep the names in the compose file and the example file spelled the same way."""

    def test_every_shell_name_appears_in_the_example(self, compose: dict[str, Any]) -> None:
        """A name the stack reads from the shell must be a name the example file teaches.

        This is a real defect, not a tidiness rule. A bare ``SODBREAK_JIRA_URL:`` reads the
        developer's own shell, which direnv fills from `.envrc`. So does
        ``SODBREAK_WEB_SECRET_KEY: ${SODBREAK_WEB_SECRET_KEY:-}``. A rename on one side alone
        sends nothing, and `extra="ignore"` then drops it without a word. The worker refuses
        to start and the reason points at Jira rather than at a misspelled name.
        """
        example = (ROOT / ".envrc.example").read_text(encoding="utf-8")
        read_from_shell = {
            name
            for service in compose["services"].values()
            for name, value in (service.get("environment") or {}).items()
            if name.startswith("SODBREAK_")
            and (value is None or (isinstance(value, str) and value.startswith("${SODBREAK_")))
        }
        assert read_from_shell, "no service reads a SODBREAK_ name from the shell"
        for name in sorted(read_from_shell):
            assert f"export {name}=" in example, f"{name} is missing from .envrc.example"

    def test_every_name_resolves_to_a_real_setting(self, compose: dict[str, Any]) -> None:
        """A name no field claims reaches nothing, because ``extra="ignore"`` is set.

        ``council`` and ``providers`` are the two tables a field tree cannot enumerate,
        because an operator names their keys, so a name under either is exempt.
        """
        known = set(single_underscore_aliases(Settings))
        known |= set(single_underscore_aliases(Settings).values())
        known |= {f"SODBREAK_{field.upper()}" for field in Settings.model_fields}
        keyed = ("SODBREAK_COUNCIL__", "SODBREAK_PROVIDERS__")
        for service in compose["services"].values():
            for name in service.get("environment") or {}:
                if not name.startswith("SODBREAK_") or name.startswith(keyed):
                    continue
                assert name in known, f"{name} matches no setting"


class TestTheModelVariables:
    """Keep every provider variable reaching the worker, which is the process that calls."""

    @pytest.mark.parametrize("name", MODEL_NAMES)
    def test_the_worker_reads_it(self, compose: dict[str, Any], name: str) -> None:
        """A provider variable the worker never sees cannot change a single call.

        This is the defect the test exists for, and it already happened once.
        ``FIREWORKS_BASE_URL`` reached ``providers.py`` and reached `.envrc`, and the worker
        block did not name it. A Fireworks account with US data residency then failed with
        403 on every member of every council, and the host shell looked correctly set.

        Both forms pass. A bare name passes the shell value through. A literal value is fine
        too, because the anchor pins ``AWS_REGION`` for the local store.

        :param compose: The parsed compose file.
        :param name: The environment name.
        """
        assert name in (compose["services"]["worker"].get("environment") or {}), (
            f"{name} reaches no model call in the worker"
        )

    @pytest.mark.parametrize("name", MODEL_NAMES)
    def test_the_example_file_teaches_it(self, name: str) -> None:
        """A variable with no entry in the example file is a variable nobody sets.

        :param name: The environment name.
        """
        example = (ROOT / ".envrc.example").read_text(encoding="utf-8")
        assert f"export {name}=" in example, f"{name} is missing from .envrc.example"


class TestBedrockIsOff:
    """A local stack exports throwaway AWS keys, so Bedrock must read as off until named."""

    def test_the_opt_in_passes_through_from_the_shell_and_carries_no_value(
        self, compose: dict[str, Any]
    ) -> None:
        env = compose["services"]["worker"]["environment"]
        assert "SODBREAK_PROVIDERS__BEDROCK__CREDENTIALS" in env
        assert not env["SODBREAK_PROVIDERS__BEDROCK__CREDENTIALS"]
        assert not env["AWS_BEARER_TOKEN_BEDROCK"]
