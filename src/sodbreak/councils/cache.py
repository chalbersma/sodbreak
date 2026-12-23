"""Build the key the verdict cache compares.

:mod:`sodbreak.councils.assessment` skips a council when the last verdict still applies.
The question that skip answers is "would this council reach the same judgment again?". The
evidence hash alone cannot answer it, because four other things change a judgment.

1. The evidence the members read. :meth:`sodbreak.councils.evidence.EvidencePack.digest`
   covers that.
2. The prompt text. A reworded persona is a different member.
   :func:`sodbreak.councils.prompts.library_digest` covers that.
3. The model behind each seat. A mix of three fast models is a different council from a
   mix of three deep ones.
4. The council shape. The member count, the round count, the election strategy, the
   aggregator, and the control member all change what comes out.

So the cache keys on all four. A change to any one of them misses the cache and the council
runs again. :attr:`sodbreak.models.council.Verdict.evidence_hash` stays as it was, because
``sodbreak cycle report --format sarif`` publishes it as a ``partialFingerprints`` value and
a consumer outside this project reads it.

**Two fields stay out of the key on purpose.**

``cache_verdicts`` says whether to read the cache at all. It does not change a judgment, so
folding it in would make every verdict written with the cache off unreachable later.

``pass_level`` turns a level into a pass or a fail. The copy path recomputes the status on
every hit, so a changed pass level already reaches the right answer with no new model call.

**An old verdict misses.** A verdict written before this module shipped carries no cache
key, and :func:`matches` treats an empty key as a miss. That spends one council run and
reaches a fresh judgment, which is the safe direction to fail in.

:var CACHE_KEY_VERSION: Names the key layout. Changing the layout invalidates every key.
:var UNRESOLVED_MODEL: Stands in for a role the model table does not hold.
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

from sodbreak.councils.prompts import library_digest
from sodbreak.llm.registry import UnknownRoleError

if TYPE_CHECKING:
    from sodbreak.config import CouncilShape
    from sodbreak.councils.evidence import EvidencePack
    from sodbreak.llm.registry import ModelRegistry

__all__ = [
    "CACHE_KEY_VERSION",
    "UNRESOLVED_MODEL",
    "matches",
    "seat_models",
    "shape_fingerprint",
    "verdict_cache_key",
]

#: Names the key layout. A later field addition bumps this, which invalidates every key
#: written under the old layout rather than letting two layouts collide.
CACHE_KEY_VERSION = "sodbreakVerdictCacheKey/v1"

#: Stands in for a role the ``[models]`` table does not hold. Building a key must not raise,
#: because the run that follows reports the unknown role with a better message.
UNRESOLVED_MODEL = "unresolved"


def shape_fingerprint(shape: CouncilShape) -> dict[str, object]:
    """Return the shape fields that change a judgment.

    :param shape: The council shape.
    :returns: The fields, as plain values.
    """
    return {
        "members": shape.members,
        "rounds": shape.rounds,
        "election": str(shape.election),
        "aggregator": str(shape.aggregator),
        "control_member": shape.control_member,
    }


def seat_models(shape: CouncilShape, registry: ModelRegistry) -> list[str]:
    """Return the resolved model string for each seat, in seat order.

    Seat order matters, because the control member holds the last seat. A mix that swaps
    the fast seat and the deep seat holds out a different member.

    :param shape: The council shape. Its model mix cycles to fill the seats.
    :param registry: The role table for this run.
    :returns: One model string per seat.
    """
    resolved = []
    for role in shape.roles():
        try:
            resolved.append(registry.resolve(role))
        except UnknownRoleError, ValueError:
            resolved.append(UNRESOLVED_MODEL)
    return resolved


def verdict_cache_key(
    pack: EvidencePack,
    *,
    shape: CouncilShape,
    registry: ModelRegistry,
    prompts_digest: str | None = None,
) -> str:
    """Build the key that decides whether a cached verdict still applies.

    :param pack: The evidence pack this cycle gathered.
    :param shape: The council shape that would run.
    :param registry: The role table for this run.
    :param prompts_digest: The prompt library digest. Defaults to the shipped library, and a
        test passes its own to show that the digest reaches the key.
    :returns: A hex sha256 digest.
    """
    payload = {
        "version": CACHE_KEY_VERSION,
        "evidence": pack.digest(),
        "prompts": library_digest() if prompts_digest is None else prompts_digest,
        "models": seat_models(shape, registry),
        "shape": shape_fingerprint(shape),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def matches(stored: str, current: str) -> bool:
    """Report whether a stored key still applies.

    An empty stored key is a miss. A verdict written before this module shipped carries one,
    and a stale judgment is worse than one extra council run.

    :param stored: The key on the previous verdict.
    :param current: The key this cycle computed.
    :returns: True when the cache applies.
    """
    return bool(stored) and stored == current
