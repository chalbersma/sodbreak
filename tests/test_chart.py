"""Cover the Helm chart.

`deploy/helm/sodbreak` holds no Python, so nothing imports it. These tests read it as data
instead, the same way `tests/test_compose.py` reads the compose file. Each one guards a rule
that a person can undo with a one line edit and no visible failure.

## These tests never run helm

`make test` promises no network, no container, and no cluster. So nothing here shells out.
The values files and `Chart.yaml` parse as YAML, and the templates under `templates/` are Go
templates that no YAML parser can read, so the rules about them are text rules. `make
helm-lint` is where a real `helm template` runs, and that target needs `make tools-deploy`.

## The rules that matter

A `.Values` key a template reads and no values file defines renders as an empty string rather
than as an error, which is how a renamed setting goes silently missing. DynamoDB Local empties
itself without `-sharedDb`. The Act sandbox mounts nothing useful unless the worker path and
the host path agree, and in the chart that pairing lives in the `Makefile` rather than in a
values file. A credential written into a values file would reach git, which is the one failure
the project refuses outright.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from sodbreak.act.checks import directive_for
from sodbreak.config import Settings, single_underscore_aliases
from test_compose import CREDENTIALS, MODEL_NAMES, PRIVATE_NAMES

if TYPE_CHECKING:
    from collections.abc import Iterator

#: The repository root.
ROOT = Path(__file__).resolve().parent.parent

#: The chart directory. `Chart.yaml` names the chart, and the two have to agree, because helm
#: resolves a dependency and a `helm template` path by directory name.
CHART = ROOT / "deploy" / "helm" / "sodbreak"

#: Every values file in the chart, including the defaults. `make helm-lint` renders all three.
VALUES_FILES = (
    "values.yaml",
    "values-local.yaml",
    "values-local-cronjob.yaml",
    "values-eks.yaml",
)

#: Every template the chart carries. A new file belongs here, so an untested template fails
#: this list rather than passing unread.
TEMPLATES = (
    "_helpers.tpl",
    "configmap.yaml",
    "cronjob-dispatch.yaml",
    "rbac-dispatch.yaml",
    "networkpolicy-job.yaml",
    "secret.yaml",
    "deployment-web.yaml",
    "deployment-worker.yaml",
    "dynamodb-local.yaml",
    "seaweedfs.yaml",
    "service.yaml",
    "serviceaccount.yaml",
    "ingress.yaml",
    "NOTES.txt",
)

#: The two Deployments that run sodbreak itself. Both read the same ConfigMap and the same
#: Secret, so both need the checksum annotations that roll a pod when either changes.
WORKLOADS = ("deployment-web.yaml", "deployment-worker.yaml")

#: The one credential pair that is allowed to be a literal. DynamoDB Local and SeaweedFS accept
#: any key, and boto3 refuses to sign a request with no credential, so an empty value would
#: fail before it reached either service. `tests/test_compose.py` carries the same exemption.
LOCAL_STORE_KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")

#: What those two keys hold. A different value is fine for the services and would mean somebody
#: pasted a real key over them, so the test pins the literal.
LOCAL_STORE_VALUE = "sodbreaklocal"

#: Every `.Values` path a template may read without `values.yaml` declaring it. Empty today,
#: and it should stay that way. `make deploy-local` supplies four values the file cannot hold,
#: because only make knows the checkout path, but each of those four has a declared key with an
#: empty default. A path added here is a path no values file documents.
SET_BY_MAKE = frozenset()

#: The two image names `k3d image import` carries into the node. `docker/Dockerfile` builds
#: them as separate stages and compose.yaml tags them, so `values-local.yaml` has to name the
#: same two or the pods pull an image the node does not hold.
LOCAL_IMAGES = {"sodbreak": "local", "sodbreak-worker": "local"}


@pytest.fixture(scope="module")
def chart() -> dict[str, Any]:
    """Parse `Chart.yaml`.

    :returns: The whole document.
    """
    return yaml.safe_load((CHART / "Chart.yaml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def defaults() -> dict[str, Any]:
    """Parse `values.yaml`.

    :returns: The default values.
    """
    return yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def local() -> dict[str, Any]:
    """Parse `values-local.yaml`.

    :returns: The local values.
    """
    return yaml.safe_load((CHART / "values-local.yaml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def eks() -> dict[str, Any]:
    """Parse `values-eks.yaml`.

    :returns: The cloud values.
    """
    return yaml.safe_load((CHART / "values-eks.yaml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def templates() -> dict[str, str]:
    """Read every template as text.

    A Go template is not YAML, so this reads rather than parses.

    :returns: The file name mapped to its whole text.
    """
    return {name: (CHART / "templates" / name).read_text(encoding="utf-8") for name in TEMPLATES}


@pytest.fixture(scope="module")
def makefile() -> str:
    """Read the Makefile.

    The chart reads several values from the environment, and make is what fills them. So a
    rule about one of those values belongs to both files.

    :returns: The whole text.
    """
    return (ROOT / "Makefile").read_text(encoding="utf-8")


#: One `$(call forward-config,NAME)` or `$(call forward-secret,NAME)` in the Makefile.
#:
#: `make deploy-local` passes each name to one of two functions rather than writing the pair
#: out beside it. Writing it out puts the name of a credential, an equals sign, and a dollar
#: sign into a tracked file, which `sodbreak-env-assignment` and `sodbreak-provider-key` in
#: `.gitleaks.toml` both read as an assigned credential. That produced eight findings, each one
#: a variable name rather than anybody's secret, and neither rule may be loosened to clear
#: them. The comment above `forward-secret` in the Makefile carries the whole reason.
FORWARD_CALL = re.compile(r"\$\(call forward-(config|secret),([A-Z0-9_]+)\)")

#: A ConfigMap key written out rather than forwarded by name.
#:
#: Two remain, and they are the ones only make knows. `$(PWD)` resolves with no shell export,
#: so there is no variable to look up and nothing the example file could teach.
WRITTEN_CONFIG = re.compile(r"--set-string config\.([A-Z0-9_]+)=")


@pytest.fixture(scope="module")
def forwarded(makefile: str) -> dict[str, set[str]]:
    """Map every name ``make deploy-local`` takes from the shell to where it lands.

    A name reaches one destination or the other and never both. The set rather than a single
    string is what lets a test say so, because a dict of one value each would quietly keep the
    last match and report a credential in the ConfigMap as clean.

    :param makefile: The whole Makefile text.
    :returns: Each name, against the destinations it reaches.
    """
    places: dict[str, set[str]] = {}
    for where, name in FORWARD_CALL.findall(makefile):
        places.setdefault(name, set()).add(where)
    return places


@pytest.fixture(scope="module")
def set_directly(makefile: str) -> set[str]:
    """Read the ConfigMap keys make fills from its own knowledge.

    These are separate from the forwarded ones because they answer a different question. A
    forwarded name has to exist in `.envrc.example` for a person to know to export it. One of
    these has nothing to export, so that rule would fail it for the wrong reason.

    :param makefile: The whole Makefile text.
    :returns: Every name set with a literal rather than by lookup.
    """
    return set(WRITTEN_CONFIG.findall(makefile))


def walk(values: Any, path: str) -> tuple[bool, Any]:
    """Resolve a dotted path against a parsed values document.

    :param values: The parsed document.
    :param path: The dotted path, with no leading dot.
    :returns: Whether every segment resolved, and the value it reached.
    """
    current = values
    for segment in path.split("."):
        if not isinstance(current, dict) or segment not in current:
            return False, None
        current = current[segment]
    return True, current


def values_paths(text: str) -> Iterator[str]:
    """Every `.Values` path a template reads.

    A trailing segment such as ``Values.config`` yields ``config``. The regex stops at the
    first character a path cannot hold, so ``{{ .Values.image.tag | default ... }}`` yields
    ``image.tag``.

    :param text: The template text.
    :returns: Each dotted path, in the order it appears.
    """
    for match in re.finditer(r"\.Values\.([A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*)", text):
        yield match.group(1)


class TestTheChartMetadata:
    """Keep `Chart.yaml` honest about what it is."""

    def test_the_name_matches_the_directory(self, chart: dict[str, Any]) -> None:
        """A chart resolves by directory name, so a mismatch breaks `helm template`.

        :param chart: The parsed Chart.yaml.
        """
        assert chart["name"] == CHART.name

    def test_the_app_version_tracks_the_package(self, chart: dict[str, Any]) -> None:
        """A stale appVersion is a stale default image tag, which deploys the wrong build.

        `values.yaml` leaves `image.tag` empty, and `sodbreak.image` falls back to this value.
        So this field decides what a release without an explicit tag pulls.

        :param chart: The parsed Chart.yaml.
        """
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        assert chart["appVersion"] == pyproject["project"]["version"]

    def test_it_carries_no_dependency(self, chart: dict[str, Any]) -> None:
        """A dependency needs `Chart.lock` and a `charts/` directory, and this chart has none.

        The comment in Chart.yaml records why: both Deployments carry checksum annotations, so
        `helm upgrade` rolls them without Reloader. Adding a dependency here without the lock
        file makes `helm template` fail on a clean clone.

        :param chart: The parsed Chart.yaml.
        """
        assert not chart.get("dependencies")
        assert not (CHART / "Chart.lock").exists()


class TestEveryValueResolves:
    """A key a template reads and no values file defines renders as an empty string."""

    @pytest.mark.parametrize("name", TEMPLATES)
    def test_every_values_path_exists_in_the_defaults(
        self, templates: dict[str, str], defaults: dict[str, Any], name: str
    ) -> None:
        """This is the rule that catches a renamed key.

        helm resolves a missing `.Values` path to an empty string rather than to an error. So
        renaming `worker.dockerSocket.enabled` in values.yaml alone leaves the template reading
        a path that is always false, the socket quietly disappears, and every Act run then
        fails on a daemon it cannot reach.

        :param templates: Every template, as text.
        :param defaults: The parsed values.yaml.
        :param name: The template file name.
        """
        for path in values_paths(templates[name]):
            if path in SET_BY_MAKE:
                continue
            found, _ = walk(defaults, path)
            assert found, f"{name} reads .Values.{path}, which values.yaml does not define"

    @pytest.mark.parametrize("name", VALUES_FILES)
    def test_every_values_file_parses(self, name: str) -> None:
        """A values file helm cannot read fails `helm upgrade` after the install started.

        :param name: The values file name.
        """
        parsed = yaml.safe_load((CHART / name).read_text(encoding="utf-8"))
        assert isinstance(parsed, dict)

    def test_every_template_on_disk_is_listed(self) -> None:
        """A template nobody listed is a template no rule here reads.

        TEMPLATES drives every parametrised test in this file, so a new file added to the
        chart and not to that tuple would pass unread.
        """
        on_disk = {path.name for path in (CHART / "templates").iterdir() if path.is_file()}
        assert on_disk == set(TEMPLATES)


class TestTheBlankValueRule:
    """A blank value has to be absent rather than empty, which is the whole local switch."""

    @pytest.mark.parametrize("name", ("configmap.yaml", "secret.yaml"))
    def test_the_template_skips_an_empty_value(self, templates: dict[str, str], name: str) -> None:
        """An empty string beats the configuration file baked into the image.

        This is the compose rule carried across. compose.yaml forwards a private name as a bare
        ``NAME:`` rather than as ``${NAME:-}``, because the second form sends an empty string,
        and the settings loader reads an empty environment value as a real value that wins over
        the TOML file. A Jira site in config/sodbreak.toml would then lose to a variable nobody
        set, and the worker would refuse to start for a reason no file explains.

        `make deploy-local` forwards a name only when the shell holds it, so the guard rarely
        fires. It fires the moment somebody writes ``--set-string config.NAME=""``.

        :param templates: Every template, as text.
        :param name: The template file name.
        """
        assert "if not (empty $value)" in templates[name], (
            f"{name} no longer skips an empty value, so a blank now beats the config file"
        )

    @pytest.mark.parametrize("name", ("configmap.yaml", "secret.yaml"))
    def test_the_template_renders_an_empty_map(self, templates: dict[str, str], name: str) -> None:
        """An empty set has to render `{}` rather than a bare key the API reads as null.

        `data:` with nothing under it parses as null, and the API server rejects it. The
        default values carry no secret at all, so this is the path a plain
        `helm install sodbreak deploy/helm/sodbreak` takes.

        :param templates: Every template, as text.
        :param name: The template file name.
        """
        assert "toYaml $out" in templates[name]


class TestTheRecordStore:
    """DynamoDB Local empties itself when one argument goes missing."""

    def test_it_shares_one_database(self, templates: dict[str, str]) -> None:
        """Without `-sharedDb` the file name includes the access key and the region.

        A changed key then opens an empty database, and every record appears to vanish with no
        error anywhere.

        :param templates: Every template, as text.
        """
        assert "-sharedDb" in templates["dynamodb-local.yaml"]

    def test_it_reports_no_telemetry(self, templates: dict[str, str]) -> None:
        """A local run reports nothing to AWS.

        :param templates: Every template, as text.
        """
        assert "-disableTelemetry" in templates["dynamodb-local.yaml"]

    def test_the_data_path_matches_the_working_directory(self, templates: dict[str, str]) -> None:
        """`-dbPath ./data` resolves against the working directory, not against the mount.

        So the volume has to mount at /home/dynamodblocal/data and the container has to run
        there. Moving either one puts the SQLite file somewhere the volume does not cover, and
        the records then vanish on the next pod restart rather than on this one.

        :param templates: Every template, as text.
        """
        text = templates["dynamodb-local.yaml"]
        assert "workingDir: /home/dynamodblocal" in text
        assert "mountPath: /home/dynamodblocal/data" in text
        assert "./data" in text

    def test_it_runs_as_root(self, templates: dict[str, str]) -> None:
        """The volume mount point arrives root owned and the image runs as uid 1000.

        The failure is `SQLiteException: [14] unable to open database file`, repeated every
        three seconds, with the port open the whole time. So a client sees a hang rather than
        a refusal, which is why this one pod is the exception to runAsNonRoot.

        :param templates: Every template, as text.
        """
        assert "runAsUser: 0" in templates["dynamodb-local.yaml"]


class TestTheEndpointSwitch:
    """Two absent variables are the whole switch from a local store to real AWS."""

    def test_the_chart_derives_both_endpoints(self, templates: dict[str, str]) -> None:
        """Only the chart knows the Service names, so no values file may hardcode them.

        A values file naming `http://sodbreak-dynamodb:8000` breaks on any release name but
        `sodbreak`, and `helm install my-sodbreak` is an ordinary thing to type.

        :param templates: Every template, as text.
        """
        text = templates["configmap.yaml"]
        assert "AWS_ENDPOINT_URL_DYNAMODB" in text
        assert "AWS_ENDPOINT_URL_S3" in text
        assert 'include "sodbreak.fullname"' in text

    @pytest.mark.parametrize("name", VALUES_FILES)
    def test_no_values_file_sets_an_endpoint(self, name: str) -> None:
        """A hardcoded endpoint beats the derived one and points at a Service that may not run.

        :param name: The values file name.
        """
        parsed = yaml.safe_load((CHART / name).read_text(encoding="utf-8"))
        for key in parsed.get("config") or {}:
            assert not key.startswith("AWS_ENDPOINT_URL_"), f"{name} hardcodes {key}"

    def test_the_cloud_values_run_no_emulator(self, eks: dict[str, Any]) -> None:
        """Real AWS needs neither emulator, and an enabled one would shadow it.

        :param eks: The parsed values-eks.yaml.
        """
        assert eks["dynamodbLocal"]["enabled"] is False
        assert eks["seaweedfs"]["enabled"] is False


class TestTheSecrets:
    """A credential in a tracked file reaches git, which is the one refusal."""

    @pytest.mark.parametrize("name", VALUES_FILES)
    def test_no_values_file_carries_a_credential(self, name: str) -> None:
        """`make deploy-local` forwards each one from the shell, so no file needs a value.

        direnv fills that shell from `.envrc`, and `.gitignore` covers `.envrc`. A literal here
        would reach a public repository, and the gitleaks hook reads this path.

        :param name: The values file name.
        """
        parsed = yaml.safe_load((CHART / name).read_text(encoding="utf-8"))
        written = (parsed.get("secrets") or {}).get("values") or {}
        for credential in CREDENTIALS:
            assert not written.get(credential), f"{name} carries a literal {credential}"
        for key, value in (parsed.get("config") or {}).items():
            assert key not in CREDENTIALS, f"{name} puts {key} in the ConfigMap, not the Secret"
            assert value is not None

    def test_the_local_store_keys_are_the_documented_literals(self, local: dict[str, Any]) -> None:
        """These two are the only literal credentials the chart admits.

        DynamoDB Local and SeaweedFS accept any key, and boto3 refuses to sign a request with
        none, so an empty value would fail before it reached either service. Pinning the literal
        is how a real key pasted over them fails this test rather than reaching git.

        :param local: The parsed values-local.yaml.
        """
        for key in LOCAL_STORE_KEYS:
            assert local["config"][key] == LOCAL_STORE_VALUE

    def test_the_cloud_values_carry_no_store_key_at_all(self, eks: dict[str, Any]) -> None:
        """Real AWS reads the ServiceAccount, and a key in a Secret is what that replaces.

        :param eks: The parsed values-eks.yaml.
        """
        for key in LOCAL_STORE_KEYS:
            assert key not in eks["config"]

    def test_the_cloud_values_expect_a_secret_written_elsewhere(self, eks: dict[str, Any]) -> None:
        """`existingSecret` turns the Secret template off, which is the only safe cloud path.

        :param eks: The parsed values-eks.yaml.
        """
        assert eks["secrets"]["existingSecret"]

    def test_the_install_never_echoes_its_own_command(self, makefile: str) -> None:
        """A recipe line reaches the terminal before it runs, and this one carries every token.

        Without the `@` the whole command reaches the terminal, a CI log, and anybody watching a
        screen share. `legacy-stack-config` prints real tokens too, and that one is asked for.
        This target is not.

        :param makefile: The whole Makefile text.
        """
        assert "@$(HELM) upgrade --install" in makefile

    def test_the_escape_hatch_turns_the_template_off(self, templates: dict[str, str]) -> None:
        """Rendering both a chart Secret and an external one gives two sources of truth.

        :param templates: Every template, as text.
        """
        assert "if not .Values.secrets.existingSecret" in templates["secret.yaml"]


class TestTheActSandbox:
    """The Act stage reaches a daemon, and nothing in the chart can pretend otherwise."""

    def test_the_socket_is_off_by_default(self, defaults: dict[str, Any]) -> None:
        """Mounting it grants control of the node, so a default install must not.

        The sandbox exists because the harness documentation says its own allowlists are best
        effort and not a security boundary. A socket mount works against that reason, which is
        a trade a person opts into rather than inherits.

        :param defaults: The parsed values.yaml.
        """
        assert defaults["worker"]["dockerSocket"]["enabled"] is False

    def test_the_cloud_values_mount_no_socket(self, eks: dict[str, Any]) -> None:
        """A node in a shared cluster is not a laptop.

        The cloud values run the worker in cronjob mode, where each unit of work runs in its
        own Job pod and the pod is the sandbox boundary, so no socket is ever mounted.

        :param eks: The parsed values-eks.yaml.
        """
        assert eks["worker"]["mode"] == "cronjob"
        assert not (eks["worker"].get("dockerSocket") or {}).get("enabled")

    def test_the_local_values_mount_it(self, local: dict[str, Any]) -> None:
        """Without it the local worker has no daemon, and every Act run fails on the first call.

        :param local: The parsed values-local.yaml.
        """
        assert local["worker"]["dockerSocket"]["enabled"] is True
        assert local["config"]["SODBREAK_ACT_SANDBOX"] == "docker"

    def test_make_mounts_the_checkout_at_the_same_path_on_both_sides(self, makefile: str) -> None:
        """This is the compose path identity rule, moved into the Makefile.

        The sandbox mount is `--volume <root>:/work`, and the daemon that owns the socket
        resolves `<root>`. A path such as /app/var means nothing to that daemon, so it would
        mount an empty directory and the agent would read no code.

        git turns the mismatch into a failure rather than into an empty directory. A worktree
        records an absolute path in two files, so a `gitdir:` pointer written under one path is
        unreadable under the other. The next cycle reports `not a git repository` and refuses
        the worktree it wrote itself.

        :param makefile: The whole Makefile text.
        """
        assert 'worker.hostPaths[0].path="$(PWD)/var"' in makefile
        assert 'worker.hostPaths[0].mountPath="$(PWD)/var"' in makefile

    def test_the_cluster_forwards_both_host_paths_into_the_node(self, makefile: str) -> None:
        """A k3d node is a container running containerd, so it holds neither by itself.

        Without the socket forward the hostPath mount finds nothing. Without the checkout
        forward the path identity above resolves to an empty directory inside the node.

        :param makefile: The whole Makefile text.
        """
        assert "--volume /var/run/docker.sock:/var/run/docker.sock" in makefile
        assert "--volume $(PWD)/var:$(PWD)/var" in makefile

    def test_the_sandbox_image_is_built_before_the_images_load(self, makefile: str) -> None:
        """The worker runs `docker run` against the host daemon, so the host needs the image.

        An image imported into the k3d node would not be there. `image-load` therefore depends
        on `sandbox-build`, exactly as `legacy-stack-up` does.

        :param makefile: The whole Makefile text.
        """
        assert "image-load: sandbox-build" in makefile


class TestThePrivateValues:
    """A name the worker needs and nothing forwards does nothing, silently."""

    @pytest.mark.parametrize("name", PRIVATE_NAMES)
    def test_make_forwards_it(self, forwarded: dict[str, set[str]], name: str) -> None:
        """These are private rather than secret, so they travel in the ConfigMap.

        The defect this guards already happened on the compose side.
        `SODBREAK_JIRA_AUTO_FILE_FRAMEWORK=true` sat in `.envrc`, the host resolved it, and no
        service forwarded it. The groom then logged `0 filed` for hours with nothing wrong
        anywhere a person would look.

        :param forwarded: Every forwarded name, against where it lands.
        :param name: The environment name.
        """
        assert forwarded.get(name) == {"config"}, f"{name} reaches no pod"

    @pytest.mark.parametrize("name", CREDENTIALS)
    def test_make_forwards_every_credential_into_the_secret(
        self, forwarded: dict[str, set[str]], name: str
    ) -> None:
        """A credential belongs in the Secret rather than in the ConfigMap.

        The equality is the assertion. A name that reached both would land in a ConfigMap any
        reader of the namespace can print, and `forward-config` beside `forward-secret` is a
        one word edit.

        :param forwarded: Every forwarded name, against where it lands.
        :param name: The environment name.
        """
        assert forwarded.get(name) == {"secret"}, f"{name} reaches no Secret of its own"

    @pytest.mark.parametrize("name", MODEL_NAMES)
    def test_every_model_variable_reaches_a_pod(
        self,
        forwarded: dict[str, set[str]],
        defaults: dict[str, Any],
        local: dict[str, Any],
        name: str,
    ) -> None:
        """A provider variable no pod sees cannot change a single call.

        `llm/providers.py` is the source of this list, so a new provider arrives here with no
        edit to this file. The defect it guards already happened once on the compose side:
        `FIREWORKS_BASE_URL` reached providers.py and reached `.envrc`, and no service named
        it. Every council member then failed with 403 while the host shell looked correct.

        Two sources count. `make deploy-local` forwards a name that differs per person, and a
        values file sets one that does not. `AWS_REGION` takes the second path, because the
        local store answers for one region and the file names it.

        :param forwarded: Every forwarded name, against where it lands.
        :param defaults: The parsed values.yaml.
        :param local: The parsed values-local.yaml.
        :param name: The environment name.
        """
        written = set(defaults.get("config") or {}) | set(local.get("config") or {})
        written |= set((local.get("secrets") or {}).get("values") or {})
        assert name in forwarded or name in written, f"{name} reaches no model call"

    def test_every_forwarded_name_appears_in_the_example(
        self, forwarded: dict[str, set[str]]
    ) -> None:
        """A name make reads from the shell must be a name the example file teaches.

        A rename on one side alone forwards nothing, and `extra="ignore"` then drops it without
        a word.

        :param forwarded: Every forwarded name, against where it lands.
        """
        example = (ROOT / ".envrc.example").read_text(encoding="utf-8")
        assert forwarded, "make forwards nothing from the shell"
        for name in sorted(forwarded):
            assert f"export {name}=" in example, f"{name} is missing from .envrc.example"

    def test_every_setting_name_resolves_to_a_real_field(
        self, forwarded: dict[str, set[str]], set_directly: set[str]
    ) -> None:
        """A name no field claims reaches nothing, because `extra="ignore"` is set.

        This reads the values files and the Makefile together, because a name can arrive from
        either one.

        :param forwarded: Every forwarded name, against where it lands.
        :param set_directly: Every name make fills with a literal.
        """
        known = set(single_underscore_aliases(Settings))
        known |= set(single_underscore_aliases(Settings).values())
        known |= {f"SODBREAK_{field.upper()}" for field in Settings.model_fields}
        names = {name for name in (set(forwarded) | set_directly) if name.startswith("SODBREAK_")}
        for file_name in VALUES_FILES:
            parsed = yaml.safe_load((CHART / file_name).read_text(encoding="utf-8"))
            names |= {key for key in (parsed.get("config") or {}) if key.startswith("SODBREAK_")}
            names |= {
                key
                for key in ((parsed.get("secrets") or {}).get("values") or {})
                if key.startswith("SODBREAK_")
            }
        assert names, "nothing sets a SODBREAK_ name"
        for name in sorted(names):
            if name.startswith(("SODBREAK_COUNCIL__", "SODBREAK_PROVIDERS__")):
                continue
            assert name in known, f"{name} matches no setting"


class TestTheWorkloads:
    """Both Deployments read one ConfigMap and one Secret, and both have to roll with them."""

    @pytest.mark.parametrize("name", WORKLOADS)
    def test_it_rolls_when_the_environment_changes(
        self, templates: dict[str, str], name: str
    ) -> None:
        """Without these annotations `helm upgrade` changes the ConfigMap and nothing restarts.

        The pods then run the previous environment until something else rolls them, which is
        the failure a Reloader dependency would otherwise answer. Chart.yaml records that trade.

        :param templates: Every template, as text.
        :param name: The template file name.
        """
        text = templates[name]
        assert "checksum/config:" in text
        assert "checksum/secret:" in text

    @pytest.mark.parametrize("name", WORKLOADS)
    def test_it_reads_both_sources(self, templates: dict[str, str], name: str) -> None:
        """The shared block uses envFrom, so a new setting needs no template edit.

        :param templates: Every template, as text.
        :param name: The template file name.
        """
        assert 'include "sodbreak.containerCommon"' in templates[name]

    @pytest.mark.parametrize("name", WORKLOADS)
    def test_it_sets_a_security_context(self, templates: dict[str, str], name: str) -> None:
        """A container with no securityContext inherits the pod's and keeps every capability.

        The shared block carries neither securityContext nor volumeMounts on purpose: the
        worker overrides both, and a key emitted twice in one container is a duplicate YAML key
        rather than an override. So each container has to state it.

        :param templates: Every template, as text.
        :param name: The template file name.
        """
        assert "securityContext:" in templates[name]

    def test_the_defaults_drop_every_capability(self, defaults: dict[str, Any]) -> None:
        """The web process needs none of them.

        :param defaults: The parsed values.yaml.
        """
        assert defaults["containerSecurityContext"]["capabilities"]["drop"] == ["ALL"]
        assert defaults["containerSecurityContext"]["allowPrivilegeEscalation"] is False
        assert defaults["podSecurityContext"]["runAsNonRoot"] is True

    def test_the_uid_matches_the_one_the_image_creates(self, defaults: dict[str, Any]) -> None:
        """`runAsNonRoot: true` on its own does not start a pod from this image.

        docker/Dockerfile names its user `sodbreak`, and the kubelet reads a name as unverifiable.
        It refuses the container with `image has non numeric user (sodbreak), cannot verify user
        is non-root`, and the pod sits in CreateContainerConfigError until somebody reads the
        event. Naming the uid answers the question. A uid that does not match the image is worse
        than none: the process then owns none of /app.

        :param defaults: The parsed values.yaml.
        """
        dockerfile = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
        found = re.search(r"useradd --uid (\d+)", dockerfile)
        assert found, "docker/Dockerfile creates no user with a fixed uid"
        uid = int(found.group(1))
        assert defaults["podSecurityContext"]["runAsUser"] == uid
        assert defaults["podSecurityContext"]["runAsGroup"] == uid
        assert defaults["podSecurityContext"]["fsGroup"] == uid

    def test_the_worker_keeps_the_image_working_directory(
        self, makefile: str, defaults: dict[str, Any], local: dict[str, Any]
    ) -> None:
        """Moving the worker out of /app leaves it reading no configuration file.

        compose.yaml sets `working_dir: ${PWD}` and mounts the host config directory back at the
        matching path, so the worker still finds one. A cluster has no host checkout to mount.
        Set this and the worker starts on the model defaults alone, then refuses with `a
        configured role cannot reach its model backend`, which names nothing about a directory.

        :param makefile: The whole Makefile text.
        :param defaults: The parsed values.yaml.
        :param local: The parsed values-local.yaml.
        """
        assert not defaults["worker"]["workingDir"]
        assert not local["worker"]["workingDir"]
        assert "worker.workingDir=" not in makefile

    def test_the_worker_runs_as_root_and_says_so(self, defaults: dict[str, Any]) -> None:
        """The docker socket on a node is root owned, so the worker stage runs as root.

        This is the one place the chart leaves runAsNonRoot behind, and the value is explicit
        rather than inherited so that reading values.yaml shows it.

        :param defaults: The parsed values.yaml.
        """
        assert defaults["worker"]["securityContext"]["runAsUser"] == 0
        assert defaults["worker"]["securityContext"]["capabilities"]["drop"] == ["ALL"]

    def test_the_storage_init_container_bounds_each_attempt(
        self, templates: dict[str, str], defaults: dict[str, Any]
    ) -> None:
        """Without `timeout` one attempt can hang for the whole boto3 retry schedule.

        The loop then never reaches its second pass, and the pod sits in Init for as long as
        you leave it. A bounded attempt turns that into a visible retry count.

        :param templates: Every template, as text.
        :param defaults: The parsed values.yaml.
        """
        assert "timeout {{ .Values.storageInit.timeoutSeconds }}" in templates["_helpers.tpl"]
        assert defaults["storageInit"]["timeoutSeconds"] > 0
        assert defaults["storageInit"]["attempts"] > 1

    @pytest.mark.parametrize("name", WORKLOADS)
    def test_it_waits_for_the_stores(self, templates: dict[str, str], name: str) -> None:
        """Kubernetes has no depends_on, so the wait is an initContainer on every workload.

        compose.yaml gates both services on `service_completed_successfully`. An initContainer
        covers the same ground and also covers a pod rescheduled a week after install, which a
        Helm hook Job does not.

        :param templates: Every template, as text.
        :param name: The template file name.
        """
        assert 'include "sodbreak.storageInit"' in templates[name]

    def test_the_cloud_values_create_no_table(self, eks: dict[str, Any]) -> None:
        """A pod that creates a real table needs a grant the records do not need.

        :param eks: The parsed values-eks.yaml.
        """
        assert eks["storageInit"]["enabled"] is False


class TestTheLocalImages:
    """`k3d image import` carries two named images, and the pods have to ask for those two."""

    def test_the_local_values_name_the_images_make_builds(self, local: dict[str, Any]) -> None:
        """A tag mismatch shows up as ErrImageNeverPull, which names no fix.

        compose.yaml tags the two stages `sodbreak:local` and `sodbreak-worker:local`, and
        `make image-load` imports exactly those two.

        :param local: The parsed values-local.yaml.
        """
        assert local["image"]["repository"] == "sodbreak"
        assert local["image"]["tag"] == LOCAL_IMAGES["sodbreak"]
        assert local["worker"]["image"]["repository"] == "sodbreak-worker"
        assert local["worker"]["image"]["tag"] == LOCAL_IMAGES["sodbreak-worker"]

    def test_the_local_values_never_pull(self, local: dict[str, Any]) -> None:
        """The images live in the node's own store. A pull looks in a registry without them.

        :param local: The parsed values-local.yaml.
        """
        assert local["image"]["pullPolicy"] == "Never"

    def test_make_imports_both(self, makefile: str) -> None:
        """An image built and not imported leaves the pod pulling from nowhere.

        :param makefile: The whole Makefile text.
        """
        assert "$(K3D) image import $(WEB_IMAGE) $(WORKER_IMAGE)" in makefile


class TestTheLintTarget:
    """`lint-iac-helm` is an Enforced target, and it names this target by hand."""

    def test_the_directive_names_a_target_this_repo_has(self, makefile: str) -> None:
        """The agent asks other projects for `make helm-lint`, so this repo needs one too.

        `CHECK_DIRECTIVES` is fixed in code rather than read from a repository, because a
        repository declared list is a file the agent can write. That makes this pairing a thing
        two files have to agree on: the directive names the target, and the Makefile defines it.
        Before this branch the target did not exist, and the Enforced target could not pass.

        :param makefile: The whole Makefile text.
        """
        directive = directive_for("make helm-lint")
        assert directive is not None
        assert directive.target_id == "lint-iac-helm"
        assert f"\n{directive.name}:" in makefile, f"the Makefile defines no {directive.command}"
        recipe = makefile.split(f"\n{directive.name}:", 1)[1].split("\n\n", 1)[0]
        assert directive.tool in recipe, f"{directive.command} runs no {directive.tool}"

    def test_it_lints_and_renders(self, makefile: str) -> None:
        """The target text has to ask for both.

        `helm lint` reads the default values alone. `helm template` is the step that catches a
        values file written for one environment.

        :param makefile: The whole Makefile text.
        """
        assert "$(HELM) lint $(CHART)" in makefile
        assert "$(HELM) template $(RELEASE) $(CHART)" in makefile

    def test_it_renders_every_values_file(self, makefile: str) -> None:
        """A loop over the glob picks up a new values file with no edit here.

        The chart defaults render separately, because the glob matches `values-*.yaml` alone.

        :param makefile: The whole Makefile text.
        """
        assert "$(CHART)/values-*.yaml" in makefile


class TestBedrockIsOff:
    """The local values export throwaway AWS keys, so nothing may opt Bedrock in for them."""

    @pytest.mark.parametrize("name", VALUES_FILES)
    def test_no_values_file_opts_bedrock_in(self, name: str) -> None:
        parsed = yaml.safe_load((CHART / name).read_text(encoding="utf-8"))
        config = parsed.get("config") or {}
        assert not config.get("SODBREAK_PROVIDERS__BEDROCK__CREDENTIALS")
        written = (parsed.get("secrets") or {}).get("values") or {}
        assert not written.get("AWS_BEARER_TOKEN_BEDROCK")

    def test_the_install_forwards_the_opt_in_from_the_shell(self, makefile: str) -> None:
        """An operator who wants the chain sets one word in `.envrc`, and the install carries it."""
        assert "forward-config,SODBREAK_PROVIDERS__BEDROCK__CREDENTIALS" in makefile


@pytest.fixture(scope="module")
def local_cronjob() -> dict[str, Any]:
    """Parse `values-local-cronjob.yaml`.

    :returns: The local cronjob overlay.
    """
    return yaml.safe_load((CHART / "values-local-cronjob.yaml").read_text(encoding="utf-8"))


class TestCronjobMode:
    """`worker.mode: cronjob` swaps the poller for a dispatcher and one Job per unit."""

    def test_the_default_mode_is_the_deployment(self, defaults: dict[str, Any]) -> None:
        """An existing release changes nothing on upgrade."""
        assert defaults["worker"]["mode"] == "deployment"

    def test_each_worker_shape_renders_in_its_own_mode_alone(
        self, templates: dict[str, str]
    ) -> None:
        assert 'eq .Values.worker.mode "deployment"' in templates["deployment-worker.yaml"]
        for name in ("cronjob-dispatch.yaml", "rbac-dispatch.yaml", "networkpolicy-job.yaml"):
            assert 'eq .Values.worker.mode "cronjob"' in templates[name], name

    def test_the_cronjob_runs_the_dispatcher_one_at_a_time(self, templates: dict[str, str]) -> None:
        text = templates["cronjob-dispatch.yaml"]
        assert "kind: CronJob" in text
        assert "concurrencyPolicy: Forbid" in text
        # The image sets a CMD and no ENTRYPOINT, so the command has to name the binary.
        assert "- sodbreak\n                - dispatch" in text
        assert 'include "sodbreak.workerImage"' in text
        assert "checksum/config:" in text

    def test_the_role_grants_jobs_in_the_namespace_alone(self, templates: dict[str, str]) -> None:
        text = templates["rbac-dispatch.yaml"]
        assert "kind: Role\n" in text
        assert "kind: ClusterRole" not in text
        assert '"jobs"' in text
        assert '"create"' in text
        assert 'include "sodbreak.serviceAccountName"' in text

    def test_the_configmap_hands_the_dispatcher_its_job_shape(
        self, templates: dict[str, str]
    ) -> None:
        """The Job shape is JSON in the ConfigMap, so every deployment detail stays in values."""
        text = templates["configmap.yaml"]
        assert "SODBREAK_DISPATCH_JOB_TEMPLATE" in text
        assert "toJson" in text
        assert '"SODBREAK_ACT_SANDBOX" "local"' in text
        assert "SODBREAK_DISPATCH_NAMESPACE" in text

    def test_the_job_shape_names_no_socket(self, defaults: dict[str, Any]) -> None:
        """The Job pod is the sandbox boundary, and it runs as the image's own user."""
        job = defaults["dispatch"]["job"]
        assert job["securityContext"]["runAsNonRoot"] is True
        assert job["securityContext"]["runAsUser"] == 10001
        assert "dockerSocket" not in job

    def test_the_network_policy_is_off_by_default(self, defaults: dict[str, Any]) -> None:
        """A cluster with no policy controller would accept it and enforce nothing."""
        assert defaults["dispatch"]["networkPolicy"]["enabled"] is False

    def test_the_local_overlay_turns_the_mode_on_and_the_socket_off(
        self, local_cronjob: dict[str, Any]
    ) -> None:
        assert local_cronjob["worker"]["mode"] == "cronjob"
        assert local_cronjob["worker"]["dockerSocket"]["enabled"] is False

    def test_the_cloud_values_run_the_worker_as_jobs(self, eks: dict[str, Any]) -> None:
        """The mode that needs no socket is the one a cluster can run."""
        assert eks["worker"]["enabled"] is True
        assert eks["worker"]["mode"] == "cronjob"

    def test_make_installs_the_local_overlay(self, makefile: str) -> None:
        assert "deploy-local-cronjob:" in makefile
        assert "values-local-cronjob.yaml" in makefile
        assert "$(EXTRA_VALUES)" in makefile

    def test_the_deadline_outlives_the_lease(self, defaults: dict[str, Any]) -> None:
        """A lease that outlived its pod would hold an issue nobody is working on."""
        assert defaults["dispatch"]["jobDeadlineSeconds"] >= 3600
