"""Cover the member and its prompts.

The prompt tests are not cosmetic. Two of them protect a measurement. A discussion prompt
must not name the author of another ballot, because a member that recognizes a model can
defer to it, and the council then measures reputation. The same prompt must not reveal the
author through the ordering either.
"""

from __future__ import annotations

import pytest

from sodbreak.config import CouncilShape
from sodbreak.councils.evidence import EvidenceFile, EvidencePack
from sodbreak.councils.member import (
    BallotDraft,
    CitationDraft,
    Member,
    anonymous_labels,
    brief_prompt,
    build_members,
    discussion_prompt,
    nomination_prompt,
    persona_for,
    personas,
    to_ballot,
    verdict_prompt,
)
from sodbreak.models.council import Ballot, Citation, Verdict
from sodbreak.models.score import Direction
from sodbreak.models.target import EvidenceSpec, Target

TARGET = Target(
    id="demo-target",
    title="A demo target",
    description="Scores a demo tree.",
    maturity=3,
    evidence=EvidenceSpec(globs=["src/*.py"]),
    rubric={1: "nothing", 2: "a little", 3: "some", 4: "most", 5: "all"},
    body="Look for a configured logger.",
)

PACK = EvidencePack(
    target_id="demo-target",
    files=[EvidenceFile(path="src/app.py", content="logger = 1")],
)


def ballot(
    member_id: str,
    level: int,
    *,
    confidence: float = 0.5,
    rationale: str = "because",
    is_control: bool = False,
    citations: list[Citation] | None = None,
) -> Ballot:
    """Build one ballot for a test.

    :param member_id: The member that cast it.
    :param level: The rubric level.
    :param confidence: How sure the member said it was.
    :param rationale: The reasoning text.
    :param is_control: This member skipped the discussion.
    :param citations: The evidence it quoted.
    :returns: The ballot.
    """
    return Ballot(
        council_id="c1",
        target_id="demo-target",
        member_id=member_id,
        role="councilor.deep",
        round=1,
        level=level,
        confidence=confidence,
        rationale=rationale,
        is_control=is_control,
        citations=citations or [],
    )


class TestThePersonas:
    """Map a role name to its persona text."""

    @pytest.mark.parametrize("suffix", ["fast", "deep", "contrarian", "planner"])
    def test_a_known_suffix_gets_its_own_text(self, suffix: str) -> None:
        """Each persona says something the shared text does not."""
        assert persona_for(f"councilor.{suffix}") == personas()[suffix]

    def test_an_unknown_suffix_falls_back(self) -> None:
        """A project may add a role name without editing the module."""
        assert persona_for("councilor.exotic") == personas()["default"]

    def test_a_role_with_no_dot_still_resolves(self) -> None:
        """The `actor` role carries no suffix."""
        assert persona_for("actor") == personas()["default"]

    def test_every_persona_states_the_citation_rule(self) -> None:
        """A ballot with no citation cannot be checked, so every persona asks for one."""
        for name, text in personas().items():
            if name == "planner":
                continue
            assert "quote the file" in text.lower()


class TestBuildingTheMembers:
    """Fill the seats on a council."""

    def test_the_mix_cycles_to_fill_the_seats(self) -> None:
        """A sweep varies the member count without rewriting the mix."""
        shape = CouncilShape(members=5, model_mix=["a.fast", "b.deep"], control_member=False)
        members = build_members(shape)
        assert [item.role for item in members] == [
            "a.fast",
            "b.deep",
            "a.fast",
            "b.deep",
            "a.fast",
        ]
        assert [item.id for item in members] == ["m1", "m2", "m3", "m4", "m5"]

    def test_the_control_member_holds_the_last_seat(self) -> None:
        """A contiguous block of discussion members reads better in a transcript."""
        members = build_members(CouncilShape(members=3, control_member=True))
        assert [item.is_control for item in members] == [False, False, True]

    def test_no_control_member_leaves_every_seat_in_the_discussion(self) -> None:
        """The meta council runs this way, because a plan is prose."""
        members = build_members(CouncilShape(members=3, control_member=False))
        assert not any(item.is_control for item in members)

    def test_each_member_carries_its_own_persona(self) -> None:
        """The persona is resolved once, at build time."""
        shape = CouncilShape(
            members=2,
            model_mix=["councilor.fast", "councilor.contrarian"],
            control_member=False,
        )
        members = build_members(shape)
        assert members[0].persona == personas()["fast"]
        assert members[1].persona == personas()["contrarian"]


class TestTheBallotConversion:
    """Turn a model draft into the stored ballot."""

    def test_every_field_carries_over(self) -> None:
        """The platform fills what it already knows, so no model repeats it."""
        draft = BallotDraft(
            level=4,
            direction=Direction.BETTER,
            confidence=0.8,
            rationale="the logger is configured",
            citations=[CitationDraft(path="src/app.py", line=1, quote="logger = 1")],
        )
        member = Member(id="m2", role="councilor.deep", persona="p", is_control=True)
        stored = to_ballot(
            draft,
            member=member,
            council_id="c1",
            target_id="demo-target",
            round_number=2,
            model="anthropic:claude-sonnet-5",
            revised_from=2,
        )
        assert stored.member_id == "m2"
        assert stored.role == "councilor.deep"
        assert stored.model == "anthropic:claude-sonnet-5"
        assert stored.round == 2
        assert stored.level == 4
        assert stored.direction is Direction.BETTER
        assert stored.confidence == pytest.approx(0.8)
        assert stored.revised_from == 2
        assert stored.is_control is True
        assert stored.is_revision() is True
        assert stored.citations[0].locator() == "src/app.py:1"
        assert stored.score == 75

    def test_an_unchanged_level_is_not_a_revision(self) -> None:
        """A member that held its position did not revise."""
        draft = BallotDraft(level=3)
        member = Member(id="m1", role="councilor.fast", persona="p")
        stored = to_ballot(
            draft,
            member=member,
            council_id="c1",
            target_id="demo-target",
            round_number=2,
            model="test",
            revised_from=3,
        )
        assert stored.is_revision() is False


class TestTheBriefPrompt:
    """Build the round one prompt every member reads."""

    def test_the_prompt_holds_the_target_and_the_pack(self) -> None:
        """A member needs the rubric, the guidance, and the evidence in one text."""
        text = brief_prompt(TARGET, PACK)
        assert "A demo target" in text
        assert "Maturity: 3" in text
        assert "4. most" in text
        assert "Look for a configured logger." in text
        assert "src/app.py" in text

    def test_no_previous_verdict_asks_for_same(self) -> None:
        """A first cycle has nothing to compare against."""
        assert "report the direction as `same`" in brief_prompt(TARGET, PACK)

    def test_a_previous_verdict_names_its_level(self) -> None:
        """The loop needs the direction more than it needs the level."""
        previous = Verdict(target_id="demo-target", council_id="c0", level=2)
        text = brief_prompt(TARGET, PACK, previous=previous)
        assert "last verdict put this target at level 2" in text

    def test_a_target_with_no_body_says_so(self) -> None:
        """A bare frontmatter file still produces a usable prompt."""
        bare = TARGET.model_copy(update={"body": ""})
        assert "carries no guidance body" in brief_prompt(bare, PACK)


class TestTheDiscussionPrompt:
    """Build a later round prompt, with the authors removed."""

    def test_no_author_name_reaches_the_prompt(self) -> None:
        """A member that recognizes a model can defer to it, which measures reputation."""
        own = ballot("m1", 3)
        others = [ballot("m2", 5), ballot("m3", 1)]
        text = discussion_prompt(TARGET, own=own, others=others, round_number=2)
        assert "m2" not in text
        assert "m3" not in text
        assert "Ballot 1" in text
        assert "Ballot 2" in text

    def test_the_ballots_sort_by_level(self) -> None:
        """Seat order would let a member infer the author from the label."""
        own = ballot("m1", 3)
        others = [ballot("m2", 5), ballot("m3", 1)]
        text = discussion_prompt(TARGET, own=own, others=others, round_number=2)
        first = text.index("**Ballot 1**")
        assert "level 1" in text[first : text.index("**Ballot 2**")]

    def test_the_prompt_holds_the_members_own_position(self) -> None:
        """A member revises its own level, so it has to read it back."""
        own = ballot("m1", 3, confidence=0.4, rationale="the sink is missing")
        text = discussion_prompt(TARGET, own=own, others=[], round_number=2)
        assert "Level 3, confidence 0.40. the sink is missing" in text

    def test_a_ballot_with_no_citation_says_so(self) -> None:
        """A rendering of an empty list would read as a missing field."""
        text = discussion_prompt(
            TARGET, own=ballot("m1", 3), others=[ballot("m2", 4)], round_number=2
        )
        assert "no citation" in text

    def test_a_citation_renders_as_a_locator(self) -> None:
        """A member can then check the claim against the pack."""
        other = ballot("m2", 4, citations=[Citation(path="src/app.py", line=1, quote="x")])
        text = discussion_prompt(TARGET, own=ballot("m1", 3), others=[other], round_number=2)
        assert "src/app.py:1" in text

    def test_a_lone_member_is_told_there_is_nothing_to_weigh(self) -> None:
        """Every other member may have failed, and the prompt must still make sense."""
        text = discussion_prompt(TARGET, own=ballot("m1", 3), others=[], round_number=2)
        assert "nothing to weigh against" in text

    def test_the_prompt_asks_for_a_reason_to_change(self) -> None:
        """A revision with no named evidence is agreement, not judgment."""
        text = discussion_prompt(TARGET, own=ballot("m1", 3), others=[], round_number=3)
        assert "Round 3 discussion" in text
        assert "name that evidence" in text


class TestTheNominationPrompt:
    """Ask a member to nominate a president."""

    def test_the_prompt_says_the_vote_does_not_set_the_score(self) -> None:
        """Otherwise a member campaigns for its own number."""
        text = nomination_prompt(TARGET, ballots=[ballot("m1", 3)], own_id="m1")
        assert "does not change the" in text
        assert "median of the ballots" in text

    def test_the_prompt_names_the_candidates(self) -> None:
        """A vote needs the member ids, so this prompt keeps them."""
        text = nomination_prompt(TARGET, ballots=[ballot("m1", 3), ballot("m2", 4)], own_id="m1")
        assert "`m1`" in text
        assert "`m2`" in text
        assert "You are `m1`" in text

    def test_a_citation_renders_as_a_locator(self) -> None:
        """A voter weighs the rationale against the evidence it cites."""
        voted = ballot("m2", 4, citations=[Citation(path="src/app.py", line=9)])
        text = nomination_prompt(TARGET, ballots=[voted], own_id="m1")
        assert "src/app.py:9" in text


class TestTheVerdictPrompt:
    """Ask the president to write the rationale."""

    def test_the_prompt_states_the_median_up_front(self) -> None:
        """A president arguing for a different level contradicts the recorded score."""
        text = verdict_prompt(TARGET, PACK, ballots=[ballot("m1", 3)], median_level=3)
        assert "median level is 3" in text
        assert "not the number" in text

    def test_the_control_member_is_marked(self) -> None:
        """Its ballot read no discussion, and the president should know that."""
        ballots = [ballot("m1", 3), ballot("m2", 1, is_control=True)]
        text = verdict_prompt(TARGET, PACK, ballots=ballots, median_level=3)
        assert "(control, skipped the discussion)" in text

    def test_a_previous_verdict_asks_for_a_direction(self) -> None:
        """The loop reads the direction, so the president has to report it."""
        previous = Verdict(target_id="demo-target", council_id="c0", level=2)
        text = verdict_prompt(
            TARGET, PACK, ballots=[ballot("m1", 3)], median_level=3, previous=previous
        )
        assert "last verdict put this target at level 2" in text

    def test_the_pack_reaches_the_president(self) -> None:
        """The rationale has to rest on the evidence, not on the ballots alone."""
        text = verdict_prompt(TARGET, PACK, ballots=[ballot("m1", 3)], median_level=3)
        assert "src/app.py" in text

    def test_a_ballot_with_no_citation_says_so(self) -> None:
        """The president can then drop the claim rather than repeat it."""
        text = verdict_prompt(TARGET, PACK, ballots=[ballot("m1", 3)], median_level=3)
        assert "no citation" in text


class TestTheLabels:
    """Share one label scheme between the prompt and the web UI."""

    def test_the_labels_count_from_one(self) -> None:
        """A transcript reader sees the same labels the members read."""
        assert anonymous_labels(3) == ["Ballot 1", "Ballot 2", "Ballot 3"]

    def test_no_ballot_produces_no_label(self) -> None:
        """A council of one holds no discussion."""
        assert anonymous_labels(0) == []
