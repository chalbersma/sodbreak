"""Tests for the ``sodbreak cycle`` command.

Four properties carry the weight here.

1. **No test run calls a provider.** ``--models test`` answers every role with a
   pydantic-ai ``TestModel``, and ``--dry-run`` pushes nothing. One run therefore walks
   Improve, Plan, Act, and Observe against a scratch tree with no key and no socket.
2. **A bad argument fails before any work starts.** ``show`` and ``report`` need a cycle
   id, and ``--format sarif`` belongs to ``report`` alone. Both must exit 2.
3. **The report reads stored verdicts rather than a live stage.** Improve and Observe
   record under different cycle ids, so ``--observe`` must read the other partition.
4. **``--strict`` is an exit code, not a warning.** A CI job reads it.

Every test runs through :func:`sodbreak.cli.main.main`, so the dispatcher wiring gets
checked with the command.

Two notes on the fixtures. ``--store`` is the only flag that reaches the configured stores,
so the ``stores`` fixture patches the factory names the command imported. And ``show`` and
``report`` read a seeded store rather than a finished run, because seeding states the input
in the test instead of hiding it inside a cycle.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from sodbreak.act import ACTOR_ROLE, DryRunExecutor, HarnessExecutor
from sodbreak.cli import cycle_cmd, main
from sodbreak.cli.common import EXIT_OK, EXIT_POLICY, EXIT_USAGE, settings_from_args
from sodbreak.forges import ForgeError
from sodbreak.jira.client import JiraError
from sodbreak.loop.engine import CycleResult
from sodbreak.loop.stages import CycleState
from sodbreak.models.council import Citation, Verdict
from sodbreak.models.cycle import (
    CONTINUE_LABEL,
    Cycle,
    CycleStatus,
    Stage,
    StageRecord,
    StageStatus,
)
from sodbreak.models.plan import Plan, PlanStep
from sodbreak.models.score import (
    ComplianceStatus,
    Direction,
    Exemption,
    MaturityMove,
    MaturityProposal,
    ProjectState,
)
from sodbreak.models.usage import Usage
from sodbreak.models.work import WorkItem
from sodbreak.sarif import SARIF_VERSION
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import (
    META,
    cycle_key,
    plan_key,
    stage_key,
    stage_prefix,
    verdict_key,
)
from sodbreak.storage.memory import MemoryBlobStore, MemoryRecordStore
from test_targets_loader import write_target

if TYPE_CHECKING:
    from sodbreak.config import Settings

#: The target id every fixture below scores against.
TARGET_ID = "demo-target"

#: The seeded cycle id. ``show`` and ``report`` name it with ``--cycle``.
CYCLE_ID = "cy-1"


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    """Run the cycle command and return what it printed.

    :param capsys: The pytest output capture.
    :param argv: The arguments after ``cycle``.
    :returns: The exit code, the standard output text, and the standard error text.
    """
    code = main.main(["cycle", *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def make_verdict(
    target_id: str = TARGET_ID,
    *,
    cycle_id: str = CYCLE_ID,
    level: int = 2,
    status: ComplianceStatus = ComplianceStatus.FAIL,
    direction: Direction = Direction.SAME,
    exemption: Exemption | None = None,
    citations: list[Citation] | None = None,
) -> Verdict:
    """Build one verdict to seed into the store.

    :param target_id: The target it judged.
    :param cycle_id: The cycle it belongs to.
    :param level: The rubric level.
    :param status: The compliance status.
    :param direction: How the target moved.
    :param exemption: The live exemption, when one applies.
    :param citations: The quoted evidence.
    :returns: The verdict.
    """
    return Verdict(
        target_id=target_id,
        council_id=f"{cycle_id}-{target_id}",
        cycle_id=cycle_id,
        level=level,
        status=status,
        direction=direction,
        reason="A formatted string reaches the cursor.",
        recommendations=["Use a parameterized query."],
        citations=citations if citations is not None else [Citation(path="src/db.py", line=12)],
        exemption=exemption,
        evidence_hash="sha256:abc",
    )


def seed_cycle(records: MemoryRecordStore, cycle_id: str = CYCLE_ID) -> Cycle:
    """Write one finished cycle and its two stage records.

    :param records: The store the command will read.
    :param cycle_id: The cycle id.
    :returns: The cycle that was written, without its stage records attached.
    """
    now = dt.datetime(2026, 12, 8, tzinfo=dt.UTC)
    cycle = Cycle(
        id=cycle_id,
        project_id="sodbreak",
        maturity=1,
        status=CycleStatus.DONE,
        work_item_key="SOD-7",
        branch=f"sodbreak/{cycle_id}",
        created_at=now,
        finished_at=now,
    )
    pk, sk = cycle_key(cycle_id)
    records.put(Record(pk=pk, sk=sk, kind=RecordKind.CYCLE, data=cycle.model_dump(mode="json")))
    for index, stage in enumerate((Stage.IMPROVE, Stage.OBSERVE)):
        record = StageRecord(
            cycle_id=cycle_id,
            index=index,
            stage=stage,
            status=StageStatus.DONE,
            usage=Usage(requests=3, usd=0.125),
            summary=f"{stage} ran",
            blob_keys={"scorecard": f"scorecards/{cycle_id}/{stage}.json"},
        )
        stage_pk, stage_sk = stage_key(cycle_id, index, str(stage))
        records.put(
            Record(
                pk=stage_pk,
                sk=stage_sk,
                kind=RecordKind.STAGE,
                data=record.model_dump(mode="json"),
            )
        )
    return cycle


def seed_verdicts(
    records: MemoryRecordStore,
    verdicts: list[Verdict],
    *,
    cycle_id: str = CYCLE_ID,
) -> None:
    """Write verdicts under the partition one scoring stage records in.

    :param records: The store the command will read.
    :param verdicts: The verdicts to write.
    :param cycle_id: The cycle id the verdicts record under. Observe appends a suffix.
    """
    for verdict in verdicts:
        pk, sk = verdict_key(cycle_id, verdict.target_id)
        records.put(
            Record(
                pk=pk,
                sk=sk,
                kind=RecordKind.VERDICT,
                data=verdict.model_dump(mode="json"),
            )
        )


def seed_plan(records: MemoryRecordStore, cycle_id: str = CYCLE_ID) -> Plan:
    """Write one plan holding one step, so a turn has something to carry out.

    A ``TestModel`` meta council writes no step, and the Act stage skips an empty plan. So
    a test that wants the Act stage to run has to supply the plan itself.

    :param records: The store the command will read.
    :param cycle_id: The cycle the plan belongs to.
    :returns: The plan that was written.
    """
    plan = Plan(
        cycle_id=cycle_id,
        steps=[PlanStep(id="step-1", intent="Add a login decorator.", target_ids=[TARGET_ID])],
    )
    pk, sk = plan_key(cycle_id)
    records.put(Record(pk=pk, sk=sk, kind=RecordKind.PLAN, data=plan.model_dump(mode="json")))
    return plan


@pytest.fixture
def library(no_config_file: Path) -> Path:
    """Write a one target library, and run the test from a clean working directory.

    :param no_config_file: The temporary working directory, holding no configuration.
    :returns: The directory holding the target file.
    """
    root = no_config_file / "library"
    root.mkdir()
    write_target(root, TARGET_ID, maturity=1)
    return root


@pytest.fixture
def tree(no_config_file: Path) -> Path:
    """Write a tiny source tree for a cycle to score.

    :param no_config_file: The temporary working directory.
    :returns: The directory holding the tree.
    """
    root = no_config_file / "tree"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def read() -> int:\n    return 1\n", encoding="utf-8")
    return root


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> tuple[MemoryRecordStore, MemoryBlobStore]:
    """Replace the store factories with two memory stores a test can read.

    The factories build a fresh instance per call, and the default backend is DynamoDB. So
    a test cannot inspect what the command wrote without patching the names the command
    imported.

    :param monkeypatch: The pytest patcher.
    :returns: The record store and the blob store the command will use.
    """
    records = MemoryRecordStore()
    blobs = MemoryBlobStore()
    monkeypatch.setattr(cycle_cmd, "record_store", lambda _: records)
    monkeypatch.setattr(cycle_cmd, "blob_store", lambda _: blobs)
    return records, blobs


@pytest.fixture
def seeded(stores: tuple[MemoryRecordStore, MemoryBlobStore]) -> MemoryRecordStore:
    """Seed one finished cycle with one Improve verdict and one Observe verdict.

    :param stores: The patched stores.
    :returns: The record store holding the cycle.
    """
    records, _ = stores
    seed_cycle(records)
    seed_verdicts(records, [make_verdict()])
    seed_verdicts(
        records,
        [make_verdict(level=4, status=ComplianceStatus.PASS, direction=Direction.BETTER)],
        cycle_id=f"{CYCLE_ID}-observe",
    )
    return records


def namespace(*argv: str) -> Any:
    """Parse arguments into the namespace a helper function reads.

    :param argv: The arguments after ``cycle``.
    :returns: The parsed namespace.
    """
    return cycle_cmd.get_argparse().parse_args(list(argv))


def resolved(*argv: str) -> tuple[Any, Settings]:
    """Parse arguments and resolve the settings beside them.

    :param argv: The arguments after ``cycle``.
    :returns: The namespace and the resolved settings.
    """
    args = namespace(*argv)
    return args, settings_from_args(args)


def printed_cycle_id(out: str) -> str:
    """Read the cycle id back out of the text report.

    The id carries a timestamp, so a test cannot name it in advance. The log lines and the
    pydantic-ai banner reach the same stream, so this finds the header line rather than
    reading the first one.

    :param out: What the run action printed.
    :returns: The cycle id.
    """
    line = next(line for line in out.splitlines() if line.startswith("cycle      "))
    return line.split()[1]


class TestTheArgparseContract:
    """The contract `sphinx-argparse` relies on. See ``tests/test_cli.py`` for the rest."""

    def test_the_action_defaults_to_run(self) -> None:
        """A bare ``sodbreak cycle`` must run a cycle rather than ask for an action."""
        assert namespace().action == "run"

    def test_the_program_name_is_configurable(self) -> None:
        assert cycle_cmd.get_argparse(prog="other").prog == "other"

    def test_the_format_defaults_to_text(self) -> None:
        assert namespace().output_format == "text"

    def test_the_executor_defaults_to_auto(self) -> None:
        """``auto`` reads ``--dry-run`` and ``--models``, so a safe run needs no third flag."""
        assert namespace().executor == "auto"

    def test_an_unknown_action_is_rejected_at_parse_time(self) -> None:
        with pytest.raises(SystemExit):
            namespace("explode")

    def test_an_unknown_format_is_rejected_at_parse_time(self) -> None:
        with pytest.raises(SystemExit):
            namespace("--format", "yaml")


class TestTheUsageErrors:
    """A bad argument must name the problem and exit 2, before any store is touched."""

    def test_show_without_a_cycle_id_is_refused(
        self, no_config_file: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "show")
        assert code == EXIT_USAGE
        assert "needs --cycle" in err

    def test_report_without_a_cycle_id_is_refused(
        self, no_config_file: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "report")
        assert code == EXIT_USAGE
        assert "needs --cycle" in err

    def test_sarif_on_the_run_action_is_refused(
        self, no_config_file: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A SARIF document describes findings, and a run has none until it finishes."""
        code, _, err = run(capsys, "run", "--format", "sarif")
        assert code == EXIT_USAGE
        assert "belongs to the report action" in err

    def test_sarif_on_the_show_action_is_refused(
        self, no_config_file: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "show", "--cycle", CYCLE_ID, "--format", "sarif")
        assert code == EXIT_USAGE
        assert "belongs to the report action" in err

    def test_say_without_a_cycle_id_is_refused(
        self, no_config_file: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A turn continues one stored run, so there is nothing to guess from."""
        code, _, err = run(capsys, "say", "--message", "fix the lint error")
        assert code == EXIT_USAGE
        assert "needs --cycle" in err

    def test_say_without_a_message_is_refused(
        self, no_config_file: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "say", "--cycle", CYCLE_ID)
        assert code == EXIT_USAGE
        assert "needs --message" in err

    def test_a_blank_message_is_refused(
        self, no_config_file: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An empty instruction would run the plan again and charge for it."""
        code, _, err = run(capsys, "say", "--cycle", CYCLE_ID, "--message", "   ")
        assert code == EXIT_USAGE
        assert "needs --message" in err

    def test_a_bad_library_names_the_file(
        self, no_config_file: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        broken = no_config_file / "broken"
        broken.mkdir()
        (broken / "bad.md").write_text("---\nid: bad\n---\nNo rubric.\n", encoding="utf-8")
        code, _, err = run(capsys, "run", "--library", str(broken), "--models", "test")
        assert code == EXIT_USAGE
        assert "target library error" in err

    def test_resuming_an_absent_cycle_is_refused(
        self,
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A resumed run reads the cycle first, so a typo costs nothing."""
        code, _, err = run(
            capsys,
            "run",
            "--cycle",
            "cy-absent",
            "--library",
            str(library),
            "--root",
            str(tree),
            "--models",
            "test",
            "--dry-run",
            "--no-git",
            "--store",
        )
        assert code == EXIT_USAGE
        assert "no cycle 'cy-absent'" in err

    def test_a_forge_failure_is_reported_rather_than_raised(
        self,
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A missing forge token is an operator problem, so it reads as one."""

        def explode(_settings: Settings) -> None:
            raise ForgeError("forge.token is empty")

        monkeypatch.setattr(cycle_cmd, "forge_for", explode)
        code, _, err = run(
            capsys,
            "run",
            "--library",
            str(library),
            "--root",
            str(tree),
            "--models",
            "test",
            "--executor",
            "none",
            "--no-git",
        )
        assert code == EXIT_USAGE
        assert "cycle setup error: forge.token is empty" in err

    def test_a_jira_lookup_failure_is_reported_rather_than_raised(
        self,
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The lookup happens after the engine is built, so it needs its own report."""

        def explode(_args: Any, _settings: Settings, _cycle: Cycle | None) -> None:
            raise JiraError("SOD-7 is not visible to this account")

        monkeypatch.setattr(cycle_cmd, "_work_item", explode)
        code, _, err = run(
            capsys,
            "run",
            "--library",
            str(library),
            "--root",
            str(tree),
            "--models",
            "test",
            "--dry-run",
            "--no-git",
        )
        assert code == EXIT_USAGE
        assert "work item error: SOD-7 is not visible" in err

    def test_a_failure_inside_the_run_is_reported_rather_than_raised(
        self,
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The setup builds the clients and reaches nothing, so a 401 lands in the run.

        It printed a bare traceback and exited 1, which named ``requests`` rather than the
        setting an operator has to change.
        """

        async def explode(**_kwargs: Any) -> None:
            raise JiraError("A Jira search failed with HTTP 401. Set jira.cloud = true")

        monkeypatch.setattr(cycle_cmd.CycleEngine, "run", lambda _self, **kw: explode(**kw))
        code, _, err = run(
            capsys,
            "run",
            "--library",
            str(library),
            "--root",
            str(tree),
            "--models",
            "test",
            "--dry-run",
            "--no-git",
        )
        assert code == EXIT_USAGE
        assert "cycle error" in err
        assert "jira.cloud = true" in err
        assert "Traceback" not in err


class TestOneCycleRun:
    """One whole cycle against a scratch tree, with no key and no network."""

    @pytest.fixture
    def finished(
        self,
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> tuple[int, str, MemoryRecordStore, MemoryBlobStore]:
        """Run one cycle and hand back what it printed and what it wrote.

        :param library: The one target library.
        :param tree: The tree to score.
        :param stores: The patched stores.
        :param capsys: The pytest output capture.
        :returns: The exit code, the standard output, the record store, and the blob store.
        """
        records, blobs = stores
        code, out, _ = run(
            capsys,
            "run",
            "--library",
            str(library),
            "--root",
            str(tree),
            "--models",
            "test",
            "--dry-run",
            "--no-git",
            "--store",
        )
        return code, out, records, blobs

    def test_the_run_succeeds(
        self, finished: tuple[int, str, MemoryRecordStore, MemoryBlobStore]
    ) -> None:
        code, _, _, _ = finished
        assert code == EXIT_OK

    def test_every_stage_reports(
        self, finished: tuple[int, str, MemoryRecordStore, MemoryBlobStore]
    ) -> None:
        """Act may skip, because an empty plan has nothing to do. It still reports."""
        _, out, _, _ = finished
        for stage in ("improve", "plan", "act", "observe"):
            assert stage in out

    def test_the_dry_run_says_it_pushed_nothing(
        self, finished: tuple[int, str, MemoryRecordStore, MemoryBlobStore]
    ) -> None:
        _, out, _, _ = finished
        assert "nothing was pushed" in out
        assert "pull req   " not in out

    def test_the_scorecard_lists_the_target(
        self, finished: tuple[int, str, MemoryRecordStore, MemoryBlobStore]
    ) -> None:
        _, out, _, _ = finished
        assert TARGET_ID in out
        assert "mean score" in out

    def test_the_store_holds_the_cycle_and_its_four_stages(
        self, finished: tuple[int, str, MemoryRecordStore, MemoryBlobStore]
    ) -> None:
        _, out, records, _ = finished
        pk, _ = cycle_key(printed_cycle_id(out))
        found = records.get(pk, META)
        assert found is not None
        assert found.kind is RecordKind.CYCLE
        assert len(records.query(pk, sk_prefix=stage_prefix())) == 4

    def test_the_blob_store_holds_the_transcript(
        self, finished: tuple[int, str, MemoryRecordStore, MemoryBlobStore]
    ) -> None:
        """The record holds the key, so an absent object makes the audit trail a dead link."""
        _, _, _, blobs = finished
        assert blobs.list_keys("transcripts/")

    def test_the_json_format_prints_the_cycle_model(
        self,
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        code, out, _ = run(
            capsys,
            "run",
            "--library",
            str(library),
            "--root",
            str(tree),
            "--models",
            "test",
            "--dry-run",
            "--no-git",
            "--format",
            "json",
        )
        assert code == EXIT_OK
        payload = json.loads(out)
        assert payload["status"] == "done"
        assert payload["dry_run"] is True
        assert [record["stage"] for record in payload["stages"]] == [
            "improve",
            "plan",
            "act",
            "observe",
        ]

    def test_no_store_flag_leaves_the_configured_store_empty(
        self,
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A scoring run on a laptop must not write to the shared table by accident."""
        records, blobs = stores
        code, _, _ = run(
            capsys,
            "run",
            "--library",
            str(library),
            "--root",
            str(tree),
            "--models",
            "test",
            "--dry-run",
            "--no-git",
        )
        assert code == EXIT_OK
        assert records.describe()["items"] == 0
        assert blobs.describe()["objects"] == 0

    def test_a_work_item_with_no_jira_site_uses_the_summary(
        self,
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A local scratch run names an issue that no Jira site holds."""
        code, out, _ = run(
            capsys,
            "run",
            "--library",
            str(library),
            "--root",
            str(tree),
            "--models",
            "test",
            "--dry-run",
            "--no-git",
            "--work-item",
            "LOCAL-1",
            "--summary",
            "Add the missing logger",
            "--format",
            "json",
        )
        assert code == EXIT_OK
        assert json.loads(out)["work_item_key"] == "LOCAL-1"

    def test_the_executor_none_choice_skips_the_act_stage(
        self,
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        code, out, _ = run(
            capsys,
            "run",
            "--library",
            str(library),
            "--root",
            str(tree),
            "--models",
            "test",
            "--dry-run",
            "--no-git",
            "--executor",
            "none",
            "--format",
            "json",
        )
        assert code == EXIT_OK
        act = next(record for record in json.loads(out)["stages"] if record["stage"] == "act")
        assert act["status"] == "skipped"


class TestTheRegistryChoice:
    """``--models test`` must answer every role a cycle asks for, not only the councils."""

    def test_the_test_registry_covers_the_actor_role(self, no_config_file: Path) -> None:
        """The Act stage asks for the actor role, and a missing role raises mid cycle."""
        args, settings = resolved("--models", "test")
        assert cycle_cmd._registry(args, settings).model_for(ACTOR_ROLE) is not None

    def test_the_test_registry_covers_every_configured_council_role(
        self, no_config_file: Path
    ) -> None:
        args, settings = resolved("--models", "test")
        registry = cycle_cmd._registry(args, settings)
        for name in settings.council:
            for role in settings.council_shape(name).roles():
                assert registry.model_for(role) is not None


class TestTheExecutorChoice:
    """``--executor auto`` must never reach a paid model on a dry run."""

    def test_auto_with_a_dry_run_calls_no_model(
        self,
        no_config_file: Path,
        reachable_providers: None,
    ) -> None:
        """A dry run still runs the councils, so it needs the credentials the gate wants.

        :param no_config_file: The fixture that points the loader at no file.
        :param reachable_providers: The fixture that satisfies the credential gate.
        """
        args, settings = resolved("--dry-run")
        registry = cycle_cmd._registry(args, settings)
        executor = cycle_cmd._executor(
            args, settings, registry, MemoryRecordStore(), MemoryBlobStore(), test_models=False
        )
        assert isinstance(executor, DryRunExecutor)

    def test_auto_with_test_models_calls_no_model(self, no_config_file: Path) -> None:
        args, settings = resolved("--models", "test")
        registry = cycle_cmd._registry(args, settings)
        executor = cycle_cmd._executor(
            args, settings, registry, MemoryRecordStore(), MemoryBlobStore(), test_models=True
        )
        assert isinstance(executor, DryRunExecutor)

    def test_none_skips_the_stage(self, no_config_file: Path) -> None:
        args, settings = resolved("--executor", "none", "--models", "test")
        registry = cycle_cmd._registry(args, settings)
        assert (
            cycle_cmd._executor(
                args, settings, registry, MemoryRecordStore(), MemoryBlobStore(), test_models=True
            )
            is None
        )

    def test_harness_is_chosen_on_request(self, no_config_file: Path) -> None:
        """An explicit choice beats the two flags, which is what a real run needs."""
        args, settings = resolved("--executor", "harness", "--models", "test", "--dry-run")
        registry = cycle_cmd._registry(args, settings)
        executor = cycle_cmd._executor(
            args, settings, registry, MemoryRecordStore(), MemoryBlobStore(), test_models=True
        )
        assert isinstance(executor, HarnessExecutor)

    def test_the_interactive_path_defers_an_approval_request(self, no_config_file: Path) -> None:
        """A person drives this command, so a question can wait. The worker refuses one."""
        args, settings = resolved("--executor", "harness", "--models", "test")
        registry = cycle_cmd._registry(args, settings)
        executor = cycle_cmd._executor(
            args, settings, registry, MemoryRecordStore(), MemoryBlobStore(), test_models=True
        )
        assert isinstance(executor, HarnessExecutor)
        assert executor.deny_unanswered is False


class TestTheFeedbackChannel:
    """A question needs a Jira site. Without one the cycle records it and nothing else."""

    def test_no_site_means_no_channel(self, no_config_file: Path) -> None:
        args, settings = resolved()
        assert cycle_cmd._feedback(args, settings, MemoryRecordStore()) is None

    def test_a_dry_run_posts_no_comment(
        self, no_config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A scratch run must not comment on a real issue, whatever the setting says."""
        monkeypatch.setenv("SODBREAK_JIRA_URL", "https://example.atlassian.net")
        monkeypatch.setenv("SODBREAK_JIRA_USER", "bot@example.com")
        monkeypatch.setenv("SODBREAK_JIRA_TOKEN", "not-a-real-token")
        args, settings = resolved("--dry-run")
        channel = cycle_cmd._feedback(args, settings, MemoryRecordStore())
        assert channel is not None
        assert channel.comment_on_question is False

    def test_a_real_run_keeps_the_configured_comment_setting(
        self, no_config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A person reads the question in Jira, so a real run leaves the comment on."""
        monkeypatch.setenv("SODBREAK_JIRA_URL", "https://example.atlassian.net")
        monkeypatch.setenv("SODBREAK_JIRA_USER", "bot@example.com")
        monkeypatch.setenv("SODBREAK_JIRA_TOKEN", "not-a-real-token")
        args, settings = resolved()
        channel = cycle_cmd._feedback(args, settings, MemoryRecordStore())
        assert channel is not None
        assert channel.comment_on_question is settings.jira.comment_on_question


class TestTheWorkItem:
    """Which issue supplies the work, and where its text comes from."""

    def test_no_key_plans_from_the_scorecard_alone(self, no_config_file: Path) -> None:
        args, settings = resolved()
        assert cycle_cmd._work_item(args, settings, None) is None

    def test_a_resumed_cycle_keeps_its_own_issue_key(self, no_config_file: Path) -> None:
        """A restarted worker passes no ``--work-item``, so the cycle record holds the key."""
        args, settings = resolved()
        cycle = Cycle(id=CYCLE_ID, project_id="sodbreak", maturity=1, work_item_key="SOD-7")
        item = cycle_cmd._work_item(args, settings, cycle)
        assert item is not None
        assert item.key == "SOD-7"

    def test_a_configured_site_reads_the_issue_text(
        self, no_config_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The summary a council plans against comes from Jira when a site is configured."""
        monkeypatch.setenv("SODBREAK_JIRA_URL", "https://example.atlassian.net")
        monkeypatch.setenv("SODBREAK_JIRA_USER", "bot@example.com")
        monkeypatch.setenv("SODBREAK_JIRA_TOKEN", "not-a-real-token")

        class FakeClient:
            """Answer one issue lookup, and open no socket."""

            @classmethod
            def from_settings(cls, _settings: Settings) -> FakeClient:
                return cls()

            def get_issue(self, issue_key: str) -> dict[str, Any]:
                return {"key": issue_key}

            def work_item(self, issue: dict[str, Any]) -> WorkItem:
                return WorkItem(key=issue["key"], summary="Add authentication")

        monkeypatch.setattr(cycle_cmd, "JiraClient", FakeClient)
        args, settings = resolved("--work-item", "SOD-7")
        item = cycle_cmd._work_item(args, settings, None)
        assert item is not None
        assert item.summary == "Add authentication"


class TestThePrintedPage:
    """What a finished run prints. A reader acts on this page, so each line is a contract."""

    @staticmethod
    def result(
        *,
        plan: Plan | None = None,
        pull_request_url: str = "",
        proposal: MaturityProposal | None = None,
        stages: list[StageRecord] | None = None,
    ) -> CycleResult:
        """Build one finished cycle result, with no engine and no stage run.

        :param plan: The plan the meta council wrote.
        :param pull_request_url: The pull request the Act stage opened.
        :param proposal: The open maturity proposal.
        :param stages: The stage records to print.
        :returns: The result to print.
        """
        cycle = Cycle(
            id=CYCLE_ID,
            project_id="sodbreak",
            maturity=1,
            status=CycleStatus.DONE,
            branch=f"sodbreak/{CYCLE_ID}",
            pull_request_url=pull_request_url,
            stages=stages if stages is not None else [],
        )
        return CycleResult(
            cycle=cycle,
            state=CycleState(plan=plan),
            project=ProjectState(project_id="sodbreak", maturity=1, proposal=proposal),
        )

    def test_the_plan_prints_one_line_per_step(self, capsys: pytest.CaptureFixture[str]) -> None:
        plan = Plan(
            cycle_id=CYCLE_ID,
            steps=[
                PlanStep(id="step-1", intent="Add a login decorator."),
                PlanStep(id="step-2", intent="Test the refusal path."),
            ],
        )
        cycle_cmd._print_cycle(self.result(plan=plan))
        out = capsys.readouterr().out
        assert "plan       2 steps" in out
        assert "step-1     Add a login decorator." in out
        assert "step-2     Test the refusal path." in out

    def test_a_pull_request_reaches_the_page(self, capsys: pytest.CaptureFixture[str]) -> None:
        """The URL is the one line a reviewer needs, so it gets its own row."""
        url = "https://example.com/pulls/7"
        cycle_cmd._print_cycle(self.result(pull_request_url=url))
        assert f"pull req   {url}" in capsys.readouterr().out

    def test_a_proposal_names_the_move_and_the_reason(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A promotion is a proposal, so the page must say what waits on a person."""
        proposal = MaturityProposal(
            project_id="sodbreak",
            cycle_id=CYCLE_ID,
            move=MaturityMove.PROMOTE,
            from_maturity=1,
            to_maturity=2,
            reason="The quorum held for two cycles.",
        )
        cycle_cmd._print_cycle(self.result(proposal=proposal))
        out = capsys.readouterr().out
        assert "proposal   promote from 1 to 2, applied=False" in out
        assert "The quorum held for two cycles." in out

    def test_a_failed_stage_prints_its_error(self, capsys: pytest.CaptureFixture[str]) -> None:
        """The error is why the cycle stopped, so it must not stay in the store alone."""
        record = StageRecord(
            cycle_id=CYCLE_ID,
            index=0,
            stage=Stage.IMPROVE,
            status=StageStatus.FAILED,
            summary="scoring stopped",
            error="the evidence pack is empty",
        )
        cycle_cmd._print_cycle(self.result(stages=[record]))
        out = capsys.readouterr().out
        assert "error: the evidence pack is empty" in out


class TestSay:
    """``say`` runs one more Act turn on a stored cycle, from what a person said.

    The turn reads the configured stores rather than the memory ones, because only the
    configured store holds the conversation the last run saved. So every test here passes
    ``--store`` and relies on the patched factories.
    """

    def first_run(
        self, library: Path, tree: Path, capsys: pytest.CaptureFixture[str]
    ) -> tuple[int, str]:
        """Run one whole cycle, so there is something to continue.

        :param library: The one target library.
        :param tree: The tree to score.
        :param capsys: The pytest output capture.
        :returns: The exit code and the cycle id.
        """
        code, out, _ = run(
            capsys,
            "run",
            "--library",
            str(library),
            "--root",
            str(tree),
            "--models",
            "test",
            "--dry-run",
            "--no-git",
            "--store",
        )
        return code, printed_cycle_id(out)

    def turn(
        self,
        cycle_id: str,
        library: Path,
        tree: Path,
        capsys: pytest.CaptureFixture[str],
        *extra: str,
    ) -> tuple[int, str, str]:
        """Run one conversational turn on a stored cycle.

        :param cycle_id: The cycle to continue.
        :param library: The one target library.
        :param tree: The tree the turn reads.
        :param capsys: The pytest output capture.
        :param extra: Anything else to pass.
        :returns: The exit code, the standard output, and the standard error text.
        """
        return run(
            capsys,
            "say",
            "--cycle",
            cycle_id,
            "--message",
            "fix the lint error",
            "--library",
            str(library),
            "--root",
            str(tree),
            "--models",
            "test",
            "--dry-run",
            "--no-git",
            "--store",
            *extra,
        )

    def test_an_unknown_cycle_is_refused(
        self,
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A typo must cost nothing, so the lookup comes before the turn."""
        code, _, err = self.turn("cy-absent", library, tree, capsys)
        assert code == EXIT_USAGE
        assert "no cycle 'cy-absent'" in err

    def test_no_executor_is_refused(
        self,
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """``--executor none`` skips Act, and a turn is an Act run and nothing else."""
        _, cycle_id = self.first_run(library, tree, capsys)
        code, _, err = self.turn(cycle_id, library, tree, capsys, "--executor", "none")
        assert code == EXIT_USAGE
        assert "say needs an executor" in err

    def test_a_bad_library_names_the_file(
        self,
        no_config_file: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The turn scores nothing, and it still reads the library to build the prompt."""
        broken = no_config_file / "broken"
        broken.mkdir()
        (broken / "bad.md").write_text("---\nid: bad\n---\nNo rubric.\n", encoding="utf-8")
        code, _, err = run(
            capsys,
            "say",
            "--cycle",
            CYCLE_ID,
            "--message",
            "fix the lint error",
            "--library",
            str(broken),
            "--models",
            "test",
            "--store",
        )
        assert code == EXIT_USAGE
        assert "target library error" in err

    def test_the_turn_succeeds(
        self,
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _, cycle_id = self.first_run(library, tree, capsys)
        code, out, _ = self.turn(cycle_id, library, tree, capsys)
        assert code == EXIT_OK
        assert cycle_id in out

    def test_the_turn_appends_one_act_record(
        self,
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A turn that wrote over the Act record would lose half of the audit trail."""
        records, _ = stores
        _, cycle_id = self.first_run(library, tree, capsys)
        pk, _ = cycle_key(cycle_id)
        before = len(records.query(pk, sk_prefix=stage_prefix()))
        self.turn(cycle_id, library, tree, capsys)
        after = records.query(pk, sk_prefix=stage_prefix())
        assert len(after) == before + 1
        assert after[-1].data["stage"] == str(Stage.ACT)

    def test_the_turn_runs_act_alone(
        self,
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Scoring again would cost a council and tell the person nothing new."""
        records, _ = stores
        _, cycle_id = self.first_run(library, tree, capsys)
        self.turn(cycle_id, library, tree, capsys)
        pk, _ = cycle_key(cycle_id)
        stages = [row.data["stage"] for row in records.query(pk, sk_prefix=stage_prefix())]
        assert stages == ["improve", "plan", "act", "observe", "act"]

    def test_the_turn_reads_the_stored_plan_back(
        self,
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Without the plan the Act stage skips, so the turn would answer nothing."""
        records, _ = stores
        _, cycle_id = self.first_run(library, tree, capsys)
        seed_plan(records, cycle_id)
        _, out, _ = self.turn(cycle_id, library, tree, capsys)
        assert "plan       1 steps" in out
        assert "1/1 steps" in out

    def test_the_turn_labels_its_own_transcript(
        self,
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A shared label would replace the Act transcript with the turn's one."""
        records, blobs = stores
        _, cycle_id = self.first_run(library, tree, capsys)
        seed_plan(records, cycle_id)
        _, out, _ = self.turn(cycle_id, library, tree, capsys)
        assert f"{CONTINUE_LABEL}1: " in out
        assert blobs.list_keys(f"transcripts/{cycle_id}/{cycle_id}-act-c1")

    def test_the_json_format_prints_the_cycle_model(
        self,
        library: Path,
        tree: Path,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _, cycle_id = self.first_run(library, tree, capsys)
        _, out, _ = self.turn(cycle_id, library, tree, capsys, "--format", "json")
        payload = json.loads(out[out.index("{") :])
        assert payload["id"] == cycle_id


class TestShow:
    """``show`` reads a stored cycle, and it builds no engine to do it."""

    def test_an_absent_cycle_is_refused(
        self,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        code, _, err = run(capsys, "show", "--cycle", "cy-absent")
        assert code == EXIT_USAGE
        assert "no cycle 'cy-absent'" in err

    def test_a_stored_cycle_prints_its_header(
        self, seeded: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(capsys, "show", "--cycle", CYCLE_ID)
        assert code == EXIT_OK
        assert CYCLE_ID in out
        assert "sodbreak at maturity 1" in out
        assert "SOD-7" in out

    def test_a_stored_cycle_prints_one_line_per_stage(
        self, seeded: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The stage records are the only durable account of what ran."""
        code, out, _ = run(capsys, "show", "--cycle", CYCLE_ID)
        assert code == EXIT_OK
        assert "improve ran" in out
        assert "observe ran" in out

    def test_the_blob_keys_reach_the_output(
        self, seeded: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, out, _ = run(capsys, "show", "--cycle", CYCLE_ID)
        assert f"scorecards/{CYCLE_ID}/improve.json" in out

    def test_a_stored_pull_request_reaches_the_page(
        self,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A reviewer reads a finished cycle to find the pull request it opened."""
        records, _ = stores
        cycle = Cycle(
            id=CYCLE_ID,
            project_id="sodbreak",
            maturity=1,
            status=CycleStatus.DONE,
            pull_request_url="https://example.com/pulls/7",
        )
        pk, sk = cycle_key(CYCLE_ID)
        records.put(Record(pk=pk, sk=sk, kind=RecordKind.CYCLE, data=cycle.model_dump(mode="json")))
        code, out, _ = run(capsys, "show", "--cycle", CYCLE_ID)
        assert code == EXIT_OK
        assert "pull req   https://example.com/pulls/7" in out

    def test_the_json_format_round_trips_the_cycle(
        self, seeded: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(capsys, "show", "--cycle", CYCLE_ID, "--format", "json")
        assert code == EXIT_OK
        cycle = Cycle.model_validate_json(out)
        assert cycle.id == CYCLE_ID
        assert [record.stage for record in cycle.stages] == [Stage.IMPROVE, Stage.OBSERVE]


class TestReport:
    """``report`` turns stored verdicts into a page, a document, or an exit code."""

    def test_an_absent_cycle_is_refused(
        self,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        code, _, err = run(capsys, "report", "--cycle", "cy-absent")
        assert code == EXIT_USAGE
        assert "no cycle 'cy-absent'" in err

    def test_a_cycle_with_no_verdict_is_refused(
        self,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """An empty report would read as a clean project, which is the wrong answer."""
        records, _ = stores
        seed_cycle(records, "cy-empty")
        code, _, err = run(capsys, "report", "--cycle", "cy-empty")
        assert code == EXIT_USAGE
        assert "holds no improve verdict" in err

    def test_the_table_names_the_quorum_and_the_citation(
        self, seeded: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(capsys, "report", "--cycle", CYCLE_ID, "--format", "table")
        assert code == EXIT_OK
        assert "quorum" in out
        assert "blocking   1 targets in failure" in out
        assert "src/db.py:12" in out

    def test_the_table_lists_the_recommendations(
        self, seeded: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A recommendation is the one part of a verdict a person can act on."""
        _, out, _ = run(capsys, "report", "--cycle", CYCLE_ID)
        assert "Use a parameterized query." in out

    def test_the_table_lists_an_exemption(
        self,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        records, _ = stores
        seed_cycle(records)
        seed_verdicts(
            records,
            [
                make_verdict(
                    status=ComplianceStatus.EXEMPT,
                    exemption=Exemption(
                        reason="A third party owns the query layer.", approved_by="cha"
                    ),
                )
            ],
        )
        _, out, _ = run(capsys, "report", "--cycle", CYCLE_ID)
        assert "Exemptions" in out
        assert "A third party owns the query layer." in out

    def test_the_json_format_prints_the_scorecard(
        self, seeded: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(capsys, "report", "--cycle", CYCLE_ID, "--format", "json")
        assert code == EXIT_OK
        payload = json.loads(out)
        assert payload["cycle_id"] == CYCLE_ID
        assert payload["scores"][0]["target_id"] == TARGET_ID
        assert payload["scores"][0]["level"] == 2

    def test_the_sarif_format_writes_a_forge_readable_document(
        self, library: Path, seeded: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """This is what closes the loop. A forge reads it into the pull request review."""
        code, out, _ = run(
            capsys,
            "report",
            "--cycle",
            CYCLE_ID,
            "--library",
            str(library),
            "--format",
            "sarif",
        )
        assert code == EXIT_OK
        document = json.loads(out)
        assert document["version"] == SARIF_VERSION
        run_block = document["runs"][0]
        assert run_block["tool"]["driver"]["rules"][0]["id"] == TARGET_ID
        assert run_block["results"][0]["kind"] == "fail"
        assert run_block["automationDetails"] == {"id": f"sodbreak/{CYCLE_ID}"}

    def test_the_observe_flag_reads_the_other_partition(
        self, seeded: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Improve and Observe record under different cycle ids, by design."""
        _, improve, _ = run(capsys, "report", "--cycle", CYCLE_ID, "--format", "json")
        _, observe, _ = run(capsys, "report", "--cycle", CYCLE_ID, "--observe", "--format", "json")
        assert json.loads(improve)["scores"][0]["level"] == 2
        assert json.loads(observe)["scores"][0]["level"] == 4
        assert json.loads(observe)["scores"][0]["direction"] == "better"

    def test_the_out_flag_writes_a_file_and_keeps_stdout_clean(
        self,
        no_config_file: Path,
        seeded: MemoryRecordStore,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A CI job redirects the document into an upload step, so stdout must stay empty."""
        out_path = no_config_file / "reports" / "scan.sarif"
        code, out, err = run(
            capsys,
            "report",
            "--cycle",
            CYCLE_ID,
            "--out",
            str(out_path),
            "--format",
            "json",
        )
        assert code == EXIT_OK
        assert out == ""
        assert str(out_path) in err
        assert json.loads(out_path.read_text(encoding="utf-8"))["cycle_id"] == CYCLE_ID

    def test_strict_refuses_a_blocking_failure(
        self, seeded: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(capsys, "report", "--cycle", CYCLE_ID, "--strict")
        assert code == EXIT_POLICY
        assert TARGET_ID in out

    def test_strict_passes_a_clean_cycle(
        self, seeded: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The Observe verdict passes, so the same cycle reports clean after the Act stage."""
        code, _, _ = run(capsys, "report", "--cycle", CYCLE_ID, "--observe", "--strict")
        assert code == EXIT_OK

    def test_strict_passes_an_exempt_target(
        self,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """An exemption is a recorded decision, so it must not fail a CI job."""
        records, _ = stores
        seed_cycle(records)
        seed_verdicts(
            records,
            [
                make_verdict(
                    status=ComplianceStatus.EXEMPT,
                    exemption=Exemption(reason="A third party owns it.", approved_by="cha"),
                )
            ],
        )
        code, _, _ = run(capsys, "report", "--cycle", CYCLE_ID, "--strict")
        assert code == EXIT_OK

    def test_a_verdict_with_no_citation_still_renders(
        self,
        stores: tuple[MemoryRecordStore, MemoryBlobStore],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """An uncited verdict is visible rather than absent, so a reviewer can question it."""
        records, _ = stores
        seed_cycle(records)
        seed_verdicts(records, [make_verdict(citations=[])])
        code, out, _ = run(capsys, "report", "--cycle", CYCLE_ID)
        assert code == EXIT_OK
        assert f"{TARGET_ID:<35}     2  fail     -" in out


class TestAsk:
    """``ask`` queues one typed ask for the worker, the way the cycle page does."""

    def test_an_ask_is_queued_with_its_kind(
        self, seeded: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from sodbreak.loop.continuations import ContinuationQueue
        from sodbreak.models.cycle import AskKind

        code, out, _ = run(
            capsys, "ask", "--cycle", CYCLE_ID, "--kind", "report", "--message", "write it up"
        )
        assert code == EXIT_OK
        assert "report ask" in out
        found = ContinuationQueue(records=seeded).for_cycle(CYCLE_ID)
        assert len(found) == 1
        assert found[0].kind is AskKind.REPORT
        assert found[0].asked_by.startswith("cli:")

    def test_the_kind_defaults_to_a_turn(
        self, seeded: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from sodbreak.loop.continuations import ContinuationQueue
        from sodbreak.models.cycle import AskKind

        run(capsys, "ask", "--cycle", CYCLE_ID, "--message", "fix it")
        assert ContinuationQueue(records=seeded).for_cycle(CYCLE_ID)[0].kind is AskKind.TURN

    def test_an_unknown_kind_is_refused_at_parse_time(self, no_config_file: Path) -> None:
        with pytest.raises(SystemExit):
            cycle_cmd.get_argparse().parse_args(["ask", "--cycle", "x", "--kind", "dance"])

    def test_a_second_waiting_ask_is_one_line(
        self, seeded: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        run(capsys, "ask", "--cycle", CYCLE_ID, "--message", "one")
        code, _, err = run(capsys, "ask", "--cycle", CYCLE_ID, "--message", "two")
        assert code == EXIT_USAGE
        assert "already waits" in err

    def test_an_unknown_cycle_is_one_line(
        self, seeded: MemoryRecordStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "ask", "--cycle", "cy-404", "--message", "x")
        assert code == EXIT_USAGE
        assert "no cycle" in err

    def test_ask_without_a_message_is_refused(
        self, no_config_file: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = run(capsys, "ask", "--cycle", CYCLE_ID)
        assert code == EXIT_USAGE
        assert "needs --message" in err
