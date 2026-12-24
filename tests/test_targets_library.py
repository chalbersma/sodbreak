"""Tests for the shipped target library.

These tests guard the library as a checked artifact rather than a folder of prose. A target
file decides what a council scores, so a change here changes the standard the project is
held to. The suite therefore asserts the properties a council depends on, not the prose.

Three of them earn their place.

Every rubric level needs an anchor that names evidence, because a ballot picks a level and
quotes the evidence rather than inventing a number. Every target needs an evidence
declaration, because no council shape can beat its input. Every wiki link in a body has to
resolve, because a council reads the body text and a broken link reads as a missing policy.

The counts here are deliberately loose. A later pass will add targets, and a test that
pinned the exact total would fail on every addition for no reason. The one exact count is
the OWASP family, because that list comes from outside and its size is a fact.

:var OWASP_IDS: The ten OWASP Top 10 target ids, in order.
:var ZEN_IDS: The eight PEP 20 target ids.
"""

from __future__ import annotations

import re

import pytest

from sodbreak.models.score import RUBRIC_LEVELS
from sodbreak.models.target import TargetStatus
from sodbreak.targets.registry import TargetRegistry, load_registry

#: The ten OWASP Top 10 target ids. The edition decides this list, so it is exact.
OWASP_IDS = (
    "owasp-a01-access-control",
    "owasp-a02-misconfiguration",
    "owasp-a03-supply-chain",
    "owasp-a04-crypto-failures",
    "owasp-a05-injection",
    "owasp-a06-insecure-design",
    "owasp-a07-auth-failures",
    "owasp-a08-integrity-failures",
    "owasp-a09-logging-failures",
    "owasp-a10-exceptional-conditions",
)

#: The eight PEP 20 target ids. The platform scores itself against these too.
ZEN_IDS = (
    "zen-errors-not-silent",
    "zen-explicit",
    "zen-flat",
    "zen-namespaces",
    "zen-one-way",
    "zen-readability",
    "zen-refuse-ambiguity",
    "zen-simple",
)

#: The headings a target body carries. A council reads all three.
BODY_HEADINGS = (
    "## Intent",
    "## Evidence a council should look for",
    "## How to pick a level",
)

#: A wiki link inside a target body, such as ``[[zen-simple]]``.
WIKI_LINK = re.compile(r"\[\[(?P<target_id>[a-z0-9-]+)\]\]")


@pytest.fixture(scope="module")
def shipped() -> TargetRegistry:
    """Load the shipped library once for the module.

    The load reads thirty-one files. A per test load would read them thirty times for no
    gain, because nothing here mutates the registry.

    :returns: The loaded registry.
    """
    return load_registry(None)


class TestTheLibraryLoads:
    """The first property. Every file parses, and the set has no collision."""

    def test_the_library_holds_a_useful_number_of_targets(self, shipped: TargetRegistry) -> None:
        assert len(shipped) >= 31

    def test_every_id_is_unique(self, shipped: TargetRegistry) -> None:
        """The registry raises on a collision, so reaching here already proves it."""
        assert len(set(shipped.ids())) == len(shipped)

    def test_every_title_is_unique(self, shipped: TargetRegistry) -> None:
        """A list of targets reads by title, so two titles alike cost a reader."""
        titles = [target.title for target in shipped]
        assert len(set(titles)) == len(titles)

    def test_a_fresh_project_has_something_to_score(self, shipped: TargetRegistry) -> None:
        """Maturity 1 must activate targets, or a first cycle scores nothing."""
        assert len(shipped.active(1)) >= 4

    def test_the_ladder_only_grows(self, shipped: TargetRegistry) -> None:
        """Raising maturity never removes a target, which the promotion rule relies on."""
        counts = [len(shipped.active(maturity)) for maturity in range(1, 11)]
        assert counts == sorted(counts)
        assert len(shipped.active(10)) == len(shipped.enforced())


class TestEveryTargetIsScoreable:
    """A council reads a rubric and an evidence declaration. Both have to be there."""

    def test_every_rubric_anchors_five_levels(self, shipped: TargetRegistry) -> None:
        for target in shipped:
            assert sorted(target.rubric) == list(RUBRIC_LEVELS), target.id

    def test_no_anchor_is_a_placeholder(self, shipped: TargetRegistry) -> None:
        """An anchor has to name evidence, so a one word anchor is not an anchor."""
        for target in shipped:
            for level in RUBRIC_LEVELS:
                assert len(target.anchor(level)) >= 15, f"{target.id} level {level}"

    def test_every_target_declares_evidence(self, shipped: TargetRegistry) -> None:
        """An empty declaration makes the pack builder read the whole tree."""
        for target in shipped:
            assert not target.evidence.is_empty(), target.id

    def test_every_target_carries_a_tag(self, shipped: TargetRegistry) -> None:
        for target in shipped:
            assert target.tags, target.id

    def test_every_tag_is_lowercase(self, shipped: TargetRegistry) -> None:
        for target in shipped:
            assert target.tags == [tag.lower() for tag in target.tags], target.id

    def test_every_reference_is_an_https_url(self, shipped: TargetRegistry) -> None:
        for target in shipped:
            assert target.references, target.id
            for url in target.references:
                assert url.startswith("https://"), f"{target.id}: {url}"

    def test_the_rubric_renders_as_prompt_text(self, shipped: TargetRegistry) -> None:
        """Every member reads the identical text, so the rendering lives on the model."""
        text = shipped.get("owasp-a05-injection").rubric_text()
        assert text.startswith("1. ")
        assert len(text.splitlines()) == len(RUBRIC_LEVELS)


class TestTheBodyACouncilReads:
    """The body is the guidance text, so its shape is part of the contract."""

    def test_every_body_carries_the_three_headings(self, shipped: TargetRegistry) -> None:
        for target in shipped:
            for heading in BODY_HEADINGS:
                assert heading in target.body, f"{target.id} is missing {heading}"

    def test_every_wiki_link_resolves(self, shipped: TargetRegistry) -> None:
        """A broken link reads as a missing policy to a council."""
        broken = [
            (target.id, match.group("target_id"))
            for target in shipped
            for match in WIKI_LINK.finditer(target.body)
            if match.group("target_id") not in shipped
        ]
        assert broken == []

    def test_the_targets_cross_link(self, shipped: TargetRegistry) -> None:
        """Related targets point at each other, so a council sees the neighbor policy."""
        linked = {
            match.group("target_id")
            for target in shipped
            for match in WIKI_LINK.finditer(target.body)
        }
        assert len(linked) >= 5

    def test_no_target_links_to_itself(self, shipped: TargetRegistry) -> None:
        for target in shipped:
            assert f"[[{target.id}]]" not in target.body


class TestTheExternalStandards:
    """OWASP and PEP 20 come from outside, so the library records which version it holds."""

    def test_the_owasp_family_is_complete(self, shipped: TargetRegistry) -> None:
        for target_id in OWASP_IDS:
            assert target_id in shipped

    def test_the_owasp_family_has_ten_entries(self, shipped: TargetRegistry) -> None:
        """A renumbering between editions would show up here rather than in a council."""
        found = [target.id for target in shipped if target.id.startswith("owasp-")]
        assert found == sorted(OWASP_IDS)

    def test_every_owasp_target_names_its_edition(self, shipped: TargetRegistry) -> None:
        """OWASP renumbers between editions, so a refresh has to be a visible change."""
        for target_id in OWASP_IDS:
            assert shipped.get(target_id).edition == "2025"

    def test_every_owasp_target_links_the_standard(self, shipped: TargetRegistry) -> None:
        for target_id in OWASP_IDS:
            references = shipped.get(target_id).references
            assert any("top10.owasp.org" in url for url in references), target_id

    def test_the_pep20_family_is_complete(self, shipped: TargetRegistry) -> None:
        for target_id in ZEN_IDS:
            assert target_id in shipped

    def test_the_pep20_family_sits_in_the_first_two_bands(self, shipped: TargetRegistry) -> None:
        """Hygiene comes first. A project at maturity 2 scores against all eight."""
        for target_id in ZEN_IDS:
            assert shipped.get(target_id).maturity <= 2, target_id

    def test_the_agent_safety_targets_ship(self, shipped: TargetRegistry) -> None:
        """This is an agent platform, so it holds itself to these two."""
        assert "agent-untrusted-input" in shipped
        assert "agent-tool-limits" in shipped


class TestTheMaturityLadder:
    """The maturity value decides when a target starts being evaluated."""

    def test_every_shipped_target_is_enforced(self, shipped: TargetRegistry) -> None:
        """A draft or retired target in the shipped set would score nothing, quietly."""
        for target in shipped:
            assert target.status is TargetStatus.ENFORCED, target.id

    def test_the_bands_cover_the_whole_range(self, shipped: TargetRegistry) -> None:
        """Hygiene at 1 to 3, correctness at 4 to 7, operations at 8 to 10."""
        bands = shipped.by_maturity()
        assert min(bands) == 1
        assert max(bands) == 10

    def test_the_first_bands_hold_the_most_targets(self, shipped: TargetRegistry) -> None:
        """The early cycles stay cheap, which is the point of starting at maturity 1."""
        bands = shipped.by_maturity()
        early = sum(len(bands.get(maturity, [])) for maturity in (1, 2, 3))
        late = sum(len(bands.get(maturity, [])) for maturity in (8, 9, 10))
        assert early > late

    def test_secrets_are_scored_from_the_first_cycle(self, shipped: TargetRegistry) -> None:
        """A committed credential is the one finding that cannot wait for maturity 4."""
        assert shipped.get("no-secrets-in-repo").maturity == 1
