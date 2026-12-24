"""One council member, its persona, and every prompt it reads.

A member is one role plus one persona prompt. The role names a model through the
``[models]`` table, and nothing here names a model.

The prompt text lives in :mod:`sodbreak.councils.prompt_library`, and this module fills the
placeholders. So a person can reword a persona without touching code, and the verdict cache
hashes the wording. See :mod:`sodbreak.councils.prompts`.

The structured output models live here too. A member returns a :class:`BallotDraft` rather
than text, so a malformed score fails at the boundary instead of reaching the aggregator.
The draft holds what a model can judge. :class:`sodbreak.models.council.Ballot` adds the
identifying fields the platform knows already, such as the council id and the round.

Three prompt rules shape this module, and each one protects a measurement.

1. Every member reads the identical evidence pack. The pack renders itself, so no per
   member template can slip in a difference.
2. A discussion prompt removes the author names. A member that knows who wrote a ballot can
   defer to a model it recognizes, and the council then measures reputation.
3. A discussion prompt sorts the other ballots by level. So the label ``Ballot 1`` carries
   no hint about which member wrote it.

:var PERSONA_PREFIX: The prompt type that holds the shared persona text.
:var ANONYMOUS_LABEL: How a discussion prompt names another member's ballot.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from types import MappingProxyType

from pydantic import BaseModel, Field

from sodbreak.config import CouncilShape
from sodbreak.councils.evidence import EvidencePack
from sodbreak.councils.prompts import load_prompt, prompt_names, render
from sodbreak.models.council import Ballot, Citation, Verdict
from sodbreak.models.score import MAX_LEVEL, MIN_LEVEL, Direction
from sodbreak.models.target import Target

__all__ = [
    "ANONYMOUS_LABEL",
    "PERSONA_PREFIX",
    "BallotDraft",
    "CitationDraft",
    "Member",
    "NominationDraft",
    "VerdictDraft",
    "anonymous_labels",
    "brief_prompt",
    "build_members",
    "discussion_prompt",
    "nomination_prompt",
    "persona_for",
    "personas",
    "to_ballot",
    "verdict_prompt",
]

#: How a discussion prompt names another member's ballot.
ANONYMOUS_LABEL = "Ballot"

#: The prompt type that holds the shared persona text. A prompt type of ``persona.deep``
#: holds the ``deep`` persona, and it reads the shared text through a ``{common}``
#: placeholder.
PERSONA_PREFIX = "persona"


@cache
def personas() -> Mapping[str, str]:
    """Return the persona text per role suffix.

    The library supplies every entry. ``persona`` becomes the ``default`` entry, and
    ``persona.deep`` becomes the ``deep`` entry. A ``{common}`` placeholder in one of those
    files reads the shared ``persona`` text, so the shared rule is written once.

    A new persona is a new directory in the library. No edit here and no registration
    anywhere makes it reachable.

    The result is read only, because the cache hands every caller one object.

    :returns: The persona text, keyed by role suffix.
    """
    common = load_prompt(PERSONA_PREFIX)
    built = {"default": common}
    for name in prompt_names():
        suffix = name.removeprefix(f"{PERSONA_PREFIX}.")
        if suffix == name:
            continue
        built[suffix] = render(name, common=common)
    return MappingProxyType(built)


class CitationDraft(BaseModel):
    """The evidence a member quotes, as the member reports it."""

    path: str = Field(min_length=1, description="The file, as the evidence pack names it.")
    line: int | None = Field(default=None, ge=1, description="The line number, when known.")
    quote: str = Field(default="", description="The quoted text. Keep it to one line.")


class BallotDraft(BaseModel):
    """One member's judgment, as the model returns it.

    The fields the platform already knows, such as the council id and the round, are absent
    on purpose. A model that had to repeat them would get one wrong eventually.
    """

    level: int = Field(
        ge=MIN_LEVEL,
        le=MAX_LEVEL,
        description="The rubric level the evidence supports.",
    )
    direction: Direction = Field(
        default=Direction.SAME,
        description="How the project moved since the last verdict.",
    )
    confidence: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description="How sure you are. 0.5 means you could argue either way.",
    )
    rationale: str = Field(default="", description="Why this level, in two or three sentences.")
    citations: list[CitationDraft] = Field(
        default_factory=list,
        description="The lines that justify the level. One is enough. None is a weak ballot.",
    )


class NominationDraft(BaseModel):
    """One member's vote for the president."""

    nominee_id: str = Field(min_length=1, description="The member id you nominate.")
    reason: str = Field(default="", description="Why that member should write the verdict.")


class VerdictDraft(BaseModel):
    """The president's merge of the council's ballots."""

    level: int = Field(ge=MIN_LEVEL, le=MAX_LEVEL)
    direction: Direction = Direction.SAME
    reason: str = Field(default="", description="The council's reasoning, in one paragraph.")
    recommendations: list[str] = Field(
        default_factory=list,
        description="What the project should change next, most valuable first.",
    )
    citations: list[CitationDraft] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class Member:
    """One seat on a council.

    :ivar id: The member id, such as ``m1``. It reaches a ballot sort key.
    :ivar role: The role name from the ``[models]`` table.
    :ivar persona: The instructions the agent carries.
    :ivar is_control: This member votes in round one and never reads the discussion.
    """

    id: str
    role: str
    persona: str
    is_control: bool = False


def persona_for(role: str) -> str:
    """Return the persona text for one role.

    The lookup uses the part after the last dot, so ``councilor.deep`` and ``planner.deep``
    both read the ``deep`` entry. An unknown suffix falls back to the shared text, which
    lets a project add a role name without editing this module.

    :param role: The role name from the ``[models]`` table.
    :returns: The persona text.
    """
    table = personas()
    suffix = role.rsplit(".", maxsplit=1)[-1]
    return table.get(suffix, table["default"])


def build_members(shape: CouncilShape) -> list[Member]:
    """Build one member per seat on a council.

    The control member is the last seat. That keeps the discussion members a contiguous
    block, which makes a transcript easier to read than an interleaved one.

    :param shape: The council shape. Its model mix cycles to fill the member count.
    :returns: The members, in seat order.
    """
    roles = shape.roles()
    last = len(roles) - 1
    return [
        Member(
            id=f"m{index + 1}",
            role=role,
            persona=persona_for(role),
            is_control=shape.control_member and index == last,
        )
        for index, role in enumerate(roles)
    ]


def to_ballot(
    draft: BallotDraft,
    *,
    member: Member,
    council_id: str,
    target_id: str,
    round_number: int,
    model: str,
    revised_from: int | None = None,
) -> Ballot:
    """Turn a model's draft into the stored ballot.

    :param draft: What the model returned.
    :param member: The member that voted.
    :param council_id: The council this ballot belongs to.
    :param target_id: The target under judgment.
    :param round_number: The round, counting from one.
    :param model: The resolved model string, recorded so a sweep can group by it.
    :param revised_from: The level this ballot replaced, on a discussion round.
    :returns: The ballot.
    """
    return Ballot(
        council_id=council_id,
        target_id=target_id,
        member_id=member.id,
        role=member.role,
        model=model,
        round=round_number,
        level=draft.level,
        direction=draft.direction,
        confidence=draft.confidence,
        rationale=draft.rationale,
        citations=[
            Citation(path=item.path, line=item.line, quote=item.quote) for item in draft.citations
        ],
        revised_from=revised_from,
        is_control=member.is_control,
    )


def brief_prompt(
    target: Target,
    pack: EvidencePack,
    *,
    previous: Verdict | None = None,
) -> str:
    """Build the round one prompt.

    Every member reads this exact text, so a level difference between two members comes
    from judgment rather than from input.

    :param target: The target under judgment.
    :param pack: The evidence pack.
    :param previous: The last verdict for this target, when one exists. The direction
        judgment needs it.
    :returns: The prompt.
    """
    if previous is None:
        direction = load_prompt("brief.no-previous")
    else:
        direction = render("brief.previous", level=previous.level)
    return render(
        "brief",
        title=target.title,
        target_id=target.id,
        maturity=target.maturity,
        description=target.description,
        rubric=target.rubric_text(),
        guidance=target.body or "The target file carries no guidance body.",
        evidence=pack.to_prompt(),
        direction=direction,
    )


def discussion_prompt(
    target: Target,
    *,
    own: Ballot,
    others: list[Ballot],
    round_number: int,
) -> str:
    """Build a discussion round prompt.

    The other ballots arrive with no author name and sorted by level. Both details matter.
    A member that knows the author can defer to a model it recognizes. A member that sees
    the ballots in seat order can infer the author from the seat.

    :param target: The target under judgment.
    :param own: This member's current ballot.
    :param others: The other members' current ballots.
    :param round_number: The round about to run, counting from one.
    :returns: The prompt.
    """
    ordered = sorted(others, key=lambda ballot: (ballot.level, ballot.confidence, ballot.member_id))
    lines = []
    for index, ballot in enumerate(ordered, start=1):
        citations = ", ".join(item.locator() for item in ballot.citations) or "no citation"
        lines.append(
            f"- **{ANONYMOUS_LABEL} {index}** picked level {ballot.level} at confidence "
            f"{ballot.confidence:.2f}, citing {citations}. {ballot.rationale}"
        )
    return render(
        "discussion",
        round_number=round_number,
        title=target.title,
        rubric=target.rubric_text(),
        own_round=own.round,
        own_level=own.level,
        own_confidence=f"{own.confidence:.2f}",
        own_rationale=own.rationale,
        ballots="\n".join(lines) or load_prompt("discussion.no-others"),
    )


def nomination_prompt(target: Target, *, ballots: list[Ballot], own_id: str) -> str:
    """Build the prompt that asks a member to nominate a president.

    The president writes the rationale and the recommendations, which is the part a model
    is genuinely good at. It does not set the recorded score, because that is the median.
    The prompt says so, to stop a member from campaigning for its own number.

    :param target: The target under judgment.
    :param ballots: The final round ballots.
    :param own_id: The nominating member's id, so it can see its own seat.
    :returns: The prompt.
    """
    lines = []
    for ballot in ballots:
        citations = ", ".join(item.locator() for item in ballot.citations) or "no citation"
        lines.append(
            f"- `{ballot.member_id}` picked level {ballot.level} at confidence "
            f"{ballot.confidence:.2f}, citing {citations}. {ballot.rationale}"
        )
    return render(
        "nomination",
        title=target.title,
        own_id=own_id,
        ballots="\n".join(lines),
    )


def verdict_prompt(
    target: Target,
    pack: EvidencePack,
    *,
    ballots: list[Ballot],
    median_level: int,
    previous: Verdict | None = None,
) -> str:
    """Build the prompt the elected president answers.

    The prompt states the median, because the president writes the reasoning for a number
    the council already settled. A president that argued for a different level would
    produce a rationale that contradicts the recorded score.

    :param target: The target under judgment.
    :param pack: The evidence pack.
    :param ballots: The final round ballots.
    :param median_level: The level the aggregator settled on.
    :param previous: The last verdict, when one exists.
    :returns: The prompt.
    """
    lines = []
    for ballot in ballots:
        citations = ", ".join(item.locator() for item in ballot.citations) or "no citation"
        marker = " (control, skipped the discussion)" if ballot.is_control else ""
        lines.append(
            f"- `{ballot.member_id}`{marker} picked level {ballot.level}, citing "
            f"{citations}. {ballot.rationale}"
        )
    direction = "" if previous is None else render("verdict.previous", level=previous.level)
    return render(
        "verdict",
        title=target.title,
        median_level=median_level,
        rubric=target.rubric_text(),
        ballots="\n".join(lines),
        direction=direction,
        evidence=pack.to_prompt(),
    )


def anonymous_labels(count: int) -> list[str]:
    """Return the labels a discussion prompt uses, in order.

    The web UI renders a transcript with the same labels the members read, so the mapping
    lives in one place.

    :param count: How many other ballots the prompt holds.
    :returns: One label per ballot.
    """
    return [f"{ANONYMOUS_LABEL} {index}" for index in range(1, count + 1)]
