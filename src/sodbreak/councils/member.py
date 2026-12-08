"""One council member, its persona, and every prompt it reads.

A member is one role plus one persona prompt. The role names a model through the
``[models]`` table, and nothing here names a model.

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

:var PERSONAS: The persona text per role suffix.
:var ANONYMOUS_LABEL: How a discussion prompt names another member's ballot.
"""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import BaseModel, Field

from sodbreak.config import CouncilShape
from sodbreak.councils.evidence import EvidencePack
from sodbreak.models.council import Ballot, Citation, Verdict
from sodbreak.models.score import MAX_LEVEL, MIN_LEVEL, Direction
from sodbreak.models.target import Target

__all__ = [
    "ANONYMOUS_LABEL",
    "PERSONAS",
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
    "to_ballot",
    "verdict_prompt",
]

#: How a discussion prompt names another member's ballot.
ANONYMOUS_LABEL = "Ballot"

#: The shared part of every persona. It states the one rule that makes a ballot usable.
_COMMON_PERSONA = (
    "You score one project against one policy target. Pick the rubric level the evidence "
    "supports and quote the file and the line that justifies it. Never pick a level the "
    "evidence does not show. An absent control is level 1, not a low 3. State your "
    "confidence honestly, because a confident wrong ballot is the expensive kind."
)

#: Persona text per role suffix. A role of ``councilor.deep`` reads the ``deep`` entry. An
#: unknown suffix gets the ``default`` entry, so a project may add its own role names.
PERSONAS: dict[str, str] = {
    "default": _COMMON_PERSONA,
    "fast": (
        f"{_COMMON_PERSONA} Work quickly. Read the matches before the files, and stop once "
        "you can name the level and cite one line."
    ),
    "deep": (
        f"{_COMMON_PERSONA} Read the code rather than the names. A file that holds the "
        "right words and does the wrong thing is the case that matters. Trace one call "
        "path end to end before you settle on a level."
    ),
    "contrarian": (
        f"{_COMMON_PERSONA} Look for the reason the obvious level is wrong. A project that "
        "looks compliant often routes around its own control through a helper. Argue the "
        "case the other members will miss, and say so when you cannot find one."
    ),
    "planner": (
        "You write the plan that advances the project against its targets. Order the steps "
        "so an early step unblocks a later one. Every step states how a reviewer confirms "
        "it. A step nobody can check is a step nobody did."
    ),
}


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
    suffix = role.rsplit(".", maxsplit=1)[-1]
    return PERSONAS.get(suffix, PERSONAS["default"])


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
    parts = [
        f"# Target: {target.title}",
        f"\nId: `{target.id}`. Maturity: {target.maturity}.",
        f"\n{target.description}",
        "\n## Rubric\n",
        target.rubric_text(),
        "\n## Guidance\n",
        target.body or "The target file carries no guidance body.",
        "\n",
        pack.to_prompt(),
        "\n## Your task\n",
        "Pick one rubric level. Quote the file and the line that justifies it.",
    ]
    if previous is not None:
        parts.append(
            f"\nThe last verdict put this target at level {previous.level}. Report "
            "`better`, `same`, or `worse` against that, and say why in your rationale."
        )
    else:
        parts.append("\nThere is no previous verdict, so report the direction as `same`.")
    return "\n".join(parts)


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
    lines = [
        f"# Round {round_number} discussion: {target.title}",
        "\n## Rubric\n",
        target.rubric_text(),
        f"\n## Your round {own.round} ballot\n",
        f"Level {own.level}, confidence {own.confidence:.2f}. {own.rationale}",
        "\n## The other ballots\n",
    ]
    if not ordered:
        lines.append("No other member voted, so there is nothing to weigh against.")
    for index, ballot in enumerate(ordered, start=1):
        citations = ", ".join(item.locator() for item in ballot.citations) or "no citation"
        lines.append(
            f"- **{ANONYMOUS_LABEL} {index}** picked level {ballot.level} at confidence "
            f"{ballot.confidence:.2f}, citing {citations}. {ballot.rationale}"
        )
    lines.append(
        "\n## Your task\n"
        "Weigh the other ballots against the evidence you already read. Return your level "
        "again. Keep it when the arguments do not move you, and say why. Change it only "
        "when another ballot names evidence you missed, and name that evidence."
    )
    return "\n".join(lines)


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
    lines = [
        f"# Elect a president: {target.title}",
        "\nThe president writes the council's reasoning and its recommendations. The "
        "recorded level is the median of the ballots, so this vote does not change the "
        "score. Nominate the member whose rationale best explains the evidence.",
        f"\nYou are `{own_id}`. You may nominate yourself.",
        "\n## The ballots\n",
    ]
    for ballot in ballots:
        citations = ", ".join(item.locator() for item in ballot.citations) or "no citation"
        lines.append(
            f"- `{ballot.member_id}` picked level {ballot.level} at confidence "
            f"{ballot.confidence:.2f}, citing {citations}. {ballot.rationale}"
        )
    lines.append("\nReturn the member id you nominate and one sentence of reasoning.")
    return "\n".join(lines)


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
    lines = [
        f"# Write the verdict: {target.title}",
        f"\nThe council's median level is {median_level}. Report that level. Your job is "
        "the reasoning and the recommendations, not the number.",
        "\n## Rubric\n",
        target.rubric_text(),
        "\n## The ballots\n",
    ]
    for ballot in ballots:
        citations = ", ".join(item.locator() for item in ballot.citations) or "no citation"
        marker = " (control, skipped the discussion)" if ballot.is_control else ""
        lines.append(
            f"- `{ballot.member_id}`{marker} picked level {ballot.level}, citing "
            f"{citations}. {ballot.rationale}"
        )
    if previous is not None:
        lines.append(
            f"\nThe last verdict put this target at level {previous.level}. Report the "
            "direction against it."
        )
    lines.append("\n")
    lines.append(pack.to_prompt())
    lines.append(
        "\n## Your task\n"
        "Write one paragraph of reasoning that a reviewer can check against the citations. "
        "List the changes the project should make next, most valuable first. Carry forward "
        "the citations that justify the level, and drop the ones that do not."
    )
    return "\n".join(lines)


def anonymous_labels(count: int) -> list[str]:
    """Return the labels a discussion prompt uses, in order.

    The web UI renders a transcript with the same labels the members read, so the mapping
    lives in one place.

    :param count: How many other ballots the prompt holds.
    :returns: One label per ballot.
    """
    return [f"{ANONYMOUS_LABEL} {index}" for index in range(1, count + 1)]
