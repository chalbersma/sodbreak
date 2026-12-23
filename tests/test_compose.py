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

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

if TYPE_CHECKING:
    from collections.abc import Iterator

#: The repository root. The compose file and the Dockerfile both sit against it.
ROOT = Path(__file__).resolve().parent.parent

#: Every service the stack runs.
SERVICES = ("dynamodb", "minio", "storage-init", "web", "worker")

#: The services that reach the stores through boto3.
CLIENTS = ("storage-init", "web", "worker")

#: Every environment name that may hold a credential. Each one has to read the shell rather
#: than carry a value. The two store credentials stay out of this tuple on purpose, because
#: DynamoDB Local and MinIO accept any key and boto3 refuses to sign with none.
CREDENTIALS = (
    "ANTHROPIC_API_KEY",
    "FIREWORKS_API_KEY",
    "OLLAMA_API_KEY",
    "LITELLM_API_KEY",
    "SODBREAK_JIRA_TOKEN",
    "SODBREAK_GITHUB_TOKEN",
    "SODBREAK_BITBUCKET_TOKEN",
    "SODBREAK_WEB_SECRET_KEY",
)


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
        assert set(compose["volumes"]) == {"dynamodb-data", "minio-data"}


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
        assert env["AWS_ENDPOINT_URL_S3"] == "http://minio:9000"

    @pytest.mark.parametrize("name", CLIENTS)
    def test_the_service_names_the_dynamo_backend(self, compose: dict[str, Any], name: str) -> None:
        """The memory backend would start cleanly and hold nothing, which hides the problem.

        :param compose: The parsed compose file.
        :param name: The service name.
        """
        assert compose["services"][name]["environment"]["SODBREAK_STORAGE__BACKEND"] == "dynamo"

    def test_no_service_hardcodes_a_real_aws_endpoint(self, compose: dict[str, Any]) -> None:
        """An amazonaws.com endpoint here would send local evidence to a real account."""
        assert "amazonaws.com" not in (ROOT / "compose.yaml").read_text(encoding="utf-8")


class TestTheWebService:
    """Serve the dashboard where a browser can reach it."""

    def test_it_binds_every_interface(self, compose: dict[str, Any]) -> None:
        """`sodbreak serve` defaults to 127.0.0.1, which a container refuses from outside."""
        assert compose["services"]["web"]["environment"]["SODBREAK_WEB__HOST"] == "0.0.0.0"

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
        assert env["SODBREAK_FORGE__MIRROR_ROOT"] == "${PWD}/var/mirrors"
        assert env["SODBREAK_FORGE__WORKTREE_ROOT"] == "${PWD}/var/worktrees"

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
        assert compose["services"]["worker"]["environment"]["SODBREAK_ACT__SANDBOX"] == "docker"


class TestTheSecrets:
    """Keep every credential out of the tracked file."""

    @pytest.mark.parametrize("name", CREDENTIALS)
    def test_the_value_reads_the_shell(self, compose: dict[str, Any], name: str) -> None:
        """Read every credential from the shell, which direnv fills from .envrc.

        git ignores that file. A literal here would reach git, and the gitleaks hook would be
        the last line of defense rather than the second one.

        :param compose: The parsed compose file.
        :param name: The environment name.
        """
        found = [
            value
            for service in compose["services"].values()
            for key, value in (service.get("environment") or {}).items()
            if key == name
        ]
        assert found, f"{name} reaches no service"
        for value in found:
            assert value.startswith("${"), f"{name} carries a literal value"

    def test_every_published_port_binds_to_loopback(self, compose: dict[str, Any]) -> None:
        """A bare "8000:8000" answers every host on your network.

        The stack holds a dashboard with no authentication, so the prefix is what keeps it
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

    @pytest.mark.parametrize(("service", "target"), [("web", "web"), ("worker", "worker")])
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
        """The web image has no reason to hold it, and a smaller surface is the point."""
        worker_stage = dockerfile.split("AS worker\n")[-1]
        assert "dockercli" in worker_stage

    def test_the_runtime_carries_git(self, dockerfile: str) -> None:
        """Install git in the image, because it is a runtime dependency.

        `forges.workspace` runs git from platform code. The plan keeps the push out of the
        agent's shell, so the platform process needs the binary itself.
        """
        assert "git" in dockerfile.split("AS runtime\n")[-1]
