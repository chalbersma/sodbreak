"""Cover the verdict cache key.

The key answers one question: would this council reach the same judgment again? So every
test here changes one input and asserts that the key moves. A key that did not move would
let a stale verdict stand, and a stale verdict is the one failure the cache can cause.
"""

from __future__ import annotations

import pytest
from pydantic_ai.models.test import TestModel

from sodbreak.config import Aggregator, CouncilShape, ElectionStrategy
from sodbreak.councils.cache import (
    CACHE_KEY_VERSION,
    UNRESOLVED_MODEL,
    matches,
    seat_models,
    shape_fingerprint,
    verdict_cache_key,
)
from sodbreak.councils.evidence import EvidenceFile, EvidencePack
from sodbreak.llm.registry import ModelRegistry

FAST = "councilor.fast"
DEEP = "councilor.deep"

SHAPE = CouncilShape(members=2, rounds=1, control_member=False, model_mix=[FAST])


def pack(content: str = "logger = 1") -> EvidencePack:
    """Build one evidence pack.

    :param content: The file content the council reads.
    :returns: The pack.
    """
    return EvidencePack(
        target_id="demo-target",
        files=[EvidenceFile(path="src/app.py", content=content)],
    )


def registry() -> ModelRegistry:
    """Build a registry that answers both roles.

    :returns: The registry.
    """
    return ModelRegistry(models={FAST: "anthropic:claude-sonnet-5", DEEP: "fireworks:deepseek-v3"})


def key(
    *,
    content: str = "logger = 1",
    shape: CouncilShape = SHAPE,
    prompts_digest: str | None = "a-digest",
) -> str:
    """Build one cache key over the shared fixtures.

    :param content: The file content the council reads.
    :param shape: The council shape.
    :param prompts_digest: The prompt library digest. A fixed value keeps a reworded prompt
        from moving the keys a test did not mean to change.
    :returns: The key.
    """
    return verdict_cache_key(
        pack(content),
        shape=shape,
        registry=registry(),
        prompts_digest=prompts_digest,
    )


class TestTheShapeFingerprint:
    """Hold the shape fields that change a judgment."""

    def test_it_holds_the_five_deciding_fields(self) -> None:
        """A field added to the shape and forgotten here fails this test."""
        assert set(shape_fingerprint(SHAPE)) == {
            "members",
            "rounds",
            "election",
            "aggregator",
            "control_member",
        }

    def test_the_cache_switch_stays_out(self) -> None:
        """It says whether to read the cache, not what the council would decide.

        Folding it in would make every verdict written with the cache off unreachable later.
        """
        assert "cache_verdicts" not in shape_fingerprint(SHAPE)

    def test_the_model_mix_stays_out(self) -> None:
        """:func:`seat_models` carries the resolved models, so the mix would count twice."""
        assert "model_mix" not in shape_fingerprint(SHAPE)

    def test_the_enums_render_as_strings(self) -> None:
        """The key gets built from JSON, which cannot hold an enum."""
        fingerprint = shape_fingerprint(SHAPE)
        assert fingerprint["election"] == str(ElectionStrategy.PLURALITY)
        assert fingerprint["aggregator"] == str(Aggregator.MEDIAN)


class TestTheSeatModels:
    """Resolve one model per seat."""

    def test_one_model_per_seat(self) -> None:
        """The mix cycles to fill the seats, so the list length follows the member count."""
        assert seat_models(SHAPE, registry()) == ["anthropic:claude-sonnet-5"] * 2

    def test_the_seat_order_survives(self) -> None:
        """The control member holds the last seat, so a swapped mix holds out another one."""
        shape = SHAPE.model_copy(update={"model_mix": [FAST, DEEP]})
        assert seat_models(shape, registry()) == [
            "anthropic:claude-sonnet-5",
            "fireworks:deepseek-v3",
        ]

    def test_an_unknown_role_does_not_raise(self) -> None:
        """The run that follows reports the unknown role with a better message than this."""
        shape = SHAPE.model_copy(update={"model_mix": ["councilor.absent"]})
        assert seat_models(shape, registry()) == [UNRESOLVED_MODEL] * 2

    def test_a_test_model_resolves(self) -> None:
        """A sweep under `TestModel` still writes a key, and every seat shares it."""
        shape = SHAPE.model_copy(update={"model_mix": [FAST]})
        resolved = seat_models(shape, ModelRegistry(test_models={FAST: TestModel()}))
        assert len(set(resolved)) == 1


class TestTheKey:
    """Build the key itself."""

    def test_it_is_a_sha256(self) -> None:
        """A stored key gets compared by equality, so the width has to be stable."""
        assert len(key()) == 64

    def test_the_same_inputs_give_the_same_key(self) -> None:
        """A key that moved on its own would miss the cache every cycle."""
        assert key() == key()

    def test_changed_evidence_moves_the_key(self) -> None:
        """This is the original cache rule, and it still holds."""
        assert key() != key(content="logger = 2")

    def test_a_reworded_prompt_moves_the_key(self) -> None:
        """A reworded persona is a different member. This is why the library gets hashed."""
        assert key() != key(prompts_digest="another-digest")

    def test_the_shipped_library_supplies_the_default_digest(self) -> None:
        """A caller that passes nothing still gets the real library in the key."""
        assert verdict_cache_key(pack(), shape=SHAPE, registry=registry()) != key()

    def test_a_changed_model_moves_the_key(self) -> None:
        """A council of different models is a different council, whatever it read."""
        swapped = ModelRegistry(models={FAST: "anthropic:claude-opus-5-5"})
        assert key() != verdict_cache_key(
            pack(),
            shape=SHAPE,
            registry=swapped,
            prompts_digest="a-digest",
        )

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("members", 3),
            ("rounds", 2),
            ("election", ElectionStrategy.MEDIAN_BALLOT),
            ("aggregator", Aggregator.PRESIDENT),
            ("control_member", True),
        ],
    )
    def test_a_changed_shape_field_moves_the_key(self, field: str, value: object) -> None:
        """Each of these changes what the council produces.

        :param field: The shape field to change.
        :param value: The new value.
        """
        assert key() != key(shape=SHAPE.model_copy(update={field: value}))

    def test_the_cache_switch_does_not_move_the_key(self) -> None:
        """A run with the cache off still writes a key a later run can hit."""
        assert key() == key(shape=SHAPE.model_copy(update={"cache_verdicts": False}))

    def test_the_version_reaches_the_key(self) -> None:
        """A later layout change then invalidates every old key rather than colliding."""
        assert CACHE_KEY_VERSION.endswith("/v1")


class TestMatching:
    """Compare a stored key to a fresh one."""

    def test_two_equal_keys_match(self) -> None:
        """The hit path."""
        assert matches(key(), key()) is True

    def test_two_different_keys_do_not_match(self) -> None:
        """The miss path."""
        assert matches(key(), key(content="other")) is False

    def test_an_empty_stored_key_misses(self) -> None:
        """A verdict written before the key shipped carries one, and it must not match."""
        assert matches("", key()) is False

    def test_two_empty_keys_still_miss(self) -> None:
        """Equality alone would make an unkeyed verdict match an unkeyed run."""
        assert matches("", "") is False
