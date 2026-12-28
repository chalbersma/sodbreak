"""Tests for the commit co-author line the loop writes.

No test here makes a network call. ``genai-prices`` ships its price table as a module, so a
name lookup reads local data.

Four properties carry the weight.

1. **A model that wrote nothing earns no credit.** ``TestModel`` makes no call, so the test
   model, an empty string, and a string that is not a model string all return ``None``.
2. **One model earns one line.** A cycle whose plan and whose code came from the same model
   says so once. The request asked for a separate line only when the models differ.
3. **A guessed domain never ships.** A provider absent from the table gets a reserved
   ``.invalid`` name rather than a domain this code invented.
4. **An unknown model keeps its raw reference.** A name the price table does not hold is
   plain rather than pretty, and it is never wrong.
"""

from __future__ import annotations

import pytest

from sodbreak.llm import authors

#: A model the price table holds, so it gets a display name.
KNOWN = "anthropic:claude-opus-5-5"

#: A model the price table does not hold. The provider is known and the model is not.
UNKNOWN_MODEL = "fireworks:deepseek-v3"

#: A gateway rather than a vendor, so no domain is correct for it.
GATEWAY = "litellm:my-model"


class TestTheModelsThatEarnNothing:
    """A credit is a claim, so an absent model gets none."""

    @pytest.mark.parametrize("model", ["", "   ", "test", " test ", "nonsense", "no-colon-here"])
    def test_nothing_wrote_it(self, model: str) -> None:
        assert authors.author_for(model) is None

    def test_the_test_model_is_not_a_co_author(self) -> None:
        """``TestModel`` makes no call and writes no code, so crediting it would be false."""
        assert authors.author_for("test") is None

    def test_a_dropped_model_leaves_no_blank_line(self) -> None:
        """A blank entry in the trailer block would read as an empty credit."""
        assert authors.authors_for(["test", "", KNOWN]) == [authors.author_for(KNOWN)]


class TestTheDisplayName:
    """The price table already holds a name per model, so this project keeps no table."""

    def test_a_known_model_gets_its_published_name(self) -> None:
        assert authors.display_name("anthropic", "claude-opus-5-5") == "Claude Opus 5.5"

    def test_an_unknown_model_keeps_its_reference(self) -> None:
        """A raw reference is plain rather than pretty. It is also never wrong."""
        assert authors.display_name("fireworks", "deepseek-v3") == "deepseek-v3"

    def test_an_unknown_provider_keeps_the_reference(self) -> None:
        assert authors.display_name("nowhere", "some-model") == "some-model"


class TestTheAddress:
    """Nothing here reaches a person, and an unknown provider says so."""

    def test_a_known_provider_gets_its_domain(self) -> None:
        assert authors.address_for("anthropic") == "noreply@anthropic.com"

    def test_an_unknown_provider_gets_a_reserved_name(self) -> None:
        """RFC 2606 reserves ``.invalid``, so this address resolves nowhere."""
        assert authors.address_for("litellm") == "noreply@litellm.invalid"

    def test_every_table_entry_is_a_domain(self) -> None:
        """An entry with no dot would build an address no reader could place."""
        for provider, domain in authors.PROVIDER_DOMAINS.items():
            assert "." in domain, provider
            assert not domain.startswith("http"), provider

    def test_no_table_entry_uses_the_reserved_name(self) -> None:
        """A known provider with a reserved domain would be a contradiction."""
        for provider, domain in authors.PROVIDER_DOMAINS.items():
            assert not domain.endswith(f".{authors.NO_DOMAIN_TLD}"), provider


class TestTheWholeValue:
    """git reads one ``name <address>`` pair, so the two halves join here."""

    def test_a_known_model_reads_as_a_person(self) -> None:
        assert authors.author_for(KNOWN) == "Claude Opus 5.5 <noreply@anthropic.com>"

    def test_an_unknown_model_still_names_its_provider(self) -> None:
        assert authors.author_for(UNKNOWN_MODEL) == "deepseek-v3 <noreply@fireworks.ai>"

    def test_a_gateway_names_no_vendor(self) -> None:
        assert authors.author_for(GATEWAY) == "my-model <noreply@litellm.invalid>"

    @pytest.mark.parametrize("model", [KNOWN, UNKNOWN_MODEL, GATEWAY])
    def test_the_value_fits_one_line(self, model: str) -> None:
        """A newline in a trailer value would split one credit into two broken lines."""
        value = authors.author_for(model)
        assert value is not None
        assert "\n" not in value
        assert value.endswith(">")


class TestOneLinePerModel:
    """The request asked for a separate line only when the models differ."""

    def test_one_model_in_two_stages_earns_one_line(self) -> None:
        assert authors.authors_for([KNOWN, KNOWN]) == ["Claude Opus 5.5 <noreply@anthropic.com>"]

    def test_two_models_earn_two_lines(self) -> None:
        assert authors.authors_for([KNOWN, UNKNOWN_MODEL]) == [
            "Claude Opus 5.5 <noreply@anthropic.com>",
            "deepseek-v3 <noreply@fireworks.ai>",
        ]

    def test_the_order_is_the_order_the_stages_ran(self) -> None:
        """The plan came first, so the president reads first."""
        assert authors.authors_for([UNKNOWN_MODEL, KNOWN])[0].startswith("deepseek-v3")

    def test_a_test_run_credits_nobody(self) -> None:
        assert authors.authors_for(["test", "test"]) == []

    def test_no_model_at_all_credits_nobody(self) -> None:
        assert authors.authors_for([]) == []
