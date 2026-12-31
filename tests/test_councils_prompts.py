"""Cover the prompt library loader.

Three tests here protect a property rather than a line of code. Every prompt type the code
asks for has to exist in the library, because a missing file reaches a model as nothing.
Every placeholder a file names has to be supplied, because an unsupplied one raises at the
moment the council would have run. And the digest has to change when the text changes,
because the verdict cache rests on it.
"""

from __future__ import annotations

import hashlib

import pytest

from sodbreak.councils.prompts import (
    PROMPT_FILENAME,
    PromptError,
    library_digest,
    library_path,
    load_prompt,
    placeholders,
    prompt_names,
    render,
)

#: Every prompt type a call site in :mod:`sodbreak.councils` loads by name. A rename that
#: misses one file fails here rather than inside a council run.
EXPECTED = (
    "brief",
    "brief.no-previous",
    "brief.previous",
    "discussion",
    "discussion.no-others",
    "nomination",
    "persona",
    "persona.contrarian",
    "persona.deep",
    "persona.fast",
    "persona.planner",
    "plan.branch",
    "plan.draft",
    "plan.merge",
    "plan.nomination",
    "plan.rejection",
    "plan.revision",
    "plan.revision.no-others",
    "plan.scope.framework",
    "plan.scope.ticket",
    "plan.scope.ticket.no-targets",
    "pr.ask",
    "summary.day",
    "verdict",
    "verdict.previous",
)


class TestFindingTheLibrary:
    """Locate the shipped files."""

    def test_the_library_is_a_real_directory(self) -> None:
        """A wheel that dropped the data files fails here rather than at the first council."""
        assert library_path().is_dir()

    def test_every_name_holds_a_prompt_file(self) -> None:
        """Discovery rests on the file name, so a directory without one is not a type."""
        for name in prompt_names():
            assert (library_path() / name / PROMPT_FILENAME).is_file()

    def test_the_readme_is_not_a_prompt_type(self) -> None:
        """A file at the top level must not become a prompt type."""
        assert "README.md" not in prompt_names()


class TestTheExpectedPromptTypes:
    """Hold the library and the call sites together."""

    @pytest.mark.parametrize("name", EXPECTED)
    def test_the_library_carries_it(self, name: str) -> None:
        """A council asks for this name, so the file has to exist.

        :param name: The prompt type.
        """
        assert name in prompt_names()

    def test_the_library_carries_nothing_else(self) -> None:
        """An orphan prompt nobody loads is dead weight, and the digest still covers it."""
        assert set(prompt_names()) == set(EXPECTED)

    def test_no_file_is_empty(self) -> None:
        """An empty prompt reaches a model as nothing at all."""
        for name in prompt_names():
            assert load_prompt(name).strip()


class TestLoadingOnePrompt:
    """Read one file."""

    def test_the_text_comes_back_without_a_trailing_newline(self) -> None:
        """A prompt gets joined into a larger one, so a stray blank line would show."""
        assert not load_prompt("persona").endswith("\n")

    def test_an_unknown_name_names_what_the_library_carries(self) -> None:
        """A typo in a call site has to say what the right name would have been."""
        with pytest.raises(PromptError, match="no prompt type 'nope'"):
            load_prompt("nope")

    def test_the_message_lists_the_known_names(self) -> None:
        """The fix is then one step rather than a directory listing."""
        with pytest.raises(PromptError, match="persona"):
            load_prompt("nope")


class TestThePlaceholders:
    """Read what a file asks the call site for."""

    def test_a_file_with_no_placeholder_reports_none(self) -> None:
        """The shared persona takes no value.

        An empty set is the right answer, not an error.
        """
        assert placeholders("persona") == frozenset()

    def test_a_file_reports_every_name_it_uses(self) -> None:
        """A call site supplies these, so a test can compare the two sets."""
        assert placeholders("brief.previous") == frozenset({"level"})

    def test_no_file_carries_a_format_spec(self) -> None:
        """A number arrives formatted, so a spec in a file would format it twice."""
        for name in prompt_names():
            assert ":" not in "".join(placeholders(name))


class TestRendering:
    """Fill the placeholders."""

    def test_a_value_reaches_the_text(self) -> None:
        """This is the whole job."""
        assert "level 4" in render("brief.previous", level=4)

    def test_a_missing_value_names_the_placeholder(self) -> None:
        """A council must not send a model the literal text `{level}`."""
        with pytest.raises(PromptError, match="'level'"):
            render("brief.previous")

    def test_the_message_names_what_the_call_did_supply(self) -> None:
        """A wrong keyword is the common case, and the two lists show it."""
        with pytest.raises(PromptError, match="only: wrong"):
            render("brief.previous", wrong=1)

    def test_an_empty_call_says_nothing_rather_than_an_empty_list(self) -> None:
        """A bare comma would read as a formatting bug in the message itself."""
        with pytest.raises(PromptError, match="only: nothing"):
            render("brief.previous")

    def test_a_brace_in_a_value_survives(self) -> None:
        """Evidence holds code, and code holds braces. Only the file gets formatted."""
        assert "{'a': 1}" in render("brief.previous", level="{'a': 1}")

    def test_a_spare_value_is_not_an_error(self) -> None:
        """A persona that drops its `{common}` placeholder still renders."""
        assert render("persona.planner", common="unused").startswith("You write the plan")


class TestTheLibraryDigest:
    """Hash the whole library for the verdict cache."""

    def test_the_digest_is_a_sha256(self) -> None:
        """The cache key folds it in, so the width has to be stable."""
        assert len(library_digest()) == 64

    def test_the_digest_is_stable_across_calls(self) -> None:
        """A cache key that moved on its own would miss every time."""
        assert library_digest() == library_digest()

    def test_the_digest_covers_every_name_and_every_text(self) -> None:
        """A renamed prompt changes the hash, and so does a reworded one.

        The test rebuilds the digest from the parts rather than holding one constant. A hard
        coded digest would need an edit every time a person rewords a prompt, and that edit
        is exactly the signal the cache exists to catch.
        """
        expected = hashlib.sha256()
        for name in prompt_names():
            expected.update(name.encode("utf-8"))
            expected.update(b"\0")
            expected.update(load_prompt(name).encode("utf-8"))
            expected.update(b"\0")
        assert library_digest() == expected.hexdigest()
