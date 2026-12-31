"""Tests for the Act executor that gives a model tools.

No test here starts a container, and no test reaches a model. ``FunctionModel`` scripts the
answer, and the capability list is built and inspected rather than run. That split is
deliberate: the capability list is the security surface, so a test asserts its contents,
and a container is an integration concern that belongs to the verification run.

Four properties carry the weight.

1. **``Coder`` is absent.** Its shell empties the destructive command denylist, and a second
   ``Shell`` beside it would leave the model holding both.
2. **The operator denylist reaches the shell.** The allowlist matches one word, so
   ``git status; curl http://elsewhere`` passes it. Only the operator denylist stops that.
3. **A step the model forgot becomes ``skipped``.** A silent omission would read as a clean
   run.
4. **An approval request becomes data.** The run stops, and the question reaches the queue
   with the tool call id that makes it answerable.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from pydantic_ai import Agent, DeferredToolRequests
from pydantic_ai.conversation import Conversation
from pydantic_ai.exceptions import UnexpectedModelBehavior, UsageLimitExceeded
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import (
    AgentInfo,
    DeltaToolCall,
    DeltaToolCalls,
    FunctionModel,
)
from pydantic_ai.workspaces import WorkspaceError, WorkspaceRef

from sodbreak.act.checks import RepoChecks
from sodbreak.act.harness import (
    ACTOR_ROLE,
    ATTEMPT_CHARS,
    FILE_TOOLS,
    REPAIRER_ROLE,
    SECRET_FILE_PATTERNS,
    SHELL_TOOLS,
    VERIFICATION_ATTEMPTS,
    ActReport,
    HarnessExecutor,
    StepReport,
    act_prompt,
    build_capabilities,
    destroy_sandboxes,
    forget_sandboxes,
    mirror_path,
    ops_prompt,
    outcomes_for,
    planning_prompt,
    questions_for,
    redaction_guard,
    repair_prompt,
    sandbox_capability,
    shell_rules,
)
from sodbreak.act.protocol import (
    ActError,
    ActExecutor,
    ActRequest,
    ActResult,
    ActStepStatus,
    ActUnverified,
    SandboxUnavailableError,
    StopReason,
)
from sodbreak.config import Sandbox, Settings
from sodbreak.llm.registry import ModelRegistry, UnknownRoleError
from sodbreak.models.plan import Plan, PlanStep, Risk
from sodbreak.models.work import WorkItem

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Sequence

    from pydantic_ai.messages import ModelMessage


def plan_for() -> Plan:
    """Build a two step plan with targets, files, and acceptance criteria.

    :returns: The plan.
    """
    return Plan(
        cycle_id="c-1",
        rationale="The injection target fails.",
        steps=[
            PlanStep(
                id="step-1",
                intent="Parameterize the user lookup query",
                targets=["owasp-a03-injection"],
                acceptance=["No formatted SQL string remains"],
                files=["src/app/users.py"],
            ),
            PlanStep(
                id="step-2",
                intent="Drop the legacy admin endpoint",
                risk=Risk.HIGH,
                depends_on=["step-1"],
            ),
        ],
    )


def make_worktree(tmp_path: Path, *, commondir: bool = True) -> tuple[Path, Path]:
    """Build the file layout `git worktree add` writes, with no git binary.

    Three pieces matter. The working tree holds a `.git` file rather than a directory. The
    file names the gitdir by absolute path. The gitdir sits under `worktrees/<name>` inside
    the mirror, and it carries a `commondir` file pointing back at the mirror.

    :param tmp_path: The scratch directory.
    :param commondir: Write the `commondir` file. ``False`` covers the fallback.
    :returns: The working tree and the mirror.
    """
    mirror = tmp_path / "mirrors" / "repo.git"
    gitdir = mirror / "worktrees" / "ISS-1"
    gitdir.mkdir(parents=True)
    if commondir:
        (gitdir / "commondir").write_text("../..\n", encoding="utf-8")

    root = tmp_path / "worktrees" / "ISS-1"
    root.mkdir(parents=True)
    (root / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    return root, mirror


@pytest.fixture
def settings() -> Settings:
    """Build settings with no configuration file in the way.

    :returns: The default settings.
    """
    return Settings()


@pytest.fixture
def act_request(tmp_path: Path) -> ActRequest:
    """Build a request against a real directory.

    :param tmp_path: The pytest temporary directory.
    :returns: The request.
    """
    return ActRequest(
        cycle_id="c-1",
        root=tmp_path,
        plan=plan_for(),
        work_item_key="SOD-412",
        branch="sodbreak/sod-412",
        guidance="Never build SQL with a format string.",
    )


def scripted(
    answer: Callable[[list[ModelMessage], AgentInfo], ModelResponse],
) -> FunctionModel:
    """Build a model that answers the same way, whether the run streams or not.

    The executor registers an ``on_event`` listener for the verification gate, and
    pydantic-ai streams every node once a listener exists. A ``FunctionModel`` with no
    ``stream_function`` then asserts rather than answering. So this renders the scripted
    response a second time, as a delta stream.

    :param answer: The scripted response.
    :returns: The model, for both the plain path and the streamed one.
    """

    async def stream(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        """Render the scripted response as a stream of deltas.

        :param messages: The history so far.
        :param info: What the agent declared.
        :returns: One delta per part.
        """
        response = answer(messages, info)
        for index, part in enumerate(response.parts):
            if isinstance(part, ToolCallPart):
                yield {index: DeltaToolCall(name=part.tool_name, json_args=part.args_as_json_str())}
            elif isinstance(part, TextPart):
                yield part.content

    return FunctionModel(answer, stream_function=stream)


def reporting(report: ActReport) -> FunctionModel:
    """Build a model that answers once with one report.

    :param report: The report to answer with.
    :returns: The model.
    """

    def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, report.model_dump())])

    return scripted(answer)


def raising(error: Exception) -> FunctionModel:
    """Build a model that raises instead of answering.

    :param error: What to raise.
    :returns: The model.
    """

    def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise error

    return scripted(answer)


def calling(tool: str, args: dict[str, Any]) -> FunctionModel:
    """Build a model that calls one tool, over and over, and never reports.

    The executor holds no capability, so no such tool exists and every call comes back
    refused. The run then exhausts its retries and raises, which is the failure shape one
    observed run hit on a refused ``shell`` call.

    :param tool: The tool name to call.
    :param args: The arguments to call it with.
    :returns: The model.
    """

    def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart(tool, args)])

    return scripted(answer)


def executor_with(
    model: FunctionModel, settings: Settings, retries: int | None = None
) -> HarnessExecutor:
    """Build an executor that holds no capability and so reaches no sandbox.

    :param model: The scripted model.
    :param settings: The resolved settings.
    :param retries: Override the retry count. ``None`` keeps the shipped default, which is
        what every test but the retry tests wants.
    :returns: The executor.
    """
    extra = {} if retries is None else {"retries": retries}
    return HarnessExecutor(
        settings=settings,
        registry=ModelRegistry.for_testing([ACTOR_ROLE], model=model),
        capabilities=[],
        **extra,
    )


def names_of(capabilities: Sequence[Any]) -> list[str]:
    """List the class name of each capability.

    :param capabilities: The capability list.
    :returns: The class names, in order.
    """
    return [type(capability).__name__ for capability in capabilities]


def executor_holding(settings: Settings, held: Conversation | None) -> HarnessExecutor:
    """Build an executor whose conversation store answers with one history.

    The real store reaches the record store and the blob store, and `conversation()` only
    asks it to load. So this stands in for the factory rather than running either store.

    :param settings: The resolved settings.
    :param held: What a load returns. ``None`` covers a first run.
    :returns: The executor.
    """

    class FakeStore:
        """The one method `conversation()` calls."""

        async def load(self, conversation_id: str) -> Conversation | None:
            """Answer with the prepared history.

            :param conversation_id: Which conversation. This store holds only one.
            :returns: The history, or ``None``.
            """
            return held

    class FakeStores:
        """The factory the executor holds."""

        def for_cycle(self, cycle_id: str) -> FakeStore:
            """Answer with the one store.

            :param cycle_id: Which cycle. This factory serves every cycle alike.
            :returns: The store.
            """
            return FakeStore()

    return HarnessExecutor(
        settings=settings,
        registry=ModelRegistry.for_testing([ACTOR_ROLE], model=reporting(ActReport())),
        capabilities=[],
        conversations=FakeStores(),  # type: ignore[arg-type]
    )


def responded(ref_id: str | None, text: str = "did the work") -> ModelResponse:
    """Build the response a saved conversation holds, with or without a sandbox reference.

    A real run writes the reference itself. ``None`` covers the local sandbox, where no
    container answers and the field stays empty.

    :param ref_id: The container name, or ``None`` for a response that names none.
    :param text: What the model said, so a test can assert the rest of the message survives.
    :returns: The response.
    """
    ref = None if ref_id is None else WorkspaceRef(provider="docker", id=ref_id)
    return ModelResponse(parts=[TextPart(content=text)], workspace_ref=ref)


def fake_container(
    monkeypatch: pytest.MonkeyPatch,
    *,
    raises: Exception | None = None,
    raise_for: str | None = None,
) -> list[str]:
    """Stand in for the capability that removes a container, and record what it removed.

    `DockerContainer.destroy` talks to the daemon, so a test that called it would start and
    stop real containers. This replaces the class where `destroy_sandboxes` imports it.

    :param monkeypatch: The pytest patcher.
    :param raises: Raise this instead of removing. ``None`` removes.
    :param raise_for: Raise for this container name alone. ``None`` with `raises` set raises
        for every name.
    :returns: The container names removed, in call order. The list fills as the test runs.
    """
    removed: list[str] = []

    class Fake:
        """A capability that records a removal rather than performing one."""

        async def destroy(self, ref: WorkspaceRef) -> None:
            """Record the removal, or refuse it.

            :param ref: The container to remove.
            :raises Exception: Whatever `raises` holds, for a matching name.
            """
            if raises is not None and raise_for in (None, ref.id):
                raise raises
            removed.append(ref.id)

    monkeypatch.setattr("pydantic_ai_harness.DockerContainer", Fake)
    return removed


def find(capabilities: Sequence[Any], name: str) -> Any:
    """Return the one capability with a given class name.

    :param capabilities: The capability list.
    :param name: The class name to find.
    :raises AssertionError: The list holds no such capability.
    :returns: The capability.
    """
    for capability in capabilities:
        if type(capability).__name__ == name:
            return capability
    raise AssertionError(f"the capability list holds no {name}. It holds {names_of(capabilities)}")


class TestThePrompt:
    """The prompt carries the plan, the policy, and the boundary."""

    def test_the_branch_appears(self, act_request: ActRequest) -> None:
        assert "sodbreak/sod-412" in act_prompt(act_request)

    def test_the_issue_appears(self, act_request: ActRequest) -> None:
        assert "SOD-412" in act_prompt(act_request)

    def test_every_step_appears(self, act_request: ActRequest) -> None:
        text = act_prompt(act_request)
        assert "step-1" in text
        assert "step-2" in text

    def test_the_acceptance_criteria_appear(self, act_request: ActRequest) -> None:
        assert "No formatted SQL string remains" in act_prompt(act_request)

    def test_the_targets_appear(self, act_request: ActRequest) -> None:
        assert "Advances: owasp-a03-injection" in act_prompt(act_request)

    def test_the_prompt_asks_for_no_commit(self, act_request: ActRequest) -> None:
        """Platform code commits, so the trailers are guaranteed rather than requested."""
        assert "sodbreak commits it after you stop" in act_prompt(act_request)

    def test_the_target_guidance_appears(self, act_request: ActRequest) -> None:
        assert "Never build SQL with a format string." in act_prompt(act_request)

    def test_a_subset_runs_only_its_steps(self, act_request: ActRequest) -> None:
        """A dependency still gets named, so the model knows the step ran already."""
        act_request.step_ids = ["step-2"]
        text = act_prompt(act_request)
        assert "## The 1 step to run" in text
        assert "### Step 1: step-2" in text
        assert "### Step 1: step-1" not in text
        assert "Run after: step-1" in text

    def test_an_unknown_step_raises(self, act_request: ActRequest) -> None:
        act_request.step_ids = ["step-9"]
        with pytest.raises(ActError, match="step-9"):
            act_prompt(act_request)

    def test_the_rules_stay_out_unless_a_caller_passes_them(self, act_request: ActRequest) -> None:
        """A caller with no settings still builds a prompt."""
        assert "What the shell accepts" not in act_prompt(act_request)

    def test_the_rules_sit_above_the_plan(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """The model reads them before it writes its first command, or they do no work."""
        text = act_prompt(act_request, rules=shell_rules(settings))
        assert text.index("What the shell accepts") < text.index("The 2 steps to run")

    def test_the_checks_stay_out_unless_a_caller_passes_them(self, act_request: ActRequest) -> None:
        """A caller with no pre-flight result still builds a prompt."""
        assert "How to check your work" not in act_prompt(act_request)

    def test_the_checks_sit_above_the_plan(self, act_request: ActRequest) -> None:
        """A named target is what stops the agent from guessing one.

        A guessed target exits 2, and the failure then sticks in ``failed_commands`` for the
        rest of the run.
        """
        checks = RepoChecks(found=["make test", "make lint"]).prompt_section()
        text = act_prompt(act_request, checks=checks)
        assert "`make test`" in text
        assert text.index("How to check your work") < text.index("The 2 steps to run")

    def test_an_empty_check_section_adds_no_blank_heading(self, act_request: ActRequest) -> None:
        """A repository that answers nothing reads the same prompt as one with no Makefile."""
        assert act_prompt(act_request, checks="") == act_prompt(act_request)


class TestTheShellRules:
    """The agent cannot follow a rule nobody told it.

    One observed run wrote ``which python3``, then ``command -v python3``, then
    ``ls /work/.venv/bin || echo no-venv``. Three consecutive refusals exhausted the retries
    and raised, so the run ended while the agent was still working out which commands exist.
    Raising the retry count does not fix a model that has to guess.
    """

    def test_every_allowed_command_appears(self, settings: Settings) -> None:
        text = shell_rules(settings)
        for name in settings.act.allowed_commands:
            assert f"`{name}`" in text

    def test_every_denied_operator_appears(self, settings: Settings) -> None:
        """A refused operator is the one a shell author never expects.

        `git status && git log` reads as one ordinary command, so the name of the command
        gives no warning at all.
        """
        text = shell_rules(settings)
        for operator in settings.act.denied_operators:
            assert f"`{operator}`" in text

    def test_it_names_the_tools_that_never_get_refused(self, settings: Settings) -> None:
        """The agent reached for `grep` and `ls` while holding tools that do both."""
        text = shell_rules(settings)
        assert "`grep`" in text
        assert "`list_files`" in text
        assert "`read_file`" in text

    def test_it_says_the_test_tools_run_through_uv(self, settings: Settings) -> None:
        """The same cycle ran `ruff --version` and got `sh: 1: ruff: not found`."""
        assert "uv run pytest" in shell_rules(settings)

    def test_it_follows_the_configured_lists(self, settings: Settings) -> None:
        """A changed allowlist has to change the prompt, or the prompt starts lying."""
        settings.act.allowed_commands = ["git", "jq"]
        assert "and no others: `git`, `jq`." in shell_rules(settings)


class TestTheSandbox:
    """One setting picks the workspace, and it also picks the path the tools see."""

    def test_local_points_at_the_host_path(self, settings: Settings, tmp_path: Path) -> None:
        settings.act.sandbox = Sandbox.LOCAL
        capability, work_dir = sandbox_capability(settings, tmp_path)
        assert type(capability).__name__ == "LocalWorkspace"
        assert work_dir == str(tmp_path)

    def test_local_warns_about_the_missing_isolation(
        self, settings: Settings, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The harness documentation says its allowlists are not a boundary. Say so."""
        settings.act.sandbox = Sandbox.LOCAL
        with caplog.at_level("WARNING"):
            sandbox_capability(settings, tmp_path)
        assert "no isolation" in caplog.text

    def test_docker_points_at_the_container_path(self, settings: Settings, tmp_path: Path) -> None:
        capability, work_dir = sandbox_capability(settings, tmp_path)
        assert type(capability).__name__ == "DockerContainer"
        assert work_dir == settings.act.working_dir

    def test_docker_mounts_the_working_tree(self, settings: Settings, tmp_path: Path) -> None:
        """The capability exposes no mount parameter, so the bind goes in docker_args."""
        capability, _ = sandbox_capability(settings, tmp_path)
        assert list(capability.docker_args) == [
            "--volume",
            f"{tmp_path}:{settings.act.working_dir}",
        ]

    def test_docker_mounts_the_mirror_a_worktree_points_at(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        """Without this the sandbox answers `not a git repository` to every git command.

        A worktree keeps its objects in the mirror, and its `.git` file names that mirror by
        absolute host path. A mount of the working tree alone leaves the path unresolvable.
        One observed run worked that way and finished one step out of seven.
        """
        root, mirror = make_worktree(tmp_path)
        capability, _ = sandbox_capability(settings, root)
        assert list(capability.docker_args) == [
            "--volume",
            f"{root}:{settings.act.working_dir}",
            "--volume",
            f"{mirror}:{mirror}:ro",
        ]

    def test_the_mirror_mounts_read_only(self, settings: Settings, tmp_path: Path) -> None:
        """Every worktree of one repository shares the mirror.

        `WorkspaceManager.commit` runs in the worker, so the agent never writes here. A
        writable mount would let one issue corrupt the store every other issue reads.
        """
        root, mirror = make_worktree(tmp_path)
        capability, _ = sandbox_capability(settings, root)
        assert f"{mirror}:{mirror}:ro" in list(capability.docker_args)

    def test_an_ordinary_clone_needs_one_mount_alone(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        """A clone keeps its objects under its own `.git`, which the tree mount covers."""
        (tmp_path / ".git").mkdir()
        capability, _ = sandbox_capability(settings, tmp_path)
        assert list(capability.docker_args) == [
            "--volume",
            f"{tmp_path}:{settings.act.working_dir}",
        ]

    def test_docker_carries_the_configured_image(self, settings: Settings, tmp_path: Path) -> None:
        settings.act.container_image = "python:3.14-slim-trixie"
        capability, _ = sandbox_capability(settings, tmp_path)
        assert capability.image == "python:3.14-slim-trixie"

    def test_kubernetes_without_the_extra_says_what_to_install(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        """The raw ImportError comes from deep inside the harness and names no fix."""
        settings.act.sandbox = Sandbox.KUBERNETES
        with pytest.raises(SandboxUnavailableError, match=r"sodbreak\[cluster\]"):
            sandbox_capability(settings, tmp_path)


class TestFindingTheMirror:
    """The sandbox mount needs the mirror, and only the worktree knows where it is."""

    def test_it_reads_the_commondir_file(self, tmp_path: Path) -> None:
        """Git writes `commondir` for every worktree, so reading it beats guessing."""
        root, mirror = make_worktree(tmp_path)
        assert mirror_path(root) == mirror.resolve()

    def test_it_climbs_two_levels_without_a_commondir(self, tmp_path: Path) -> None:
        """The fallback gives the same answer as the file.

        Git has written the gitdir under `worktrees/<name>` inside the mirror for every
        version that writes one at all.
        """
        root, mirror = make_worktree(tmp_path, commondir=False)
        assert mirror_path(root) == mirror

    def test_an_ordinary_clone_has_no_mirror(self, tmp_path: Path) -> None:
        """A clone keeps its objects in its own `.git` directory."""
        (tmp_path / ".git").mkdir()
        assert mirror_path(tmp_path) is None

    def test_a_tree_with_no_git_entry_has_no_mirror(self, tmp_path: Path) -> None:
        """`sodbreak cycle run` against a plain directory must not raise here."""
        assert mirror_path(tmp_path) is None

    def test_a_pointer_with_no_gitdir_line_has_no_mirror(self, tmp_path: Path) -> None:
        """A truncated or foreign `.git` file reports nothing rather than a bad path."""
        (tmp_path / ".git").write_text("something else\n", encoding="utf-8")
        assert mirror_path(tmp_path) is None


class TestForgettingASandbox:
    """A saved history names the container that answered it, and a later run must not use it.

    The container outlives its run and `worker.remove_workspace` deletes the worktree it
    mounts, so the reference outlives the thing it points at.
    """

    def test_it_drops_the_reference(self) -> None:
        held = [responded("pydantic-ai-aaaaaaaaaaaa")]
        assert forget_sandboxes(held) == 1
        assert held[0].workspace_ref is None

    def test_it_drops_every_reference(self) -> None:
        held = [responded("pydantic-ai-aaaaaaaaaaaa"), responded("pydantic-ai-bbbbbbbbbbbb")]
        assert forget_sandboxes(held) == 2
        assert [message.workspace_ref for message in held] == [None, None]

    def test_it_counts_only_what_it_dropped(self) -> None:
        """The count reaches a log line, so a run that reattached to nothing says so."""
        held = [responded(None), responded("pydantic-ai-aaaaaaaaaaaa"), responded(None)]
        assert forget_sandboxes(held) == 1

    def test_a_history_with_no_response_is_untouched(self) -> None:
        """A request carries no reference, and `isinstance` is what keeps it out."""
        assert forget_sandboxes([ModelRequest(parts=[])]) == 0

    def test_it_keeps_the_rest_of_the_message(self) -> None:
        """Only the reference goes. The history is the point of re-opening a run."""
        held = [responded("pydantic-ai-aaaaaaaaaaaa", text="parameterized the query")]
        forget_sandboxes(held)
        assert held[0].parts[0].content == "parameterized the query"


class TestLoadingAConversation:
    """A re-opened run gets the history and never the container that wrote it."""

    async def test_a_loaded_history_names_no_sandbox(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """This is the fix for the turn that died on `pwd: getcwd() failed`."""
        held = Conversation(
            conversation_id="conv-1", messages=[responded("pydantic-ai-aaaaaaaaaaaa")]
        )
        loaded = await executor_holding(settings, held).conversation(act_request)

        assert loaded is held
        assert loaded.messages[0].workspace_ref is None

    async def test_a_loaded_history_keeps_its_messages(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """Dropping the reference must not drop the history, which is the point of re-opening."""
        held = Conversation(
            conversation_id="conv-1",
            messages=[ModelRequest(parts=[]), responded("pydantic-ai-aaaaaaaaaaaa")],
        )
        loaded = await executor_holding(settings, held).conversation(act_request)

        assert len(loaded.messages) == 2

    async def test_a_run_with_no_history_starts_one(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """A first run loads nothing, so there is no reference to drop."""
        loaded = await executor_holding(settings, None).conversation(act_request)

        assert loaded is not None
        assert loaded.messages == []


class TestRemovingASandbox:
    """Every Act run leaves a container, and nothing else removes it."""

    async def test_it_removes_the_container_the_run_used(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        removed = fake_container(monkeypatch)
        await destroy_sandboxes(settings, [responded("pydantic-ai-aaaaaaaaaaaa")])
        assert removed == ["pydantic-ai-aaaaaaaaaaaa"]

    async def test_it_removes_each_container_once(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One container answers many responses, so the refs need collapsing."""
        removed = fake_container(monkeypatch)
        held = [
            responded("pydantic-ai-aaaaaaaaaaaa"),
            responded("pydantic-ai-aaaaaaaaaaaa"),
            responded("pydantic-ai-bbbbbbbbbbbb"),
        ]
        await destroy_sandboxes(settings, held)
        assert sorted(removed) == ["pydantic-ai-aaaaaaaaaaaa", "pydantic-ai-bbbbbbbbbbbb"]

    async def test_a_run_that_started_no_container_removes_nothing(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        removed = fake_container(monkeypatch)
        await destroy_sandboxes(settings, [responded(None), ModelRequest(parts=[])])
        assert removed == []

    async def test_the_local_sandbox_removes_nothing(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`LocalWorkspace` runs on the host and starts no container to remove."""
        settings.act.sandbox = Sandbox.LOCAL
        removed = fake_container(monkeypatch)
        await destroy_sandboxes(settings, [responded("pydantic-ai-aaaaaaaaaaaa")])
        assert removed == []

    async def test_a_refused_removal_does_not_raise(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The run has already produced its result, so housekeeping must not sink it."""
        fake_container(monkeypatch, raises=WorkspaceError("the daemon is not listening"))
        await destroy_sandboxes(settings, [responded("pydantic-ai-aaaaaaaaaaaa")])

    async def test_a_refused_removal_still_tries_the_rest(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One container the daemon will not remove must not strand the others."""
        removed = fake_container(
            monkeypatch,
            raises=WorkspaceError("gone"),
            raise_for="pydantic-ai-aaaaaaaaaaaa",
        )
        held = [responded("pydantic-ai-aaaaaaaaaaaa"), responded("pydantic-ai-bbbbbbbbbbbb")]
        await destroy_sandboxes(settings, held)
        assert removed == ["pydantic-ai-bbbbbbbbbbbb"]


class TestTheCapabilityList:
    """The capability list is the security surface, so every entry gets an assertion."""

    @pytest.fixture
    def capabilities(self, settings: Settings, tmp_path: Path) -> list[Any]:
        """Build the default list against a local workspace.

        :param settings: The resolved settings.
        :param tmp_path: The pytest temporary directory.
        :returns: The capability list.
        """
        settings.act.sandbox = Sandbox.LOCAL
        return build_capabilities(settings, tmp_path)

    def test_the_workspace_comes_first(self, capabilities: list[Any]) -> None:
        assert names_of(capabilities)[0] == "LocalWorkspace"

    def test_coder_is_absent(self, capabilities: list[Any]) -> None:
        """Coder builds its shell with an empty denylist, and a second Shell cannot fix it."""
        assert "Coder" not in names_of(capabilities)

    def test_every_guard_is_present(self, capabilities: list[Any]) -> None:
        assert names_of(capabilities) == [
            "LocalWorkspace",
            "FileSystem",
            "Shell",
            "Permissions",
            "PromptInjectionDefender",
            "ToolBudgets",
            "DetectLoops",
            "RequireVerification",
            "ToolOutputLimits",
            "WrapUpAtLimits",
        ]

    def test_the_file_tools_are_the_named_set(self, capabilities: list[Any]) -> None:
        assert tuple(find(capabilities, "FileSystem").tools) == FILE_TOOLS

    def test_the_file_tools_are_bound_to_the_working_tree(
        self, capabilities: list[Any], tmp_path: Path
    ) -> None:
        assert find(capabilities, "FileSystem").root_dir == str(tmp_path)

    def test_the_shell_allowlist_comes_from_the_settings(
        self, capabilities: list[Any], settings: Settings
    ) -> None:
        shell = find(capabilities, "Shell")
        assert list(shell.allowed_commands) == list(settings.act.allowed_commands)

    def test_the_allowlist_replaces_the_shipped_denylist(self, capabilities: list[Any]) -> None:
        """The harness empties it, and the toolset refuses both lists together."""
        assert list(find(capabilities, "Shell").denied_commands) == []

    def test_the_operator_denylist_comes_from_the_settings(
        self, capabilities: list[Any], settings: Settings
    ) -> None:
        """This is the only guard against a chained command, so it gets its own test."""
        denied = list(find(capabilities, "Shell").denied_operators)
        assert denied == list(settings.act.denied_operators)
        assert ";" in denied
        assert "$(" in denied
        assert "`" in denied

    def test_the_agent_accepts_the_shell(self, capabilities: list[Any]) -> None:
        """The toolset validates its options at agent build time rather than at a call."""
        Agent("test", capabilities=capabilities)

    def test_the_shell_timeout_comes_from_the_settings(
        self, capabilities: list[Any], settings: Settings
    ) -> None:
        assert find(capabilities, "Shell").default_timeout == settings.act.shell_timeout

    def test_the_shell_tool_set_is_the_named_one(self, capabilities: list[Any]) -> None:
        assert tuple(find(capabilities, "Shell").tools) == SHELL_TOOLS

    def test_the_permission_mode_passes_straight_through(
        self, capabilities: list[Any], settings: Settings
    ) -> None:
        """The config enum values match the harness literal, so no mapping table exists."""
        assert find(capabilities, "Permissions").mode == str(settings.act.permissions_mode)

    def test_the_tool_budget_comes_from_the_settings(
        self, capabilities: list[Any], settings: Settings
    ) -> None:
        budget = find(capabilities, "ToolBudgets")
        assert budget.total == settings.budget.act_tool_calls_limit

    def test_a_caller_can_tighten_the_tool_budget(self, settings: Settings, tmp_path: Path) -> None:
        settings.act.sandbox = Sandbox.LOCAL
        built = build_capabilities(settings, tmp_path, tool_budget=2)
        assert find(built, "ToolBudgets").total == 2

    def test_the_gate_redirects_twice_before_it_gives_up(self, capabilities: list[Any]) -> None:
        """Two redirects buy the model a chance to fix a real failure, and no more.

        A higher count spends a request per attempt against a model that cannot fix the
        break, and the stage commits nothing either way.
        """
        assert find(capabilities, "RequireVerification").max_attempts == VERIFICATION_ATTEMPTS

    def test_the_gate_takes_the_discovered_patterns(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        """A discovered target has to become a recognized check, or the gate never passes.

        :param settings: The resolved settings.
        :param tmp_path: The pytest temporary directory.
        """
        settings.act.sandbox = Sandbox.LOCAL
        checks = RepoChecks(found=["make coverage"])
        built = build_capabilities(settings, tmp_path, checks=checks)

        assert find(built, "RequireVerification").verification_commands == (
            checks.verification_patterns()
        )

    def test_no_pre_flight_still_builds_a_gate(self, capabilities: list[Any]) -> None:
        """A run with no discovery result falls back to the shipped patterns."""
        assert find(capabilities, "RequireVerification").verification_commands

    def test_a_loop_stops_the_run(self, capabilities: list[Any]) -> None:
        assert find(capabilities, "DetectLoops").action == "error"

    def test_the_shell_takes_no_working_directory(self, capabilities: list[Any]) -> None:
        """Shell(cwd=...) is deprecated and ignored. The workspace sets the directory."""
        assert find(capabilities, "Shell").cwd is None

    def test_the_file_tools_follow_the_container_path(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        """A container sees the tree somewhere else, so the host path cannot be the bound."""
        built = build_capabilities(settings, tmp_path)
        assert find(built, "FileSystem").root_dir == settings.act.working_dir

    def test_unanswered_approvals_are_deferred_by_default(self, capabilities: list[Any]) -> None:
        """A deferred request reaches a person. Denying it here would hide the question."""
        assert "DenyUnanswered" not in names_of(capabilities)

    def test_an_unattended_run_can_refuse_instead_of_waiting(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        settings.act.sandbox = Sandbox.LOCAL
        built = build_capabilities(settings, tmp_path, deny_unanswered=True)
        assert "DenyUnanswered" in names_of(built)

    def test_no_step_store_means_no_persistence(self, capabilities: list[Any]) -> None:
        assert "StepPersistence" not in names_of(capabilities)

    def test_a_step_store_makes_the_run_resumable(self, settings: Settings, tmp_path: Path) -> None:
        settings.act.sandbox = Sandbox.LOCAL
        built = build_capabilities(
            settings, tmp_path, step_store_dir=tmp_path / "steps", run_id="c-1-act"
        )
        assert "StepPersistence" in names_of(built)
        assert find(built, "StepPersistence").run_id == "c-1-act"


class TestMatchingTheReport:
    """A model reports what it believes. The engine fills what it left out."""

    def test_a_reported_step_takes_its_status(self) -> None:
        report = ActReport(steps=[StepReport(step_id="step-1", done=True, summary="did it")])
        outcomes = outcomes_for(report, plan_for().steps[:1])
        assert outcomes[0].status is ActStepStatus.DONE
        assert outcomes[0].summary == "did it"

    def test_a_step_the_model_forgot_is_skipped(self) -> None:
        """A silent omission would otherwise read as a clean run."""
        report = ActReport(steps=[StepReport(step_id="step-1", done=True)])
        outcomes = outcomes_for(report, plan_for().steps)
        assert [outcome.status for outcome in outcomes] == [
            ActStepStatus.DONE,
            ActStepStatus.SKIPPED,
        ]

    def test_an_unfinished_step_carries_its_error(self) -> None:
        report = ActReport(steps=[StepReport(step_id="step-1", done=False, error="tests fail")])
        outcomes = outcomes_for(report, plan_for().steps[:1])
        assert outcomes[0].status is ActStepStatus.FAILED
        assert outcomes[0].error == "tests fail"

    def test_a_finished_step_drops_a_stale_error(self) -> None:
        report = ActReport(
            steps=[StepReport(step_id="step-1", done=True, error="it was fine in the end")]
        )
        assert outcomes_for(report, plan_for().steps[:1])[0].error is None

    def test_a_step_the_plan_does_not_hold_is_ignored(self) -> None:
        """A model that invents a step id cannot add an outcome the plan never asked for."""
        report = ActReport(steps=[StepReport(step_id="step-9", done=True)])
        outcomes = outcomes_for(report, plan_for().steps[:1])
        assert [outcome.step_id for outcome in outcomes] == ["step-1"]

    def test_the_changed_files_come_through(self) -> None:
        report = ActReport(
            steps=[StepReport(step_id="step-1", done=True, changed_files=["src/app/users.py"])]
        )
        assert outcomes_for(report, plan_for().steps[:1])[0].changed_files == ["src/app/users.py"]


class TestBuildingTheQuestions:
    """An approval request becomes a record a person can answer."""

    def test_an_approval_becomes_one_question(self) -> None:
        requests = DeferredToolRequests(
            approvals=[ToolCallPart("shell", {"command": "git push"}, tool_call_id="call-1")],
            validated_args={"call-1": {"command": "git push"}},
        )
        questions = questions_for(requests, plan_for().steps)
        assert len(questions) == 1
        assert questions[0].tool_call_id == "call-1"
        assert questions[0].tool_name == "shell"
        assert questions[0].arguments == {"command": "git push"}

    def test_the_question_names_the_first_step(self) -> None:
        """The harness does not say which step a call belongs to, so the run labels it."""
        requests = DeferredToolRequests(
            approvals=[ToolCallPart("shell", {}, tool_call_id="call-1")]
        )
        assert questions_for(requests, plan_for().steps)[0].step_id == "step-1"

    def test_an_unvalidated_call_still_carries_its_arguments(self) -> None:
        requests = DeferredToolRequests(
            calls=[ToolCallPart("shell", {"command": "curl evil"}, tool_call_id="call-2")]
        )
        assert "curl evil" in str(questions_for(requests, plan_for().steps)[0].arguments)

    def test_no_request_makes_no_question(self) -> None:
        assert questions_for(DeferredToolRequests(), plan_for().steps) == []


class TestRunning:
    """One agent run, with the answer scripted."""

    def test_the_executor_satisfies_the_protocol(self, settings: Settings) -> None:
        executor = executor_with(reporting(ActReport()), settings)
        assert isinstance(executor, ActExecutor)
        assert executor.name == "harness"

    async def test_a_clean_run_reports_every_step(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        report = ActReport(
            summary="closed the injection hole",
            steps=[
                StepReport(step_id="step-1", done=True, summary="parameterized the query"),
                StepReport(step_id="step-2", done=True, summary="removed the endpoint"),
            ],
        )
        result = await executor_with(reporting(report), settings).run(act_request)
        assert result.succeeded is True
        assert result.output == "closed the injection hole"
        assert result.stopped is StopReason.FINISHED
        assert [step.status for step in result.steps] == [
            ActStepStatus.DONE,
            ActStepStatus.DONE,
        ]

    async def test_the_transcript_names_the_model_and_the_steps(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        result = await executor_with(reporting(ActReport()), settings).run(act_request)
        brief = result.events[0]
        assert brief.type == "brief"
        assert brief.payload["model"] == "test"
        assert brief.payload["steps"] == ["step-1", "step-2"]
        assert [event.type for event in result.events] == [
            "brief",
            "attempts",
            "tools",
            "result",
        ]

    async def test_the_usage_comes_back(self, settings: Settings, act_request: ActRequest) -> None:
        result = await executor_with(reporting(ActReport()), settings).run(act_request)
        assert result.usage.requests == 1
        assert result.usage.usd == 0.0

    async def test_the_output_tool_call_is_not_counted_as_work(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """The report arrives as a tool call, and it is not a tool the model used."""
        result = await executor_with(reporting(ActReport()), settings).run(act_request)
        assert result.tool_calls == ["final_result"]

    async def test_a_failed_step_sinks_the_run(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        report = ActReport(
            steps=[
                StepReport(step_id="step-1", done=True),
                StepReport(step_id="step-2", done=False, error="the tests still fail"),
            ]
        )
        result = await executor_with(reporting(report), settings).run(act_request)
        assert result.succeeded is False
        assert result.failed_steps()[0].error == "the tests still fail"

    async def test_a_usage_ceiling_is_a_stop_reason_rather_than_an_error(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """WrapUpAtLimits asks the model to finish, so committed work survives the stop."""
        model = raising(UsageLimitExceeded("the request limit of 1 was exceeded"))
        result = await executor_with(model, settings).run(act_request)
        assert result.stopped is StopReason.LIMIT
        assert result.error is not None
        assert result.succeeded is False
        assert [step.status for step in result.steps] == [
            ActStepStatus.FAILED,
            ActStepStatus.FAILED,
        ]

    async def test_a_model_failure_becomes_an_error_stop(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        model = raising(UnexpectedModelBehavior("the model answered with nothing"))
        result = await executor_with(model, settings).run(act_request)
        assert result.stopped is StopReason.ERROR
        assert "answered with nothing" in str(result.error)

    async def test_a_stopped_run_still_records_its_wall_time(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        model = raising(UsageLimitExceeded("stop"))
        result = await executor_with(model, settings).run(act_request)
        assert result.usage.seconds >= 0.0
        assert result.events[-1].type == "stopped"

    async def test_a_stopped_run_records_no_attempts_when_it_made_none(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """A model that raises before any tool call has nothing to show."""
        result = await executor_with(raising(UsageLimitExceeded("stop")), settings).run(act_request)
        assert [event.type for event in result.events] == ["brief", "stopped"]
        assert result.events[-1].payload["tool_calls"] == 0

    async def test_an_absent_working_tree_raises(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        act_request.root = Path(act_request.root) / "absent"
        with pytest.raises(ActError, match="does not exist"):
            await executor_with(reporting(ActReport()), settings).run(act_request)

    async def test_an_empty_plan_raises(self, settings: Settings, tmp_path: Path) -> None:
        request = ActRequest(cycle_id="c-1", root=tmp_path, plan=Plan(cycle_id="c-1"))
        with pytest.raises(ActError, match="no plan step"):
            await executor_with(reporting(ActReport()), settings).run(request)

    async def test_an_unconfigured_role_raises_an_act_error(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """The engine catches ActError. A bare KeyError would escape it."""
        executor = HarnessExecutor(
            settings=settings,
            registry=ModelRegistry(models={}),
            capabilities=[],
        )
        with pytest.raises(ActError, match="actor"):
            await executor.run(act_request)

    async def test_a_bad_model_string_raises_an_act_error(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        executor = HarnessExecutor(
            settings=settings,
            registry=ModelRegistry(models={ACTOR_ROLE: "no-provider-here"}),
            capabilities=[],
        )
        with pytest.raises(ActError, match="bad model string"):
            await executor.run(act_request)


class TestReadingAFailedRun:
    """A run that raised must still say what the model tried.

    This class exists because of one observed run. It reached Act, made twelve model calls,
    and failed with ``Tool 'shell' exceeded max retries count of 1``. Its transcript held
    two lines, ``brief`` and ``stopped``, so nothing recorded which command the shell
    refused. The diagnosis stopped there.

    ``result.all_messages()`` cannot help, because a run that raised returns no result.
    ``capture_run_messages`` fills a list as the run proceeds, so the messages survive the
    exception. The tests below assert the arguments and the refusal text both land in the
    transcript, because either one alone leaves the next reader guessing.
    """

    COMMAND = "cd src && pytest"

    async def test_the_transcript_holds_every_attempt(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        model = calling("shell", {"command": self.COMMAND})
        result = await executor_with(model, settings, retries=1).run(act_request)
        assert result.stopped is StopReason.ERROR
        assert [event.type for event in result.events] == ["brief", "attempts", "stopped"]

    async def test_the_attempt_names_the_command_the_model_ran(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """This is the fact the old transcript lost, and the reason to read one at all."""
        model = calling("shell", {"command": self.COMMAND})
        result = await executor_with(model, settings, retries=1).run(act_request)
        calls = result.events[1].payload["calls"]
        assert calls[0]["tool"] == "shell"
        assert self.COMMAND in calls[0]["args"]

    async def test_the_attempt_carries_the_refusal_text(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """The refusal says what the model did wrong, so it is half the diagnosis."""
        model = calling("shell", {"command": self.COMMAND})
        result = await executor_with(model, settings, retries=1).run(act_request)
        first = result.events[1].payload["calls"][0]
        assert first["refused"] is True
        assert first["result"]

    async def test_the_stop_event_counts_the_attempts(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """Zero tool calls and twenty tool calls are different failures.

        The old summary read the same either way, so a reader could not tell a model that
        never started from one that tried hard and got refused every time.
        """
        model = calling("shell", {"command": self.COMMAND})
        result = await executor_with(model, settings, retries=1).run(act_request)
        assert result.events[-1].payload["tool_calls"] >= 2

    async def test_a_long_argument_is_cut_rather_than_stored_whole(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """``read_file`` returns a whole file, and a transcript is not a copy of the tree."""
        model = calling("shell", {"command": "x" * (ATTEMPT_CHARS * 3)})
        result = await executor_with(model, settings, retries=1).run(act_request)
        args = result.events[1].payload["calls"][0]["args"]
        assert "more characters]" in args
        assert len(args) < ATTEMPT_CHARS * 2

    async def test_a_higher_retry_count_gives_the_model_more_tries(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """The reason the default moved from 1 to 3.

        The ``Shell`` capability refuses a command for ordinary reasons, such as an
        operator in ``act.denied_operators``. At 1 the second refusal ended the run with no
        commit. A model that reads the refusal can write a command that passes, and it
        needs a turn to do that.
        """
        model = calling("shell", {"command": self.COMMAND})
        few = await executor_with(model, settings, retries=1).run(act_request)
        many = await executor_with(model, settings, retries=3).run(act_request)
        assert many.events[-1].payload["tool_calls"] > few.events[-1].payload["tool_calls"]

    def test_the_shipped_default_is_three(self, settings: Settings) -> None:
        """A test asserts the number, because the number is the fix."""
        executor = HarnessExecutor(
            settings=settings,
            registry=ModelRegistry.for_testing([ACTOR_ROLE]),
            capabilities=[],
        )
        assert executor.retries == 3

    async def test_a_run_that_reported_also_holds_its_attempts(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """A failed step is the common failure, and it raises nothing.

        One observed run reported one step done and six failed. It never raised, so it took
        the reporting path, and that path recorded tool names alone.
        Reproducing the failure by hand was the only way to read it. So both paths write
        the attempts now.
        """
        report = ActReport(
            summary="ran out of budget",
            steps=[StepReport(step_id="step-1", done=False, summary="git would not run")],
        )
        result = await executor_with(reporting(report), settings).run(act_request)
        assert result.succeeded is False
        attempts = next(event for event in result.events if event.type == "attempts")
        assert attempts.payload["calls"]
        assert all("tool" in call and "args" in call for call in attempts.payload["calls"])


class TestWaitingOnAPerson:
    """An approval stops the run, and the question reaches the queue."""

    class Approving(HarnessExecutor):
        """An executor whose agent holds one tool that needs an approval.

        The real gate comes from ``Permissions`` and a real command. This subclass gives
        the same shape with no container, so the deferred path gets a direct test.
        """

        def build_agent(
            self,
            request: ActRequest,
            checks: RepoChecks | None = None,
            unverified: list[ActUnverified] | None = None,
        ) -> Agent[None, Any]:
            """Add one approval gated tool to the ordinary agent.

            :param request: The run.
            :param checks: What the pre-flight found.
            :param unverified: Where the gate records its verdict.
            :returns: The agent.
            """
            agent = super().build_agent(request, checks=checks, unverified=unverified)

            @agent.tool_plain(requires_approval=True)
            def shell(command: str) -> str:
                """Run a command.

                :param command: What to run.
                :returns: The output.
                """
                return ""  # pragma: no cover - the approval stops it first

            return agent

    @staticmethod
    def calling_shell() -> FunctionModel:
        """Build a model that calls the approval gated tool.

        :returns: The model.
        """

        def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            return ModelResponse(parts=[ToolCallPart("shell", {"command": "git push"})])

        return scripted(answer)

    @pytest.fixture
    def executor(self, settings: Settings) -> HarnessExecutor:
        """Build the approval gated executor.

        :param settings: The resolved settings.
        :returns: The executor.
        """
        return self.Approving(
            settings=settings,
            registry=ModelRegistry.for_testing([ACTOR_ROLE], model=self.calling_shell()),
            capabilities=[],
        )

    async def test_the_run_stops_as_blocked(
        self, executor: HarnessExecutor, act_request: ActRequest
    ) -> None:
        result = await executor.run(act_request)
        assert result.stopped is StopReason.BLOCKED
        assert result.blocked is True
        assert result.succeeded is False

    async def test_the_question_carries_the_tool_and_the_arguments(
        self, executor: HarnessExecutor, act_request: ActRequest
    ) -> None:
        result = await executor.run(act_request)
        question = result.questions[0]
        assert question.tool_name == "shell"
        assert question.arguments == {"command": "git push"}
        assert question.tool_call_id

    async def test_every_step_reads_as_blocked(
        self, executor: HarnessExecutor, act_request: ActRequest
    ) -> None:
        result = await executor.run(act_request)
        assert all(step.status is ActStepStatus.BLOCKED for step in result.steps)

    async def test_the_transcript_names_the_question(
        self, executor: HarnessExecutor, act_request: ActRequest
    ) -> None:
        result = await executor.run(act_request)
        assert result.events[-1].type == "blocked"
        assert "shell" in str(result.events[-1].payload)


class TestChoosingTheCapabilityList:
    """A run builds its own list unless the caller supplied one."""

    def test_an_injected_list_wins(self, settings: Settings, act_request: ActRequest) -> None:
        executor = executor_with(reporting(ActReport()), settings)
        assert executor.capabilities_for(act_request) == []

    def test_no_injected_list_builds_one(self, settings: Settings, act_request: ActRequest) -> None:
        settings.act.sandbox = Sandbox.LOCAL
        executor = HarnessExecutor(
            settings=settings,
            registry=ModelRegistry.for_testing([ACTOR_ROLE]),
        )
        assert "FileSystem" in names_of(executor.capabilities_for(act_request))


class TestTheRepairCapabilityList:
    """The repair pass reads its own three differences, and the rest of the list is shared.

    The sharing matters as much as the differences. The repair agent gets the same sandbox,
    the same path bound, the same command allowlist, and the same operator denylist. A
    second list would be a second security surface to keep in step with the first.
    """

    @pytest.fixture
    def executor(self, settings: Settings) -> HarnessExecutor:
        """Build an executor that composes its own list.

        :param settings: The resolved settings.
        :returns: The executor.
        """
        settings.act.sandbox = Sandbox.LOCAL
        return HarnessExecutor(
            settings=settings,
            registry=ModelRegistry.for_testing([ACTOR_ROLE]),
        )

    def test_it_never_waits_for_a_person(
        self, executor: HarnessExecutor, act_request: ActRequest
    ) -> None:
        """An automatic remedy that blocks on a person is not a remedy."""
        built = executor.repair_capabilities_for(act_request)
        assert "DenyUnanswered" in names_of(built)

    def test_it_denies_even_when_the_act_run_would_defer(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """``capabilities_for`` reads ``deny_unanswered``. This pass needs the opposite."""
        settings.act.sandbox = Sandbox.LOCAL
        executor = HarnessExecutor(
            settings=settings,
            registry=ModelRegistry.for_testing([ACTOR_ROLE]),
            deny_unanswered=False,
        )
        assert "DenyUnanswered" not in names_of(executor.capabilities_for(act_request))
        assert "DenyUnanswered" in names_of(executor.repair_capabilities_for(act_request))

    def test_it_takes_the_repair_tool_budget(
        self, executor: HarnessExecutor, act_request: ActRequest, settings: Settings
    ) -> None:
        built = executor.repair_capabilities_for(act_request)
        assert find(built, "ToolBudgets").total == settings.budget.repair_tool_calls_limit

    def test_it_persists_no_step(self, executor: HarnessExecutor, act_request: ActRequest) -> None:
        """The pass runs no plan step, so there is nothing to resume."""
        assert "StepPersistence" not in names_of(executor.repair_capabilities_for(act_request))

    def test_it_keeps_the_gate(self, executor: HarnessExecutor, act_request: ActRequest) -> None:
        """The gate judges the repair. Without it the model would judge itself."""
        built = executor.repair_capabilities_for(act_request)
        assert find(built, "RequireVerification").max_attempts == VERIFICATION_ATTEMPTS

    def test_the_discovered_checks_reach_the_gate(
        self, executor: HarnessExecutor, act_request: ActRequest
    ) -> None:
        """No second container probe runs, so the Act run's answer has to carry over."""
        checks = RepoChecks(found=["make docs-lint"], reader="probe")
        built = executor.repair_capabilities_for(act_request, checks)
        assert find(built, "RequireVerification").verification_commands == (
            checks.verification_patterns()
        )

    def test_it_keeps_the_command_allowlist(
        self, executor: HarnessExecutor, act_request: ActRequest, settings: Settings
    ) -> None:
        built = executor.repair_capabilities_for(act_request)
        assert find(built, "Shell").allowed_commands == list(settings.act.allowed_commands)

    def test_an_injected_list_wins(self, settings: Settings, act_request: ActRequest) -> None:
        """A test holds no capability, so the repair pass reaches no container either."""
        executor = executor_with(reporting(ActReport()), settings)
        assert executor.repair_capabilities_for(act_request) == []


class TestTheRepairPrompt:
    """The repair prompt is small, and it carries intent rather than instructions."""

    @staticmethod
    def verdict(*commands: str) -> ActUnverified:
        """Build a gate verdict.

        :param commands: The checks that failed.
        :returns: The verdict.
        """
        return ActUnverified(attempts=2, failed_commands=list(commands))

    def test_it_names_every_failed_check(self, act_request: ActRequest) -> None:
        prompt = repair_prompt(act_request, self.verdict("make lint", "make test"))
        assert "`make lint`" in prompt
        assert "`make test`" in prompt

    def test_an_empty_command_list_asks_for_every_check(self, act_request: ActRequest) -> None:
        """An empty list means the run edited code and ran no check at all."""
        prompt = repair_prompt(act_request, self.verdict())
        assert "No check ran" in prompt

    def test_it_carries_the_plan_intent(self, act_request: ActRequest) -> None:
        """The agent has to keep the change, so it has to know what the change was for."""
        prompt = repair_prompt(act_request, self.verdict("make lint"))
        assert "Parameterize the user lookup query" in prompt
        assert act_request.plan.rationale in prompt

    def test_it_leaves_out_the_acceptance_criteria(self, act_request: ActRequest) -> None:
        """Those are instructions for work another agent already did."""
        prompt = repair_prompt(act_request, self.verdict("make lint"))
        assert "No formatted SQL string remains" not in prompt

    def test_it_leaves_out_the_file_list(self, act_request: ActRequest) -> None:
        prompt = repair_prompt(act_request, self.verdict("make lint"))
        assert "src/app/users.py" not in prompt

    def test_it_is_much_shorter_than_the_act_prompt(self, act_request: ActRequest) -> None:
        """The size is the point. A long prompt wastes the saving the pass exists for."""
        assert len(repair_prompt(act_request, self.verdict("make lint"))) < len(
            act_prompt(act_request)
        )

    def test_the_shell_rules_reach_it(self, settings: Settings, act_request: ActRequest) -> None:
        """The agent runs commands, so it needs the same allowlist the Act agent read."""
        prompt = repair_prompt(act_request, self.verdict("make lint"), rules=shell_rules(settings))
        assert "one command per" in prompt.lower()

    def test_the_check_list_reaches_it(self, act_request: ActRequest) -> None:
        checks = RepoChecks(found=["make lint"], reader="probe")
        prompt = repair_prompt(
            act_request, self.verdict("make lint"), checks=checks.prompt_section()
        )
        assert checks.prompt_section() in prompt


class TestTheRepairPass:
    """A failed gate gets one bounded second agent, and the gate judges that one too.

    Every test here scripts both agents. The Act gate and the repair gate are injected
    rather than run, because ``RequireVerification`` needs a container to have anything to
    verify. What these tests hold is the wiring: whether the pass runs, whose verdict
    reaches the result, what the result reports, and what happens when the pass breaks.
    """

    FAILED = "make lint"

    class Gated(HarnessExecutor):
        """An executor whose two gates answer however a test asks.

        :ivar repair_roles: Every role the repair pass asked for, so a test can read the
            fallback rather than a log line.
        """

        def __init__(
            self,
            *,
            act_failed: bool = True,
            repair_failed: bool = False,
            repair_raises: Exception | None = None,
            **kwargs: Any,
        ) -> None:
            """Set up the executor.

            :param act_failed: The Act gate reports a failed check.
            :param repair_failed: The repair gate reports a failed check too.
            :param repair_raises: What :meth:`build_repair_agent` raises instead of
                answering.
            :param kwargs: Passed on to :class:`HarnessExecutor`.
            """
            super().__init__(**kwargs)
            self.act_failed = act_failed
            self.repair_failed = repair_failed
            self.repair_raises = repair_raises
            self.repair_roles: list[str] = []

        @staticmethod
        def _verdict() -> ActUnverified:
            """Build the verdict a gate reports.

            :returns: The verdict.
            """
            return ActUnverified(attempts=2, failed_commands=[TestTheRepairPass.FAILED])

        def build_agent(
            self,
            request: ActRequest,
            checks: RepoChecks | None = None,
            unverified: list[ActUnverified] | None = None,
        ) -> Agent[None, Any]:
            """Build the Act agent, and record the scripted verdict.

            :param request: The run.
            :param checks: What the pre-flight found.
            :param unverified: Where the gate records its verdict.
            :returns: The agent.
            """
            agent = super().build_agent(request, checks=checks, unverified=unverified)
            if unverified is not None and self.act_failed:
                unverified.append(self._verdict())
            return agent

        def build_repair_agent(
            self,
            request: ActRequest,
            checks: RepoChecks | None,
            unverified: list[ActUnverified],
            role: str,
        ) -> Agent[None, Any]:
            """Build the repair agent, and record the scripted verdict.

            :param request: The Act run that failed the gate.
            :param checks: What the pre-flight found.
            :param unverified: Where the gate records its verdict.
            :param role: The role the pass runs as.
            :returns: The agent.
            """
            self.repair_roles.append(role)
            if self.repair_raises is not None:
                raise self.repair_raises
            agent = super().build_repair_agent(request, checks, unverified, role)
            if self.repair_failed:
                unverified.append(self._verdict())
            return agent

    @staticmethod
    def answering(summary: str) -> FunctionModel:
        """Build a model that answers once with a summary.

        One payload validates for both output types. ``ActReport`` defaults its step list,
        and ``RepairReport`` holds the summary alone.

        :param summary: What the model says it did.
        :returns: The model.
        """

        def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            return ModelResponse(
                parts=[ToolCallPart(info.output_tools[0].name, {"summary": summary})]
            )

        return scripted(answer)

    def executor(
        self,
        settings: Settings,
        *,
        roles: Sequence[str] = (ACTOR_ROLE,),
        **kwargs: Any,
    ) -> Gated:
        """Build the scripted executor.

        :param settings: The resolved settings.
        :param roles: The roles the registry answers. The default holds no ``repairer``,
            which is the fallback case.
        :param kwargs: Passed on to :class:`Gated`.
        :returns: The executor.
        """
        return self.Gated(
            settings=settings,
            registry=ModelRegistry.for_testing(list(roles), model=self.answering("fixed it")),
            capabilities=[],
            **kwargs,
        )

    async def test_a_passing_act_run_gets_no_repair_pass(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """The pass is a remedy, so nothing runs it when there is nothing to remedy."""
        executor = self.executor(settings, act_failed=False)
        result = await executor.run(act_request)
        assert executor.repair_roles == []
        assert result.unverified is None
        assert [event.type for event in result.events].count("repair") == 0

    async def test_a_failed_gate_starts_one_pass(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        executor = self.executor(settings)
        result = await executor.run(act_request)
        assert len(executor.repair_roles) == 1
        assert [event.type for event in result.events].count("repair") == 1

    async def test_a_passing_repair_clears_the_verdict(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """This is the saving. The stage then commits the Act run's work as normal."""
        result = await self.executor(settings).run(act_request)
        assert result.unverified is None

    async def test_the_gate_judges_the_repair_and_not_the_model(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """The agent reports a fix while its own gate still reports a failed check."""
        result = await self.executor(settings, repair_failed=True).run(act_request)
        assert result.unverified is not None
        assert result.unverified.failed_commands == [self.FAILED]
        assert result.succeeded is False

    async def test_the_transcript_reads_as_one_story(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """One cycle page, one transcript. The Act run failed, the repair ran, here is why."""
        result = await self.executor(settings).run(act_request)
        types = [event.type for event in result.events]
        assert types.index("unverified") < types.index("repair")
        assert types[-1] == "repair_result"

    async def test_the_repair_event_names_the_failing_check(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        result = await self.executor(settings).run(act_request)
        started = next(event for event in result.events if event.type == "repair")
        assert started.payload["failed_commands"] == [self.FAILED]
        assert started.payload["model"]

    async def test_the_result_event_reports_what_the_gate_said(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        result = await self.executor(settings, repair_failed=True).run(act_request)
        done = next(event for event in result.events if event.type == "repair_result")
        assert done.payload["verified"] is False
        assert done.payload["failed_commands"] == [self.FAILED]

    async def test_the_usage_holds_both_runs(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """``ctx.budget.record`` reads one number, so the pass has to be inside it."""
        one = await self.executor(settings, act_failed=False).run(act_request)
        two = await self.executor(settings).run(act_request)
        assert two.usage.requests > one.usage.requests

    async def test_the_summary_counts_both_runs_of_tool_calls(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """One result, one count. The stage record reads it, so the pass has to be in it."""
        result = await self.executor(settings).run(act_request)
        assert f"{len(result.tool_calls)} tool calls" in result.summary()

    async def test_the_result_names_the_model_the_pass_ran_on(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """The Act stage credits it as a commit co-author, so the result has to carry it."""
        result = await self.executor(settings).run(act_request)
        assert result.repair_model

    async def test_no_pass_names_no_model(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """An empty string credits nobody, so no commit claims work nobody did."""
        result = await self.executor(settings, act_failed=False).run(act_request)
        assert result.repair_model == ""

    async def test_a_pass_that_raised_names_no_model_either(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """It wrote nothing that reaches a commit, because nothing commits at all."""
        broken = UsageLimitExceeded("the repair pass ran out")
        result = await self.executor(settings, repair_raises=broken).run(act_request)
        assert result.repair_model == ""

    async def test_the_pass_falls_back_to_the_actor_role(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """A deployment that never configured ``repairer`` still gets the pass."""
        executor = self.executor(settings)
        await executor.run(act_request)
        assert executor.repair_roles == [ACTOR_ROLE]

    async def test_a_configured_role_wins(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        executor = self.executor(settings, roles=(ACTOR_ROLE, REPAIRER_ROLE))
        await executor.run(act_request)
        assert executor.repair_roles == [REPAIRER_ROLE]

    async def test_zero_dollars_turns_the_pass_off(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """The documented off switch. The Act verdict then passes through unchanged."""
        settings.budget.repair_run_usd = 0.0
        executor = self.executor(settings)
        result = await executor.run(act_request)
        assert executor.repair_roles == []
        assert result.unverified is not None

    async def test_a_pass_that_raises_leaves_the_verdict_alone(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """A remedy that breaks must not turn a clean failure into a crash."""
        broken = UsageLimitExceeded("the repair pass ran out")
        result = await self.executor(settings, repair_raises=broken).run(act_request)
        assert result.unverified is not None
        assert result.unverified.failed_commands == [self.FAILED]
        stopped = next(event for event in result.events if event.type == "repair_stopped")
        assert "ran out" in stopped.payload["reason"]

    async def test_a_broken_repairer_model_raises_nothing(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """A typo in ``[models]`` costs a log line, not a cycle."""
        broken = UnknownRoleError("the table holds no such role")
        result = await self.executor(settings, repair_raises=broken).run(act_request)
        assert result.unverified is not None
        assert result.stopped is StopReason.FINISHED

    async def test_the_act_conversation_stays_the_one_a_person_continues(
        self, settings: Settings, act_request: ActRequest
    ) -> None:
        """The regression this guards would break ``sodbreak cycle say``.

        A saved repair context would move ``Cycle.conversation_id`` onto the small prompt,
        and a later turn would then continue the repair rather than the work.
        """
        result = await self.executor(settings).run(act_request)
        assert result.conversation_id is None


class TestTheSandboxSecrets:
    """A project secret marked for the sandbox reaches the container and nothing else."""

    @pytest.fixture
    def exposed(self, settings: Settings) -> Settings:
        """Mark two secrets for the sandbox.

        :param settings: The default settings.
        :returns: The same settings, carrying the two values.
        """
        return settings.with_sandbox(
            {
                "SERVICE_KEY": "not-a-real-service-key-7c2d",
                "TOOL_TOKEN": "not-a-real-tool-token-91af",
            }
        )

    def test_docker_hands_each_value_over_as_an_environment_variable(
        self, exposed: Settings, tmp_path: Path
    ) -> None:
        capability, _ = sandbox_capability(exposed, tmp_path)
        args = list(capability.docker_args)
        assert args[-4:] == [
            "--env",
            "SERVICE_KEY=not-a-real-service-key-7c2d",
            "--env",
            "TOOL_TOKEN=not-a-real-tool-token-91af",
        ]

    def test_docker_passes_nothing_when_nothing_is_marked(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        capability, _ = sandbox_capability(settings, tmp_path)
        assert "--env" not in list(capability.docker_args)

    def test_the_local_workspace_gets_no_value_and_says_so(
        self, exposed: Settings, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The agent then runs in this process's own environment, which nothing here widens."""
        exposed.act.sandbox = Sandbox.LOCAL
        with caplog.at_level("WARNING"):
            sandbox_capability(exposed, tmp_path)
        assert "2 project secrets are marked for the sandbox" in caplog.text
        assert "not-a-real" not in caplog.text

    def test_secret_files_are_unreadable_whatever_the_project(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        """The harness default leaves a `.env` readable, and a readable `.env` is a leak."""
        settings.act.sandbox = Sandbox.LOCAL
        file_system = find(build_capabilities(settings, tmp_path), "FileSystem")
        assert list(file_system.denied_patterns) == list(SECRET_FILE_PATTERNS)
        assert "**/.env" in SECRET_FILE_PATTERNS
        assert "/run/secrets/**" in SECRET_FILE_PATTERNS

    def test_the_redaction_guard_joins_the_list_when_a_secret_is_exposed(
        self, exposed: Settings, tmp_path: Path
    ) -> None:
        exposed.act.sandbox = Sandbox.LOCAL
        names = names_of(build_capabilities(exposed, tmp_path))
        assert "ToolGuardrail" in names
        # Innermost by its own declaration, and listed before the truncation it precedes.
        assert names.index("ToolGuardrail") < names.index("ToolOutputLimits")

    def test_the_guard_joins_an_errand_too(self, exposed: Settings, tmp_path: Path) -> None:
        exposed.act.sandbox = Sandbox.LOCAL
        assert "ToolGuardrail" in names_of(build_capabilities(exposed, tmp_path, read_only=True))

    def test_no_secret_means_no_guard(self, settings: Settings, tmp_path: Path) -> None:
        """The detector costs a regular expression pass per result, and there is nothing to find."""
        assert redaction_guard(settings) is None

    def test_the_guard_redacts_a_tool_result_that_echoes_the_value(self, exposed: Settings) -> None:
        """A scripted tool result carrying the value reaches the model redacted."""
        from pydantic_ai_harness.guardrails import ToolResultInfo

        guard = redaction_guard(exposed)
        assert guard is not None
        info = ToolResultInfo(
            name="shell",
            args={"command": "env"},
            result="SERVICE_KEY=not-a-real-service-key-7c2d\nHOME=/work\n",
            tool_call_id="call-1",
        )
        verdict = guard.result_guard(info)
        assert verdict.action == "replace"
        assert "not-a-real-service-key-7c2d" not in str(verdict.replacement)
        assert "[REDACTED:SERVICE_KEY]" in str(verdict.replacement)

    def test_the_guard_leaves_a_clean_result_alone(self, exposed: Settings) -> None:
        from pydantic_ai_harness.guardrails import ToolResultInfo

        guard = redaction_guard(exposed)
        assert guard is not None
        info = ToolResultInfo(
            name="shell", args={"command": "ls"}, result="README.md\n", tool_call_id="call-2"
        )
        assert guard.result_guard(info).action == "allow"

    def test_the_executor_redacts_its_result(self, exposed: Settings) -> None:
        """The stage record and the transcript blob are built from this result."""
        from sodbreak.act.redaction import Redactor

        executor = HarnessExecutor(
            settings=exposed, registry=ModelRegistry(test_models={}), capabilities=[]
        )
        assert executor.redactor == Redactor.from_settings(exposed)
        result = ActResult(cycle_id="cy-1", output="key not-a-real-service-key-7c2d here")
        assert executor.redactor.result(result).output == "key [REDACTED:SERVICE_KEY] here"


class TestTheRejectionHistoryInThePrompt:
    def test_the_history_sits_between_the_issue_and_the_plan(self, act_request: ActRequest) -> None:
        from dataclasses import replace

        request = replace(
            act_request,
            history="- 2026-12-30 by you@example.com, cycle cy-0: do not touch the parser",
        )
        text = act_prompt(request)
        assert "## What a person rejected before" in text
        assert "do not touch the parser" in text
        assert text.index("SOD-412") < text.index("## What a person rejected before")
        assert text.index("## What a person rejected before") < text.index("step")

    def test_no_history_renders_no_heading(self, act_request: ActRequest) -> None:
        assert "## What a person rejected before" not in act_prompt(act_request)


class TestTheAskInAnErrandPrompt:
    """An errand a person asked for carries the person's words after the issue."""

    @staticmethod
    def item() -> WorkItem:
        return WorkItem(key="SOD-1", summary="Check the queue", description="The queue page.")

    def test_the_ops_prompt_carries_the_ask(self) -> None:
        text = ops_prompt(self.item(), instruction="count the leased items")
        assert "## What the person asked" in text
        assert "count the leased items" in text
        assert text.index("The queue page.") < text.index("## What the person asked")

    def test_the_planning_prompt_carries_the_ask(self) -> None:
        text = planning_prompt(self.item(), files_issues=True, max_issues=3, instruction="split it")
        assert "## What the person asked" in text
        assert "split it" in text
        assert text.index("## What the person asked") < text.index("## What to deliver")

    def test_no_ask_renders_no_heading(self) -> None:
        assert "## What the person asked" not in ops_prompt(self.item())
        assert "## What the person asked" not in planning_prompt(self.item(), files_issues=False)


class TestTheSandboxUses:
    """An ops tool's key marked for ops errands alone never enters an Act cycle's container."""

    @pytest.fixture
    def scoped(self, settings: Settings) -> Settings:
        return settings.with_sandbox(
            {
                "DASHBOARD_KEY": "not-a-real-dashboard-key-1",
                "SHARED_KEY": "not-a-real-shared-key-2",
            },
            {"DASHBOARD_KEY": ["ops"]},
        )

    def test_a_cycle_container_gets_the_shared_value_alone(
        self, scoped: Settings, tmp_path: Path
    ) -> None:
        capability, _ = sandbox_capability(scoped, tmp_path, use="cycle")
        args = list(capability.docker_args)
        assert "SHARED_KEY=not-a-real-shared-key-2" in args
        assert not any(arg.startswith("DASHBOARD_KEY=") for arg in args)

    def test_an_ops_container_gets_both(self, scoped: Settings, tmp_path: Path) -> None:
        capability, _ = sandbox_capability(scoped, tmp_path, use="ops")
        args = list(capability.docker_args)
        assert "DASHBOARD_KEY=not-a-real-dashboard-key-1" in args
        assert "SHARED_KEY=not-a-real-shared-key-2" in args

    def test_build_capabilities_defaults_to_a_cycle(self, scoped: Settings, tmp_path: Path) -> None:
        from sodbreak.act.harness import build_capabilities

        capabilities = build_capabilities(scoped, tmp_path)
        containers = [c for c in capabilities if hasattr(c, "docker_args")]
        assert containers
        assert not any(a.startswith("DASHBOARD_KEY=") for a in containers[0].docker_args)

    def test_the_redactor_still_knows_every_value(self, scoped: Settings) -> None:
        """A value that could reach any container is stripped from every record."""
        from sodbreak.act.redaction import Redactor

        redactor = Redactor.from_settings(scoped)
        text = redactor.text("not-a-real-dashboard-key-1 and not-a-real-shared-key-2")
        assert "not-a-real-dashboard-key-1" not in text
        assert "not-a-real-shared-key-2" not in text
