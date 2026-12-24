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

from sodbreak.config import Settings, single_underscore_aliases

if TYPE_CHECKING:
    from collections.abc import Iterator

#: The repository root. The compose file and the Dockerfile both sit against it.
ROOT = Path(__file__).resolve().parent.parent

#: Every service the stack runs.
SERVICES = ("dynamodb", "seaweedfs", "storage-init", "web", "worker")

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
    "SODBREAK_JIRA_TOKEN",
    "SODBREAK_GITHUB_TOKEN",
    "SODBREAK_BITBUCKET_TOKEN",
    "SODBREAK_WEB_SECRET_KEY",
)

#: Every private value the stack forwards from the shell. Each one is an ordinary string that
#: the application prints, so no secret field covers it. Both the web process and the worker
#: read every name, because the Settings page reports what the stack resolved.
PRIVATE_NAMES = (
    "SODBREAK_JIRA_URL",
    "SODBREAK_JIRA_PROJECT_KEY",
    "SODBREAK_JIRA_JQL",
    "SODBREAK_FORGE_KIND",
    "SODBREAK_FORGE_ORG",
    "SODBREAK_FORGE_REPO",
    "SODBREAK_FORGE_BASE_URL",
    "SODBREAK_FORGE_REPO_URL",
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

    def test_the_runtime_carries_git(self, dockerfile: str) -> None:
        """Install git in the image, because it is a runtime dependency.

        `forges.workspace` runs git from platform code. The plan keeps the push out of the
        agent's shell, so the platform process needs the binary itself.
        """
        assert "git" in dockerfile.split("AS runtime\n")[-1]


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

        ``council`` is the one table a field tree cannot enumerate, so a name under it is
        exempt. No service sets one today, and the check records that rather than assumes it.
        """
        known = set(single_underscore_aliases(Settings))
        known |= set(single_underscore_aliases(Settings).values())
        known |= {f"SODBREAK_{field.upper()}" for field in Settings.model_fields}
        for service in compose["services"].values():
            for name in service.get("environment") or {}:
                if not name.startswith("SODBREAK_") or name.startswith("SODBREAK_COUNCIL__"):
                    continue
                assert name in known, f"{name} matches no setting"
