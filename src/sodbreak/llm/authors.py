"""Name the models that co-authored a commit.

A cycle writes code that up to three models shaped. The meta council president merged the
plan, the Act model carried it out, and a repair pass may have got it past the checks. A
commit that names none of them hides who wrote it.

So :func:`authors_for` turns a model string into one ``Co-authored-by`` value, and
:func:`sodbreak.forges.workspace.commit_message` writes it as a trailer. The convention is
the one the AI tools already share, and git and both forges already read it.

::

    Co-authored-by: Claude Opus 5.5 <noreply@anthropic.com>

The value carries a display name and an address. Each half has its own rule, because each
half can be wrong in its own way.

The display name comes from the price table
    ``genai-prices`` ships a name per model, and :mod:`sodbreak.llm.usage` already reads
    that package for the dollar figure. So ``claude-opus-5-5`` becomes ``Claude Opus 5.5``
    with no table of this project's own. A model the table does not hold keeps its raw
    reference, such as ``deepseek-v3``. A raw reference is plain rather than pretty, and it
    is never wrong.

The address comes from a short provider table
    :data:`PROVIDER_DOMAINS` maps a provider to the domain a reader would expect. An absent
    provider gets ``noreply@<provider>.invalid``. ``.invalid`` is reserved, so that address
    can never reach a real mailbox. Two cases land there on purpose. A gateway such as
    ``litellm`` is not a vendor, so no domain is correct for it. And a provider this table
    has never heard of gets an honest answer rather than a guessed domain.

No address here belongs to a person. A model is not a git account, and no forge maps one of
these addresses to a user. The trailer is a label a reader reads, not a mailbox.

The test model writes no trailer at all. ``TestModel`` makes no call and writes no code, so
crediting it would be a false claim. :func:`author_for` returns ``None`` for it, and
:func:`authors_for` drops it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from genai_prices import data

from sodbreak.llm.registry import TEST_MODEL, split_model_string

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    "NO_DOMAIN_TLD",
    "PROVIDER_DOMAINS",
    "address_for",
    "author_for",
    "authors_for",
    "display_name",
]

PROVIDER_DOMAINS = {
    "anthropic": "anthropic.com",
    "bedrock": "amazon.com",
    "cerebras": "cerebras.ai",
    "cloudflare": "cloudflare.com",
    "cohere": "cohere.com",
    "deepseek": "deepseek.com",
    "fireworks": "fireworks.ai",
    "google": "google.com",
    "google-cloud": "google.com",
    "groq": "groq.com",
    "heroku": "heroku.com",
    "huggingface": "huggingface.co",
    "meta": "meta.com",
    "mistral": "mistral.ai",
    "openai": "openai.com",
    "openai-chat": "openai.com",
    "snowflake": "snowflake.com",
    "xai": "x.ai",
}
"""The domain each provider prefix gets in a commit trailer.

The keys are pydantic-ai provider prefixes. The table holds a provider only when the domain
is certain. A guessed domain reads as a fact and is worse than no domain, so an uncertain
provider is absent on purpose and falls back to :data:`NO_DOMAIN_TLD`.
"""

NO_DOMAIN_TLD = "invalid"
"""The top level domain an unknown provider gets.

RFC 2606 reserves this name, so it resolves nowhere. That is the point. A provider with no
entry in :data:`PROVIDER_DOMAINS` then gets an address that cannot reach anybody.
"""

#: The trailer name a commit message writes. git and both forges read it case insensitively.
TRAILER = "Co-authored-by"


def display_name(provider: str, reference: str) -> str:
    """Return the human name for one model.

    ``genai-prices`` holds the name, and this reads its shipped snapshot rather than its
    price calculator. The snapshot is a plain module in the same package
    :mod:`sodbreak.llm.usage` already depends on, so this costs no new dependency.

    :param provider: The provider prefix, such as ``anthropic``.
    :param reference: The model reference, such as ``claude-opus-5-5``.
    :returns: The display name, or the unchanged reference when the table holds no name.
    """
    for entry in data.providers:
        if entry.id != provider:
            continue
        try:
            model = entry.find_model(reference)
        except LookupError:  # pragma: no cover - find_model reports an absent model as None
            return reference
        if model is not None and model.name:
            return model.name
        return reference
    return reference


def address_for(provider: str) -> str:
    """Return the address one provider gets.

    :param provider: The provider prefix, such as ``fireworks``.
    :returns: A ``noreply`` address. An unknown provider gets a reserved domain that
        resolves nowhere.
    """
    domain = PROVIDER_DOMAINS.get(provider, f"{provider}.{NO_DOMAIN_TLD}")
    return f"noreply@{domain}"


def author_for(model: str) -> str | None:
    """Return the ``Co-authored-by`` value for one model string.

    :param model: A ``provider:model`` string, such as ``anthropic:claude-opus-5-5``.
    :returns: The trailer value, or ``None`` when no model wrote anything. An empty string,
        the test model, and a string that is not a model string all return ``None``.
    """
    if not model.strip():
        return None
    try:
        provider, reference = split_model_string(model)
    except ValueError:
        return None
    if provider == TEST_MODEL:
        return None
    return f"{display_name(provider, reference)} <{address_for(provider)}>"


def authors_for(models: Iterable[str]) -> list[str]:
    """Return one trailer value per distinct model, in the order given.

    One model that ran two stages earns one line rather than two. A cycle whose plan and
    whose code came from the same model says so once.

    :param models: The model strings, in the order the stages ran.
    :returns: The trailer values, with no repeat and nothing empty.
    """
    authors: list[str] = []
    for model in models:
        author = author_for(model)
        if author is not None and author not in authors:
            authors.append(author)
    return authors
