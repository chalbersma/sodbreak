"""Score one target, or a set of targets, and store what the council produced.

:mod:`sodbreak.councils.session` runs the protocol and persists nothing. This module owns
the writes. It gathers the evidence, it decides whether a council has to run at all, it
runs the council, and it writes the records and the blobs.

**The verdict cache is the reason this module exists.** At maturity 10 about thirty targets
are active. Thirty targets times five members times two rounds is three hundred model calls
for one Improve stage, and the Observe stage repeats it. Most of those calls re-decide
something that did not change. So the assessor builds a cache key, compares it to the last
verdict, and copies the verdict forward on a match.

:func:`sodbreak.councils.cache.verdict_cache_key` builds that key. It covers the evidence,
the prompt text, the model behind each seat, and the council shape. A change to any one of
them is a different council or a different question, so it misses and the council runs.

Three rules keep the cache honest.

1. A cached verdict never counts toward a promotion streak. :meth:`Verdict.counts_toward_promotion`
   enforces that, and it rests on the ``cached`` flag this module sets.
2. The status gets recomputed on every copy. An exemption lapses with the calendar, not
   with the evidence, so a cached verdict can change status with no new judgment.
3. A verdict carrying no cache key misses. That spends one council run and reaches a fresh
   judgment, which is the safe direction to fail in.

The assessor holds the stores as optional. With no store it runs a full council and returns
the outcome in memory, which is what a sweep and most tests need.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError
from pydantic_ai.usage import UsageLimits

from sodbreak.config import CouncilShape
from sodbreak.councils.aggregate import status_for
from sodbreak.councils.cache import matches, verdict_cache_key
from sodbreak.councils.evidence import EvidencePack, Gatherer, LocalGatherer
from sodbreak.councils.session import DEFAULT_CONCURRENCY, CouncilOutcome, CouncilSession
from sodbreak.llm.registry import ModelRegistry
from sodbreak.logging import get_logger
from sodbreak.models.council import Verdict
from sodbreak.models.score import Exemption
from sodbreak.models.target import Target
from sodbreak.models.usage import Usage
from sodbreak.storage.base import BlobStore, Record, RecordKind, RecordStore
from sodbreak.storage.keys import (
    ballot_key,
    council_key,
    evidence_blob_key,
    target_state_key,
    transcript_blob_key,
    verdict_key,
)

__all__ = ["AssessmentResult", "Assessor", "council_id_for"]

LOGGER = get_logger(__name__)

#: The partition every standalone run writes under. A run outside a cycle still needs a
#: transcript key, and this keeps those transcripts in one place.
STANDALONE = "standalone"


def council_id_for(
    cycle_id: str,
    target_id: str,
    *,
    shape_name: str = "default",
    attempt: int = 0,
) -> str:
    """Build the council id for one target in one cycle.

    The id is deterministic, so a rerun of one cycle overwrites its own records rather
    than adding a second set. The shape name joins the id only when it differs from the
    default, because a sweep runs many shapes against one target and each needs its own
    transcript. The attempt counter does the same job for a repeat run of one shape, which
    is how the noise check measures variance.

    :param cycle_id: The cycle this runs inside. Empty means a standalone run.
    :param target_id: The target under judgment.
    :param shape_name: The key under ``[council]``.
    :param attempt: A repeat counter. Zero leaves the id unchanged.
    :returns: The council id.
    """
    chunks = [cycle_id or STANDALONE, target_id]
    if shape_name != "default":
        chunks.append(shape_name)
    if attempt:
        chunks.append(f"r{attempt}")
    return "-".join(chunks)


@dataclass(slots=True)
class AssessmentResult:
    """One target's verdict, and what produced it.

    :ivar verdict: The recorded judgment. A cached verdict carries ``cached`` as True.
    :ivar pack: The evidence pack the council read.
    :ivar outcome: The full council outcome. ``None`` on a cache hit, because no council
        ran.
    :ivar transcript_key: The blob key holding the transcript. Empty with no blob store.
    :ivar evidence_key: The blob key holding the evidence pack. Empty with no blob store.
    """

    verdict: Verdict
    pack: EvidencePack
    outcome: CouncilOutcome | None = None
    transcript_key: str = ""
    evidence_key: str = ""

    @property
    def cached(self) -> bool:
        """Report whether this verdict came from the cache.

        :returns: True when no council ran.
        """
        return self.verdict.cached

    @property
    def failures(self) -> list[str]:
        """List the member failures the council recorded.

        :returns: One line per failure. Empty on a cache hit.
        """
        return list(self.outcome.failures) if self.outcome else []

    @property
    def usage(self) -> Usage:
        """Return what this assessment cost.

        :returns: The verdict usage. A cache hit reports zeros.
        """
        return self.verdict.usage


class Assessor:
    """Run assessment councils and store what they produce.

    One assessor serves a whole stage. It is reusable across targets, and
    :meth:`assess_many` runs several councils at once.
    """

    def __init__(
        self,
        *,
        shape: CouncilShape,
        registry: ModelRegistry,
        records: RecordStore | None = None,
        blobs: BlobStore | None = None,
        gatherer: Gatherer | None = None,
        project_id: str = "sodbreak",
        cycle_id: str = "",
        shape_name: str = "default",
        pass_level: int = 4,
        use_cache: bool = True,
        rotation: int = 0,
        usage_limits: UsageLimits | None = None,
        concurrency: int = DEFAULT_CONCURRENCY,
    ) -> None:
        """Set up the assessor.

        :param shape: The council shape every council in this stage uses.
        :param registry: The role to model mapping.
        :param records: The record store. ``None`` keeps everything in memory.
        :param blobs: The blob store for the transcripts and the evidence packs.
        :param gatherer: The evidence gatherer. Defaults to :class:`LocalGatherer`.
        :param project_id: The project the target state belongs to.
        :param cycle_id: The cycle this runs inside. Empty means a standalone run.
        :param shape_name: The key under ``[council]``, recorded on each run.
        :param pass_level: The rubric level that counts as a pass.
        :param use_cache: Allow a cache hit. The sweep always passes False.
        :param rotation: The seat counter the rotating election strategy reads.
        :param usage_limits: The per call limits every member inherits.
        :param concurrency: How many councils and members run at once.
        """
        self.shape = shape
        self.registry = registry
        self.records = records
        self.blobs = blobs
        self.gatherer = gatherer or LocalGatherer()
        self.project_id = project_id
        self.cycle_id = cycle_id
        self.shape_name = shape_name
        self.pass_level = pass_level
        self.use_cache = use_cache
        self.rotation = rotation
        self.usage_limits = usage_limits
        self.concurrency = concurrency

    def last_verdict(self, target_id: str) -> Verdict | None:
        """Read the last recorded verdict for one target.

        The target state record holds it, so this is one read per target rather than a
        scan of every cycle. A record the current model rejects returns ``None``, which
        makes the council run again. That is the safe direction, because a stale schema
        must not become a stale score.

        :param target_id: The target id.
        :returns: The verdict, or ``None`` when none is recorded.
        """
        if self.records is None:
            return None
        pk, sk = target_state_key(self.project_id, target_id)
        record = self.records.get(pk, sk)
        if record is None:
            return None
        try:
            return Verdict.model_validate(record.data)
        except ValidationError:
            LOGGER.warning(
                "the stored verdict for %s does not match the current model, so the "
                "council will run again",
                target_id,
            )
            return None

    async def assess(
        self,
        target: Target,
        root: Path,
        *,
        previous: Verdict | None = None,
        exemption: Exemption | None = None,
        attempt: int = 0,
    ) -> AssessmentResult:
        """Score one target against one tree.

        :param target: The target under judgment.
        :param root: The tree to gather evidence from.
        :param previous: The last verdict. Pass ``None`` to read it from the store.
        :param exemption: An approved exemption for this target.
        :param attempt: A repeat counter, for the noise check.
        :returns: The verdict and what produced it.
        """
        pack = self.gatherer.gather(target, root)
        if previous is None:
            previous = self.last_verdict(target.id)

        cached = self._cache_hit(pack, previous)
        if cached is not None:
            LOGGER.info("target %s hit the verdict cache at level %s", target.id, cached.level)
            self._store_verdict(cached)
            return AssessmentResult(
                verdict=cached,
                pack=pack,
                transcript_key=cached.transcript_key,
            )

        council_id = council_id_for(
            self.cycle_id,
            target.id,
            shape_name=self.shape_name,
            attempt=attempt,
        )
        session = CouncilSession(
            council_id=council_id,
            target=target,
            pack=pack,
            shape=self.shape,
            registry=self.registry,
            pass_level=self.pass_level,
            cycle_id=self.cycle_id,
            shape_name=self.shape_name,
            previous=previous,
            exemption=exemption,
            rotation=self.rotation,
            usage_limits=self.usage_limits,
            concurrency=self.concurrency,
            project_id=self.project_id,
        )
        outcome = await session.run()
        return self._store_outcome(outcome, pack)

    async def assess_many(
        self,
        targets: list[Target],
        root: Path,
        *,
        exemptions: dict[str, Exemption] | None = None,
    ) -> list[AssessmentResult]:
        """Score several targets against one tree.

        The councils run at once, up to :attr:`concurrency`. The results come back in the
        order the targets arrived, so a caller can zip them against its own list.

        :param targets: The active targets.
        :param root: The tree to gather evidence from.
        :param exemptions: Approved exemptions, keyed by target id.
        :returns: One result per target, in the order of ``targets``.
        """
        approved = exemptions or {}
        limit = asyncio.Semaphore(self.concurrency)

        async def one(target: Target) -> AssessmentResult:
            """Score one target under the concurrency limit.

            :param target: The target under judgment.
            :returns: The result.
            """
            async with limit:
                return await self.assess(target, root, exemption=approved.get(target.id))

        return list(await asyncio.gather(*(one(target) for target in targets)))

    def _cache_hit(self, pack: EvidencePack, previous: Verdict | None) -> Verdict | None:
        """Copy the previous verdict forward when the same council would say the same thing.

        The key covers more than the evidence. A reworded persona, a swapped model, or a
        changed shape all miss, because each one is a different council rather than the same
        council reading the same files. :mod:`sodbreak.councils.cache` holds the reasoning.

        The status gets recomputed rather than copied, because an exemption lapses with
        the calendar. The usage resets to zero, because this cycle spent nothing.

        :param pack: The pack this cycle gathered.
        :param previous: The last verdict, when one exists.
        :returns: The copied verdict, or ``None`` when the council has to run.
        """
        if not (self.use_cache and self.shape.cache_verdicts):
            return None
        if previous is None:
            return None
        current = verdict_cache_key(pack, shape=self.shape, registry=self.registry)
        if not matches(previous.cache_key, current):
            return None
        status = status_for(previous.level, self.pass_level, previous.exemption)
        return previous.model_copy(
            update={
                "cycle_id": self.cycle_id,
                "status": status,
                "cached": True,
                "usage": Usage(),
                "created_at": dt.datetime.now(dt.UTC),
            }
        )

    def _store_outcome(self, outcome: CouncilOutcome, pack: EvidencePack) -> AssessmentResult:
        """Write everything one council run produced.

        The transcript key lands on the verdict before the verdict record gets written, so
        a reader holding the verdict can find the transcript in one hop.

        :param outcome: What the council produced.
        :param pack: The evidence pack the council read.
        :returns: The result, carrying the keys that got written.
        """
        cycle = self.cycle_id or STANDALONE
        transcript_key = transcript_blob_key(cycle, outcome.run.council_id)
        evidence_key = evidence_blob_key(cycle, outcome.verdict.target_id)
        if self.blobs is not None:
            self.blobs.put_text(
                transcript_key,
                outcome.transcript_jsonl(),
                content_type="application/x-ndjson",
            )
            self.blobs.put_text(
                evidence_key,
                pack.model_dump_json(indent=2),
                content_type="application/json",
            )
            outcome.verdict.transcript_key = transcript_key
        else:
            transcript_key = ""
            evidence_key = ""

        if self.records is not None:
            self._store_run(self.records, outcome)
            self._store_verdict(outcome.verdict)
        return AssessmentResult(
            verdict=outcome.verdict,
            pack=pack,
            outcome=outcome,
            transcript_key=transcript_key,
            evidence_key=evidence_key,
        )

    def _store_run(self, records: RecordStore, outcome: CouncilOutcome) -> None:
        """Write the run record and one record per ballot.

        The store arrives as a parameter rather than through ``self``, because the caller
        has already checked that one exists.

        :param records: The record store to write to.
        :param outcome: What the council produced.
        """
        pk, sk = council_key(outcome.run.council_id)
        records.put(
            Record(
                pk=pk,
                sk=sk,
                kind=RecordKind.COUNCIL,
                data=outcome.run.model_dump(mode="json"),
            )
        )
        for ballot in outcome.ballots:
            ballot_pk, ballot_sk = ballot_key(
                outcome.run.council_id, ballot.round, ballot.member_id
            )
            records.put(
                Record(
                    pk=ballot_pk,
                    sk=ballot_sk,
                    kind=RecordKind.BALLOT,
                    data=ballot.model_dump(mode="json"),
                )
            )

    def _store_verdict(self, verdict: Verdict) -> None:
        """Write the verdict to the cycle partition and to the target state.

        The cycle copy is the audit trail, and it stays. The target state copy is what the
        next cycle's cache lookup reads, so it holds the latest verdict only.

        :param verdict: The verdict to write.
        """
        if self.records is None:
            return
        data = verdict.model_dump(mode="json")
        cycle_pk, cycle_sk = verdict_key(self.cycle_id or STANDALONE, verdict.target_id)
        self.records.put(
            Record(
                pk=cycle_pk,
                sk=cycle_sk,
                kind=RecordKind.VERDICT,
                data=data,
                status=str(verdict.status),
            )
        )
        state_pk, state_sk = target_state_key(self.project_id, verdict.target_id)
        self.records.put(
            Record(
                pk=state_pk,
                sk=state_sk,
                kind=RecordKind.TARGET_STATE,
                data=data,
                status=str(verdict.status),
            )
        )
