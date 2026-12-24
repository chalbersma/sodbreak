"""Cover the assessor, and the verdict cache above all.

The cache is the component that decides whether a cycle costs thirty councils or three. So
every cache test proves the absence of a model call rather than reading a flag. Each one
swaps in :class:`BlockingRegistry` before the second pass. A council that ran would then
raise, because every member fails inside :func:`sodbreak.llm.agents.build_agent`.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest
from pydantic_ai.models.test import TestModel

from sodbreak.config import CouncilShape, ElectionStrategy
from sodbreak.councils.assessment import Assessor, council_id_for
from sodbreak.councils.cache import verdict_cache_key
from sodbreak.councils.evidence import LocalGatherer
from sodbreak.llm.registry import ModelRegistry, UnknownRoleError
from sodbreak.models.council import Verdict
from sodbreak.models.score import ComplianceStatus, Exemption
from sodbreak.models.target import EvidenceSpec, Target
from sodbreak.models.usage import Usage
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import (
    ballot_key,
    council_key,
    target_state_key,
    verdict_key,
)
from sodbreak.storage.memory import MemoryBlobStore, MemoryRecordStore

FAST = "councilor.fast"

SHAPE = CouncilShape(
    members=2,
    rounds=1,
    election=ElectionStrategy.MEDIAN_BALLOT,
    control_member=False,
    model_mix=[FAST],
)


def make_target(target_id: str = "demo-target") -> Target:
    """Build a target that reads the Python files under ``src``.

    :param target_id: The target id.
    :returns: The target.
    """
    return Target(
        id=target_id,
        title="A demo target",
        description="Scores a demo tree.",
        maturity=1,
        evidence=EvidenceSpec(globs=["src/*.py"]),
        rubric={1: "nothing", 2: "a little", 3: "some", 4: "most", 5: "all"},
        body="Look for a configured logger.",
    )


def working() -> ModelRegistry:
    """Build a registry that answers every council call.

    :returns: The registry.
    """
    return ModelRegistry(test_models={FAST: TestModel()})


class BlockingRegistry(ModelRegistry):
    """A registry that resolves every role and still refuses to build a model.

    An empty registry used to prove the absence of a model call. The verdict cache key now
    covers the model behind each seat, so an empty registry would miss the cache for the
    wrong reason and the test would prove nothing.

    This registry resolves exactly what :func:`working` resolves, so the cache key matches.
    It raises the moment a council asks for a model, so a council that ran fails loudly.
    """

    def model_for(self, role: str) -> object:
        """Refuse to build a model for any role.

        :param role: The role the council asked for.
        :raises UnknownRoleError: Always. A cache hit never reaches this method.
        :returns: Never returns.
        """
        raise UnknownRoleError(f"role {role!r} must not reach a model in this test")


def blocking() -> BlockingRegistry:
    """Build the registry the cache tests use for their second pass.

    :returns: The registry.
    """
    return BlockingRegistry(test_models={FAST: TestModel()})


def key_for(target: Target, tree: Path, *, shape: CouncilShape = SHAPE) -> str:
    """Return the cache key one council shape would write for one tree.

    A test that plants a previous verdict has to plant a matching key. The key covers more
    than the pack digest, so it cannot be written by hand.

    :param target: The target under judgment.
    :param tree: The tree to gather evidence from.
    :param shape: The council shape that would run.
    :returns: The key.
    """
    pack = LocalGatherer().gather(target, tree)
    return verdict_cache_key(pack, shape=shape, registry=working())


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """Build a small tree to gather evidence from.

    :param tmp_path: The pytest temporary directory.
    :returns: The tree root.
    """
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("import logging\nlogger = logging.getLogger()\n")
    return tmp_path


def assessor(
    *,
    records: MemoryRecordStore | None = None,
    blobs: MemoryBlobStore | None = None,
    registry: ModelRegistry | None = None,
    shape: CouncilShape = SHAPE,
    cycle_id: str = "cycle-1",
    use_cache: bool = True,
    shape_name: str = "default",
) -> Assessor:
    """Build an assessor over the shared shape.

    :param records: The record store, when the test needs one.
    :param blobs: The blob store, when the test needs one.
    :param registry: The role to model mapping. Defaults to a working one.
    :param shape: The council shape.
    :param cycle_id: The cycle id.
    :param use_cache: Allow a cache hit.
    :param shape_name: The shape name, which reaches the council id.
    :returns: The assessor.
    """
    return Assessor(
        shape=shape,
        registry=registry if registry is not None else working(),
        records=records,
        blobs=blobs,
        gatherer=LocalGatherer(),
        project_id="sodbreak",
        cycle_id=cycle_id,
        shape_name=shape_name,
        use_cache=use_cache,
    )


class TestTheCouncilId:
    """Build one id per target per cycle."""

    def test_a_cycle_run_names_the_cycle_and_the_target(self) -> None:
        """A rerun of one cycle then overwrites its own records rather than adding more."""
        assert council_id_for("cycle-1", "owasp-a03-injection") == "cycle-1-owasp-a03-injection"

    def test_a_standalone_run_says_so(self) -> None:
        """A council run outside a cycle still needs a transcript key."""
        assert council_id_for("", "demo-target") == "standalone-demo-target"

    def test_a_named_shape_joins_the_id(self) -> None:
        """A sweep runs many shapes against one target, and each needs its own transcript."""
        assert council_id_for("sweep", "t", shape_name="wide") == "sweep-t-wide"

    def test_a_repeat_attempt_joins_the_id(self) -> None:
        """The noise check runs one shape five times and reads the variance."""
        assert council_id_for("sweep", "t", attempt=3) == "sweep-t-r3"


class TestAssessingWithNoStore:
    """The sweep and most tests run this way."""

    async def test_the_verdict_comes_back_with_the_pack(self, tree: Path) -> None:
        """A caller with no store still gets everything the council produced."""
        result = await assessor().assess(make_target(), tree)
        assert result.verdict.target_id == "demo-target"
        assert result.verdict.cycle_id == "cycle-1"
        assert result.outcome is not None
        assert result.pack.files[0].path == "src/app.py"
        assert result.cached is False
        assert result.failures == []
        assert result.usage.requests > 0

    def test_no_store_records_no_previous_verdict(self, tree: Path) -> None:
        """So the cache lookup reports a miss rather than raising."""
        assert assessor().last_verdict("demo-target") is None

    async def test_no_blob_store_leaves_the_keys_empty(self, tree: Path) -> None:
        """An empty key says "nothing was written", which a reader can act on."""
        result = await assessor().assess(make_target(), tree)
        assert result.transcript_key == ""
        assert result.evidence_key == ""
        assert result.verdict.transcript_key == ""

    async def test_the_evidence_hash_reaches_the_verdict(self, tree: Path) -> None:
        """The next cycle's cache lookup rests on this field."""
        result = await assessor().assess(make_target(), tree)
        assert result.verdict.evidence_hash == result.pack.digest()


class TestAssessingWithBothStores:
    """The Improve and Observe stages run this way."""

    @pytest.fixture
    def stores(self) -> tuple[MemoryRecordStore, MemoryBlobStore]:
        """Build one record store and one blob store.

        :returns: The two stores.
        """
        return MemoryRecordStore(), MemoryBlobStore()

    async def test_the_transcript_lands_as_json_lines(
        self, tree: Path, stores: tuple[MemoryRecordStore, MemoryBlobStore]
    ) -> None:
        """The web UI streams this file, so one event has to stay one line."""
        records, blobs = stores
        result = await assessor(records=records, blobs=blobs).assess(make_target(), tree)
        assert result.transcript_key == "transcripts/cycle-1/cycle-1-demo-target.jsonl"
        text = blobs.get_text(result.transcript_key)
        assert blobs.content_type(result.transcript_key) == "application/x-ndjson"
        assert all(json.loads(line) for line in text.splitlines())

    async def test_the_verdict_points_at_its_own_transcript(
        self, tree: Path, stores: tuple[MemoryRecordStore, MemoryBlobStore]
    ) -> None:
        """A reader holding the verdict then finds the transcript in one hop."""
        records, blobs = stores
        result = await assessor(records=records, blobs=blobs).assess(make_target(), tree)
        assert result.verdict.transcript_key == result.transcript_key
        stored = records.get(*verdict_key("cycle-1", "demo-target"))
        assert stored is not None
        assert stored.data["transcript_key"] == result.transcript_key

    async def test_the_evidence_pack_lands_as_json(
        self, tree: Path, stores: tuple[MemoryRecordStore, MemoryBlobStore]
    ) -> None:
        """A reviewer disputing a verdict needs the exact input the council read."""
        records, blobs = stores
        result = await assessor(records=records, blobs=blobs).assess(make_target(), tree)
        assert result.evidence_key == "evidence/cycle-1/demo-target.json"
        payload = json.loads(blobs.get_text(result.evidence_key))
        assert payload["files"][0]["path"] == "src/app.py"
        assert blobs.content_type(result.evidence_key) == "application/json"

    async def test_every_ballot_gets_its_own_record(
        self, tree: Path, stores: tuple[MemoryRecordStore, MemoryBlobStore]
    ) -> None:
        """A sweep reads the ballots, not the verdict, so they have to survive the run."""
        records, blobs = stores
        result = await assessor(records=records, blobs=blobs).assess(make_target(), tree)
        assert result.outcome is not None
        for ballot in result.outcome.ballots:
            stored = records.get(*ballot_key("cycle-1-demo-target", 1, ballot.member_id))
            assert stored is not None
            assert stored.kind is RecordKind.BALLOT
            assert stored.data["level"] == ballot.level

    async def test_the_run_record_lands_under_the_council(
        self, tree: Path, stores: tuple[MemoryRecordStore, MemoryBlobStore]
    ) -> None:
        """The dashboard lists runs from this record."""
        records, blobs = stores
        await assessor(records=records, blobs=blobs).assess(make_target(), tree)
        stored = records.get(*council_key("cycle-1-demo-target"))
        assert stored is not None
        assert stored.kind is RecordKind.COUNCIL
        assert stored.data["shape_name"] == "default"

    async def test_the_verdict_lands_twice(
        self, tree: Path, stores: tuple[MemoryRecordStore, MemoryBlobStore]
    ) -> None:
        """The cycle copy is the audit trail. The target state copy is the cache lookup."""
        records, blobs = stores
        result = await assessor(records=records, blobs=blobs).assess(make_target(), tree)
        cycle_copy = records.get(*verdict_key("cycle-1", "demo-target"))
        state_copy = records.get(*target_state_key("sodbreak", "demo-target"))
        assert cycle_copy is not None
        assert state_copy is not None
        assert cycle_copy.kind is RecordKind.VERDICT
        assert state_copy.kind is RecordKind.TARGET_STATE
        assert state_copy.status == str(result.verdict.status)
        assert state_copy.data["level"] == result.verdict.level

    async def test_the_stored_verdict_reads_back(
        self, tree: Path, stores: tuple[MemoryRecordStore, MemoryBlobStore]
    ) -> None:
        """The cache lookup validates this record, so a round trip has to hold."""
        records, blobs = stores
        target = make_target()
        result = await assessor(records=records, blobs=blobs).assess(target, tree)
        again = assessor(records=records, blobs=blobs).last_verdict(target.id)
        assert again is not None
        assert again.evidence_hash == result.verdict.evidence_hash

    async def test_a_standalone_run_writes_under_standalone(
        self, tree: Path, stores: tuple[MemoryRecordStore, MemoryBlobStore]
    ) -> None:
        """A council run outside a cycle still has to land somewhere findable."""
        records, blobs = stores
        result = await assessor(records=records, blobs=blobs, cycle_id="").assess(
            make_target(), tree
        )
        assert result.transcript_key == "transcripts/standalone/standalone-demo-target.jsonl"
        assert records.get(*verdict_key("standalone", "demo-target")) is not None

    async def test_a_record_store_alone_writes_no_blob(self, tree: Path) -> None:
        """A caller may hold records and no object storage, and the records still land."""
        records = MemoryRecordStore()
        result = await assessor(records=records).assess(make_target(), tree)
        assert result.transcript_key == ""
        assert records.get(*verdict_key("cycle-1", "demo-target")) is not None


class TestTheVerdictCache:
    """The component that decides whether a cycle costs thirty councils or three."""

    async def test_an_unchanged_tree_makes_no_model_call(self, tree: Path) -> None:
        """A blocking registry proves it. A council that ran would raise."""
        records, blobs = MemoryRecordStore(), MemoryBlobStore()
        target = make_target()
        first = await assessor(records=records, blobs=blobs).assess(target, tree)
        second = await assessor(records=records, blobs=blobs, registry=blocking()).assess(
            target, tree
        )
        assert second.cached is True
        assert second.outcome is None
        assert second.verdict.level == first.verdict.level
        assert second.verdict.usage == Usage()
        assert second.verdict.counts_toward_promotion() is False

    async def test_the_cached_verdict_keeps_the_original_transcript(self, tree: Path) -> None:
        """It rests on that council, so pointing anywhere else would misreport it."""
        records, blobs = MemoryRecordStore(), MemoryBlobStore()
        target = make_target()
        first = await assessor(records=records, blobs=blobs).assess(target, tree)
        second = await assessor(records=records, blobs=blobs, registry=blocking()).assess(
            target, tree
        )
        assert second.transcript_key == first.transcript_key
        assert second.verdict.council_id == first.verdict.council_id

    async def test_a_changed_file_runs_the_council_again(self, tree: Path) -> None:
        """A stale score on a changed file is the failure the hash exists to prevent."""
        records, blobs = MemoryRecordStore(), MemoryBlobStore()
        target = make_target()
        first = await assessor(records=records, blobs=blobs).assess(target, tree)
        (tree / "src" / "app.py").write_text("x = 1\n")
        second = await assessor(records=records, blobs=blobs).assess(target, tree)
        assert second.cached is False
        assert second.verdict.evidence_hash != first.verdict.evidence_hash

    async def test_no_cache_forces_a_fresh_run(self, tree: Path) -> None:
        """The sweep always passes this, because a cached row would measure nothing."""
        records, blobs = MemoryRecordStore(), MemoryBlobStore()
        target = make_target()
        await assessor(records=records, blobs=blobs).assess(target, tree)
        second = await assessor(records=records, blobs=blobs, use_cache=False).assess(target, tree)
        assert second.cached is False
        assert second.outcome is not None

    async def test_a_shape_may_turn_the_cache_off(self, tree: Path) -> None:
        """The shape carries the switch, so one council family can opt out."""
        records, blobs = MemoryRecordStore(), MemoryBlobStore()
        shape = SHAPE.model_copy(update={"cache_verdicts": False})
        target = make_target()
        await assessor(records=records, blobs=blobs, shape=shape).assess(target, tree)
        second = await assessor(records=records, blobs=blobs, shape=shape).assess(target, tree)
        assert second.cached is False

    async def test_a_previous_verdict_with_no_key_misses(self, tree: Path) -> None:
        """A verdict written before the key shipped must not match everything."""
        previous = Verdict(target_id="demo-target", council_id="c0", level=2)
        result = await assessor().assess(make_target(), tree, previous=previous)
        assert result.cached is False

    async def test_a_reworded_prompt_runs_the_council_again(self, tree: Path) -> None:
        """A reworded persona is a different member, so a copied verdict would be stale."""
        target = make_target()
        previous = Verdict(
            target_id="demo-target",
            council_id="c0",
            level=2,
            cache_key=verdict_cache_key(
                LocalGatherer().gather(target, tree),
                shape=SHAPE,
                registry=working(),
                prompts_digest="a-reworded-library",
            ),
        )
        result = await assessor().assess(target, tree, previous=previous)
        assert result.cached is False

    async def test_a_changed_model_mix_runs_the_council_again(self, tree: Path) -> None:
        """A council of different models is a different council, whatever it read."""
        target = make_target()
        previous = Verdict(
            target_id="demo-target",
            council_id="c0",
            level=2,
            cache_key=key_for(
                target,
                tree,
                shape=SHAPE.model_copy(update={"model_mix": ["councilor.deep"]}),
            ),
        )
        result = await assessor().assess(target, tree, previous=previous)
        assert result.cached is False

    async def test_a_changed_shape_runs_the_council_again(self, tree: Path) -> None:
        """Two rounds of discussion may settle somewhere one round did not."""
        target = make_target()
        previous = Verdict(
            target_id="demo-target",
            council_id="c0",
            level=2,
            cache_key=key_for(target, tree, shape=SHAPE.model_copy(update={"rounds": 2})),
        )
        result = await assessor().assess(target, tree, previous=previous)
        assert result.cached is False

    async def test_the_cached_status_follows_the_calendar(self, tree: Path) -> None:
        """An exemption lapses with the date, not with the evidence."""
        target = make_target()
        key = key_for(target, tree)
        lapsed = Exemption(
            reason="the vendor cannot support it yet",
            approved_by="a-human",
            until=dt.date(2020, 1, 1),
        )
        previous = Verdict(
            target_id="demo-target",
            council_id="c0",
            level=1,
            status=ComplianceStatus.EXEMPT,
            cache_key=key,
            exemption=lapsed,
        )
        result = await assessor().assess(make_target(), tree, previous=previous)
        assert result.cached is True
        assert result.verdict.status is ComplianceStatus.FAIL

    async def test_an_active_exemption_survives_the_copy(self, tree: Path) -> None:
        """That is what the exempt state is for."""
        target = make_target()
        key = key_for(target, tree)
        active = Exemption(reason="a reason", approved_by="a-human", until=None)
        previous = Verdict(
            target_id="demo-target",
            council_id="c0",
            level=1,
            cache_key=key,
            exemption=active,
        )
        result = await assessor().assess(make_target(), tree, previous=previous)
        assert result.verdict.status is ComplianceStatus.EXEMPT

    async def test_the_cached_verdict_joins_the_new_cycle(self, tree: Path) -> None:
        """The scorecard reads one cycle, so a copy has to carry the new cycle id."""
        records = MemoryRecordStore()
        target = make_target()
        key = key_for(target, tree)
        previous = Verdict(target_id="demo-target", council_id="c0", level=3, cache_key=key)
        result = await assessor(records=records, cycle_id="cycle-9").assess(
            target, tree, previous=previous
        )
        assert result.verdict.cycle_id == "cycle-9"
        assert records.get(*verdict_key("cycle-9", "demo-target")) is not None


class TestReadingTheLastVerdict:
    """One read per target, from the target state record."""

    def test_no_record_reads_as_nothing(self) -> None:
        """A first cycle has nothing recorded, and that is not an error."""
        assert assessor(records=MemoryRecordStore()).last_verdict("demo-target") is None

    def test_a_record_the_model_rejects_reads_as_nothing(self) -> None:
        """A stale schema must not become a stale score, so the council runs again."""
        records = MemoryRecordStore()
        pk, sk = target_state_key("sodbreak", "demo-target")
        records.put(
            Record(
                pk=pk,
                sk=sk,
                kind=RecordKind.TARGET_STATE,
                data={"level": "not a level"},
            )
        )
        assert assessor(records=records).last_verdict("demo-target") is None

    async def test_a_rejected_record_runs_the_council(self, tree: Path) -> None:
        """The safe direction. A fresh judgment costs calls, a stale one costs trust."""
        records = MemoryRecordStore()
        pk, sk = target_state_key("sodbreak", "demo-target")
        records.put(Record(pk=pk, sk=sk, kind=RecordKind.TARGET_STATE, data={"bad": 1}))
        result = await assessor(records=records).assess(make_target(), tree)
        assert result.cached is False


class TestAssessingSeveralTargets:
    """The Improve stage scores every active target."""

    async def test_the_results_arrive_in_the_order_of_the_targets(self, tree: Path) -> None:
        """The councils run at once, so the order cannot come from the completion order."""
        targets = [make_target(f"target-{index}") for index in range(3)]
        results = await assessor().assess_many(targets, tree)
        assert [item.verdict.target_id for item in results] == [
            "target-0",
            "target-1",
            "target-2",
        ]

    async def test_each_target_gets_its_own_council(self, tree: Path) -> None:
        """Two targets reading one file still need two verdicts."""
        records, blobs = MemoryRecordStore(), MemoryBlobStore()
        targets = [make_target("target-a"), make_target("target-b")]
        await assessor(records=records, blobs=blobs).assess_many(targets, tree)
        assert blobs.exists("transcripts/cycle-1/cycle-1-target-a.jsonl")
        assert blobs.exists("transcripts/cycle-1/cycle-1-target-b.jsonl")

    async def test_an_exemption_reaches_its_own_target(self, tree: Path) -> None:
        """An exemption belongs to one target, and a mix up would hide a real failure."""
        targets = [make_target("target-a"), make_target("target-b")]
        exempt = Exemption(reason="a reason", approved_by="a-human", until=None)
        results = await assessor().assess_many(targets, tree, exemptions={"target-a": exempt})
        statuses = {item.verdict.target_id: item.verdict.status for item in results}
        assert statuses["target-a"] is ComplianceStatus.EXEMPT
        assert statuses["target-b"] is not ComplianceStatus.EXEMPT

    async def test_no_target_runs_no_council(self, tree: Path) -> None:
        """A project at maturity 1 with every target retired is a real state."""
        assert await assessor(registry=blocking()).assess_many([], tree) == []
