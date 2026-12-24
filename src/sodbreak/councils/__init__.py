"""Councils: the part of sodbreak the experiment is about.

A council scores one project against one target. Its shape is configuration, because the
right member count, the right model mix, and the right discussion depth are all unknown.
Nothing here hard codes a shape, and nothing here names a model.

Read the modules in this order.

- :mod:`sodbreak.councils.evidence` gathers what the council reads, and hashes it. No
  council shape can beat its input, so this is the first module to read when a verdict
  looks wrong.
- :mod:`sodbreak.councils.member` holds one seat, its persona, and every prompt.
- :mod:`sodbreak.councils.session` runs the six-step protocol and records it.
- :mod:`sodbreak.councils.aggregate` turns the ballots into one recorded level.
- :mod:`sodbreak.councils.election` picks the member that writes the rationale.
- :mod:`sodbreak.councils.assessment` runs one council against one target, with the
  verdict cache and the stores.
- :mod:`sodbreak.councils.meta` runs the one council per cycle that writes the next plan.
- :mod:`sodbreak.councils.sweep` runs a grid of shapes against the labeled golden set.
"""

from __future__ import annotations

from sodbreak.councils.aggregate import (
    EmptyCouncilError,
    build_verdict,
    control_delta,
    dissents_from,
    final_round,
    median_level,
    spread,
    status_for,
)
from sodbreak.councils.election import (
    ElectionResult,
    NoEligibleMemberError,
    elect,
    needs_nominations,
)
from sodbreak.councils.evidence import EvidencePack, Gatherer, LocalGatherer
from sodbreak.councils.member import BallotDraft, Member, VerdictDraft, build_members
from sodbreak.councils.session import CouncilOutcome, CouncilSession

__all__ = [
    "BallotDraft",
    "CouncilOutcome",
    "CouncilSession",
    "ElectionResult",
    "EmptyCouncilError",
    "EvidencePack",
    "Gatherer",
    "LocalGatherer",
    "Member",
    "NoEligibleMemberError",
    "VerdictDraft",
    "build_members",
    "build_verdict",
    "control_delta",
    "dissents_from",
    "elect",
    "final_round",
    "median_level",
    "needs_nominations",
    "spread",
    "status_for",
]
