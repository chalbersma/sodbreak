"""Run one council through the six-step protocol.

The protocol is fixed. The shape is configuration.

1. **Brief.** Every member reads one evidence pack.
2. **Round one.** Each member writes a ballot alone and sees no other ballot.
3. **Discussion rounds.** Each member reads the other ballots with the author names
   removed. The control member skips this step.
4. **Nomination.** The members vote for a president, when the strategy holds a vote.
5. **Election.** :mod:`sodbreak.councils.election` picks the president.
6. **Verdict.** The president writes the rationale. :mod:`sodbreak.councils.aggregate`
   sets the recorded level.

This module runs the protocol and records it. It persists nothing. The caller owns the
stores, so a test runs a full council with no store at all, and
:mod:`sodbreak.councils.assessment` owns the writes.

**A failed member does not fail the council.** A model that times out, or that returns an
output the schema rejects twice, drops out and the council continues with the remaining
ballots. The failure lands in :attr:`CouncilOutcome.failures`, and the sweep reports it. A
council that lost half its members is still worth reading, and a run that raised would
throw away the ballots that did arrive.

**Every step appends a transcript event.** One council writes one JSON Lines file, and one
line per event keeps the file appendable while the council runs. So the web UI can stream
a running council instead of waiting for it.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import time
from collections import Counter
from dataclasses import dataclass, field

from pydantic_ai.usage import UsageLimits

from sodbreak.config import CouncilShape
from sodbreak.councils.aggregate import build_verdict, final_round, median_level
from sodbreak.councils.cache import verdict_cache_key
from sodbreak.councils.election import ElectionResult, elect, needs_nominations
from sodbreak.councils.evidence import EvidencePack
from sodbreak.councils.member import (
    BallotDraft,
    Member,
    NominationDraft,
    VerdictDraft,
    brief_prompt,
    build_members,
    discussion_prompt,
    nomination_prompt,
    to_ballot,
    verdict_prompt,
)
from sodbreak.llm.agents import AgentBuildError, build_agent, run_agent
from sodbreak.llm.registry import ModelRegistry
from sodbreak.models.council import (
    Ballot,
    Citation,
    CouncilRun,
    Nomination,
    TranscriptEvent,
    TranscriptEventType,
    Verdict,
)
from sodbreak.models.score import Direction, Exemption
from sodbreak.models.target import Target
from sodbreak.models.usage import Usage

__all__ = ["DEFAULT_CONCURRENCY", "CouncilOutcome", "CouncilSession"]

#: How many members call a model at once. Five members at once is the common case, and a
#: provider rate limit is the reason this is not unbounded.
DEFAULT_CONCURRENCY = 5


@dataclass(slots=True)
class CouncilOutcome:
    """Everything one council run produced.

    :ivar verdict: The recorded judgment.
    :ivar ballots: Every ballot, from every round.
    :ivar run: The run record the dashboard lists.
    :ivar events: The transcript, in order.
    :ivar election: Who won the presidency and how.
    :ivar failures: One line per member that could not produce a ballot.
    """

    verdict: Verdict
    ballots: list[Ballot]
    run: CouncilRun
    events: list[TranscriptEvent]
    election: ElectionResult | None = None
    failures: list[str] = field(default_factory=list)

    def transcript_jsonl(self) -> str:
        """Render the transcript as JSON Lines.

        :returns: One JSON object per line, with a trailing newline.
        """
        return "".join(f"{event.to_jsonl()}\n" for event in self.events)


class CouncilSession:
    """One council, one target, one evidence pack.

    Build one session per council run. The session holds the ballots as it goes, so it is
    not reusable and not thread safe.
    """

    def __init__(
        self,
        *,
        council_id: str,
        target: Target,
        pack: EvidencePack,
        shape: CouncilShape,
        registry: ModelRegistry,
        pass_level: int = 4,
        cycle_id: str = "",
        shape_name: str = "default",
        previous: Verdict | None = None,
        exemption: Exemption | None = None,
        rotation: int = 0,
        usage_limits: UsageLimits | None = None,
        concurrency: int = DEFAULT_CONCURRENCY,
        project_id: str = "",
    ) -> None:
        """Set up one council run.

        :param council_id: The id every ballot and every transcript line carries.
        :param target: The target under judgment.
        :param pack: The evidence pack. Every member reads this one instance.
        :param shape: The council shape. This is what a sweep varies.
        :param registry: The role to model mapping.
        :param pass_level: The rubric level that counts as a pass.
        :param cycle_id: The cycle this runs inside. Empty for a standalone run.
        :param shape_name: The key under ``[council]``, recorded on the run.
        :param previous: The last verdict for this target. The direction judgment needs it.
        :param exemption: A recorded decision to let this target fail.
        :param rotation: The seat the ``rotating`` election starts from.
        :param usage_limits: The per call ceiling. ``request_limit`` defaults to 50 inside
            pydantic-ai even when the caller passes nothing, so set it on purpose.
        :param concurrency: How many members call a model at once.
        :param project_id: The project the run belongs to, recorded on the run so a page
            can check it. Empty for a standalone run outside any project.
        """
        self.council_id = council_id
        self.target = target
        self.pack = pack
        self.shape = shape
        self.registry = registry
        self.pass_level = pass_level
        self.cycle_id = cycle_id
        self.shape_name = shape_name
        self.project_id = project_id
        self.previous = previous
        self.exemption = exemption
        self.rotation = rotation
        self.usage_limits = usage_limits
        self.members: list[Member] = build_members(shape)
        self.ballots: list[Ballot] = []
        self.events: list[TranscriptEvent] = []
        self.failures: list[str] = []
        self.usage: Usage = Usage()
        self._gate = asyncio.Semaphore(max(1, concurrency))

    def cache_key(self) -> str:
        """Return the key a later cycle compares against this run.

        The key covers the evidence, the prompt text, the model behind each seat, and the
        shape. :mod:`sodbreak.councils.cache` says why each one belongs there.

        :returns: A hex sha256 digest.
        """
        return verdict_cache_key(self.pack, shape=self.shape, registry=self.registry)

    async def run(self) -> CouncilOutcome:
        """Run the whole protocol and return what it produced.

        :raises AgentBuildError: Every member failed, so no ballot exists to aggregate.
        :returns: The outcome.
        """
        started = dt.datetime.now(tz=dt.UTC)
        clock = time.monotonic()
        self._record(TranscriptEventType.BRIEF, payload=self._brief_payload())
        round_one = await self._first_round()
        if not round_one:
            raise AgentBuildError(
                f"every member of council {self.council_id!r} failed, so there is no ballot "
                f"to aggregate. First failure: {self.failures[0] if self.failures else 'none'}"
            )
        for number in range(2, self.shape.rounds + 1):
            await self._discussion_round(number)
        nominations = await self._nominations()
        result = elect(
            self.shape.election,
            ballots=self.ballots,
            nominations=nominations,
            rotation=self.rotation,
        )
        self._record(
            TranscriptEventType.ELECTION,
            payload={
                "president_id": result.president_id,
                "strategy": str(result.strategy),
                "reason": result.reason,
                "tally": result.tally,
                "runners_up": result.runners_up,
            },
        )
        draft = await self._verdict(result.president_id)
        verdict = build_verdict(
            target_id=self.target.id,
            council_id=self.council_id,
            ballots=self.ballots,
            round_one=round_one,
            aggregator=self.shape.aggregator,
            election=self.shape.election,
            pass_level=self.pass_level,
            president_id=result.president_id,
            president_draft_level=None if draft is None else draft.level,
            reason="" if draft is None else draft.reason,
            recommendations=[] if draft is None else list(draft.recommendations),
            citations=[] if draft is None else _citations(draft),
            direction=_direction(draft, self.ballots),
            cycle_id=self.cycle_id,
            evidence_hash=self.pack.digest(),
            cache_key=self.cache_key(),
            exemption=self.exemption,
        )
        verdict.usage = self.usage
        self._record(
            TranscriptEventType.VERDICT,
            member_id=result.president_id,
            payload={
                "level": verdict.level,
                "status": str(verdict.status),
                "direction": str(verdict.direction),
                "reason": verdict.reason,
                "recommendations": verdict.recommendations,
            },
        )
        for dissent in verdict.dissents:
            self._record(
                TranscriptEventType.DISSENT,
                member_id=dissent.member_id,
                payload={"level": dissent.level, "reason": dissent.reason},
            )
        finished = dt.datetime.now(tz=dt.UTC)
        return CouncilOutcome(
            verdict=verdict,
            ballots=list(self.ballots),
            run=CouncilRun(
                council_id=self.council_id,
                target_id=self.target.id,
                cycle_id=self.cycle_id,
                project_id=self.project_id,
                shape_name=self.shape_name,
                members=len(self.members),
                rounds=self.shape.rounds,
                model_mix=[member.role for member in self.members],
                control_member_id=next(
                    (member.id for member in self.members if member.is_control), None
                ),
                ballots=len(self.ballots),
                usage=self.usage,
                elapsed_seconds=time.monotonic() - clock,
                started_at=started,
                finished_at=finished,
            ),
            events=list(self.events),
            election=result,
            failures=list(self.failures),
        )

    async def _first_round(self) -> list[Ballot]:
        """Run round one, with every member alone.

        :returns: The ballots that arrived. A failed member is absent.
        """
        prompt = brief_prompt(self.target, self.pack, previous=self.previous)
        drafted = await asyncio.gather(
            *(self._ask_for_ballot(member, prompt) for member in self.members)
        )
        produced: list[Ballot] = []
        for member, draft, model in drafted:
            if draft is None:
                continue
            ballot = to_ballot(
                draft,
                member=member,
                council_id=self.council_id,
                target_id=self.target.id,
                round_number=1,
                model=model,
            )
            produced.append(ballot)
            self.ballots.append(ballot)
            self._record(
                TranscriptEventType.BALLOT,
                member_id=member.id,
                round=1,
                payload=_ballot_payload(ballot),
            )
        return produced

    async def _discussion_round(self, number: int) -> None:
        """Run one discussion round.

        The control member is absent from this step by design. It votes in round one and
        never reads the discussion, so its final ballot measures what the discussion did.

        :param number: The round, counting from one.
        """
        current = {ballot.member_id: ballot for ballot in final_round(self.ballots)}
        speakers = [
            member for member in self.members if not member.is_control and member.id in current
        ]
        if len(speakers) < 2:
            return
        prompts = {
            member.id: discussion_prompt(
                self.target,
                own=current[member.id],
                others=[ballot for member_id, ballot in current.items() if member_id != member.id],
                round_number=number,
            )
            for member in speakers
        }
        for member in speakers:
            self._record(
                TranscriptEventType.DISCUSSION,
                member_id=member.id,
                round=number,
                payload={"prompt_chars": len(prompts[member.id])},
            )
        drafted = await asyncio.gather(
            *(self._ask_for_ballot(member, prompts[member.id]) for member in speakers)
        )
        for member, draft, model in drafted:
            if draft is None:
                continue
            previous_level = current[member.id].level
            ballot = to_ballot(
                draft,
                member=member,
                council_id=self.council_id,
                target_id=self.target.id,
                round_number=number,
                model=model,
                revised_from=previous_level,
            )
            self.ballots.append(ballot)
            event = (
                TranscriptEventType.REVISION if ballot.is_revision() else TranscriptEventType.BALLOT
            )
            self._record(event, member_id=member.id, round=number, payload=_ballot_payload(ballot))

    async def _nominations(self) -> list[Nomination]:
        """Ask the members to vote for a president.

        Three of the four strategies read the existing ballots, so this step runs only for
        ``plurality`` and the other three cost no model call.

        :returns: The votes that arrived.
        """
        if not needs_nominations(self.shape.election):
            return []
        ballots = final_round(self.ballots)
        voters = [
            member
            for member in self.members
            if not member.is_control and any(ballot.member_id == member.id for ballot in ballots)
        ]
        results = await asyncio.gather(
            *(self._ask_for_nomination(member, ballots) for member in voters)
        )
        votes: list[Nomination] = []
        for member, draft in results:
            if draft is None:
                continue
            vote = Nomination(
                member_id=member.id,
                nominee_id=draft.nominee_id,
                reason=draft.reason,
            )
            votes.append(vote)
            self._record(
                TranscriptEventType.NOMINATION,
                member_id=member.id,
                payload={"nominee_id": vote.nominee_id, "reason": vote.reason},
            )
        return votes

    async def _verdict(self, president_id: str) -> VerdictDraft | None:
        """Ask the president to write the rationale.

        :param president_id: The elected member.
        :returns: The draft, or ``None`` when the call failed.
        """
        president = next((member for member in self.members if member.id == president_id), None)
        if president is None:  # pragma: no cover - the election only returns a seated member
            return None
        ballots = final_round(self.ballots)
        prompt = verdict_prompt(
            self.target,
            self.pack,
            ballots=ballots,
            median_level=median_level(ballots),
            previous=self.previous,
        )
        try:
            agent = build_agent(
                president.role,
                output_type=VerdictDraft,
                instructions=president.persona,
                registry=self.registry,
                name=f"{self.council_id}:{president.id}:verdict",
            )
            async with self._gate:
                run = await run_agent(
                    agent,
                    prompt,
                    role=president.role,
                    registry=self.registry,
                    usage_limits=self.usage_limits,
                )
        except Exception as exc:
            self.failures.append(f"{president.id} could not write the verdict: {exc}")
            return None
        self.usage = self.usage + run.usage
        return run.output

    async def _ask_for_ballot(
        self, member: Member, prompt: str
    ) -> tuple[Member, BallotDraft | None, str]:
        """Ask one member for one ballot.

        :param member: The member to ask.
        :param prompt: The prompt it reads.
        :returns: The member, the draft or ``None``, and the model that answered.
        """
        try:
            agent = build_agent(
                member.role,
                output_type=BallotDraft,
                instructions=member.persona,
                registry=self.registry,
                name=f"{self.council_id}:{member.id}",
            )
            async with self._gate:
                run = await run_agent(
                    agent,
                    prompt,
                    role=member.role,
                    registry=self.registry,
                    usage_limits=self.usage_limits,
                )
        except Exception as exc:
            self.failures.append(f"{member.id} ({member.role}) produced no ballot: {exc}")
            return member, None, ""
        self.usage = self.usage + run.usage
        return member, run.output, run.model

    async def _ask_for_nomination(
        self, member: Member, ballots: list[Ballot]
    ) -> tuple[Member, NominationDraft | None]:
        """Ask one member to nominate a president.

        :param member: The member to ask.
        :param ballots: The final round ballots.
        :returns: The member and the draft, or ``None`` when the call failed.
        """
        try:
            agent = build_agent(
                member.role,
                output_type=NominationDraft,
                instructions=member.persona,
                registry=self.registry,
                name=f"{self.council_id}:{member.id}:nomination",
            )
            async with self._gate:
                run = await run_agent(
                    agent,
                    nomination_prompt(self.target, ballots=ballots, own_id=member.id),
                    role=member.role,
                    registry=self.registry,
                    usage_limits=self.usage_limits,
                )
        except Exception as exc:
            self.failures.append(f"{member.id} cast no nomination: {exc}")
            return member, None
        self.usage = self.usage + run.usage
        return member, run.output

    def _brief_payload(self) -> dict[str, object]:
        """Describe the brief, without copying the pack into the transcript.

        The pack reaches the blob store under its own key. A transcript that inlined it
        would hold the same text once per council and cost more than the ballots do.

        :returns: The payload.
        """
        return {
            "target_id": self.target.id,
            "target_title": self.target.title,
            "maturity": self.target.maturity,
            "evidence_hash": self.pack.digest(),
            "cache_key": self.cache_key(),
            "files": len(self.pack.files),
            "hits": len(self.pack.hits),
            "empty_pack": self.pack.is_empty(),
            "members": [
                {"id": member.id, "role": member.role, "control": member.is_control}
                for member in self.members
            ],
            "rounds": self.shape.rounds,
            "election": str(self.shape.election),
            "aggregator": str(self.shape.aggregator),
        }

    def _record(
        self,
        kind: TranscriptEventType,
        *,
        member_id: str | None = None,
        round: int | None = None,  # noqa: A002
        payload: dict[str, object] | None = None,
    ) -> None:
        """Append one transcript event.

        :param kind: The event type.
        :param member_id: The member the event belongs to, when one applies.
        :param round: The round, when one applies.
        :param payload: The event body.
        """
        self.events.append(
            TranscriptEvent(
                type=kind,
                at=dt.datetime.now(tz=dt.UTC),
                council_id=self.council_id,
                member_id=member_id,
                round=round,
                payload=payload or {},
            )
        )


def _ballot_payload(ballot: Ballot) -> dict[str, object]:
    """Render one ballot as a transcript payload.

    :param ballot: The ballot.
    :returns: The payload.
    """
    return {
        "role": ballot.role,
        "model": ballot.model,
        "level": ballot.level,
        "direction": str(ballot.direction),
        "confidence": ballot.confidence,
        "rationale": ballot.rationale,
        "citations": [item.locator() for item in ballot.citations],
        "revised_from": ballot.revised_from,
        "is_control": ballot.is_control,
    }


def _citations(draft: VerdictDraft) -> list[Citation]:
    """Convert the president's citation drafts to stored citations.

    :param draft: The president's verdict draft.
    :returns: The citations.
    """
    return [Citation(path=item.path, line=item.line, quote=item.quote) for item in draft.citations]


def _direction(draft: VerdictDraft | None, ballots: list[Ballot]) -> Direction:
    """Pick the direction the verdict records.

    The president's judgment wins. A failed president falls back to the most common
    direction among the ballots, because the loop needs the direction more than it needs
    the level.

    :param draft: The president's draft, or ``None`` when the call failed.
    :param ballots: Every ballot the council produced.
    :returns: The direction.
    """
    if draft is not None:
        return draft.direction
    counted = Counter(ballot.direction for ballot in final_round(ballots))
    if not counted:  # pragma: no cover - run() raises before this on an empty council
        return Direction.SAME
    return min(counted.items(), key=lambda item: (-item[1], str(item[0])))[0]
