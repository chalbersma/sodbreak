"""Hold a loaded target set and answer the questions the loop asks.

The main question is "which targets are active at this maturity". A target becomes active
when its maturity value is at or below the project maturity, and only an ``Enforced`` target
ever runs. So a project at maturity 1 scores against a handful of targets, which is what
keeps the first cycles cheap.

The registry is immutable after it loads. Each cycle reads one set, and a set that changed
mid cycle would score two stages against two standards.

A note on cost, because it drives one design choice here. At maturity 10 roughly thirty
targets are active. Thirty targets, five members, and two rounds is three hundred model
calls for one Improve stage, and Observe repeats it. :meth:`TargetRegistry.active` is
therefore the one call that decides the bill, and the maturity ladder is the control.
"""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING

from sodbreak.models.target import Target, TargetStatus
from sodbreak.targets import library_path
from sodbreak.targets.loader import TargetFileError, load_directory

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Iterable, Iterator
    from pathlib import Path

__all__ = [
    "TargetRegistry",
    "UnknownTargetError",
    "load_registry",
]


class UnknownTargetError(KeyError):
    """A caller asked for a target id the registry does not hold.

    The message lists the near matches, because the usual cause is a typo in a command or
    in a plan step trailer.
    """


class TargetRegistry:
    """An immutable set of targets, indexed by id.

    Build one with :func:`load_registry` rather than calling this directly, so the shipped
    library and a project directory load the same way.
    """

    def __init__(self, targets: Iterable[Target]) -> None:
        """Index the targets by id.

        :param targets: The loaded targets. The order does not matter, because the registry
            sorts by id.
        :raises ValueError: Two targets share an id.
        """
        indexed: dict[str, Target] = {}
        for target in sorted(targets, key=lambda item: item.id):
            if target.id in indexed:
                raise ValueError(f"two targets share the id {target.id!r}")
            indexed[target.id] = target
        self._targets = indexed

    def __len__(self) -> int:
        """Return how many targets the registry holds.

        :returns: The count, including draft and retired targets.
        """
        return len(self._targets)

    def __iter__(self) -> Iterator[Target]:
        """Yield every target in id order.

        :yields: One target per entry, draft and retired included.
        """
        return iter(self._targets.values())

    def __contains__(self, target_id: object) -> bool:
        """Report whether the registry holds one id.

        :param target_id: The id to test.
        :returns: True when the id is present.
        """
        return target_id in self._targets

    def get(self, target_id: str) -> Target:
        """Return one target by id.

        :param target_id: The target id.
        :raises UnknownTargetError: No target carries that id.
        :returns: The target.
        """
        try:
            return self._targets[target_id]
        except KeyError as exc:
            raise UnknownTargetError(
                f"no target with the id {target_id!r}. {self._suggest(target_id)}"
            ) from exc

    def ids(self) -> list[str]:
        """Return every target id in order.

        :returns: The ids.
        """
        return list(self._targets)

    def overlay(self, targets: Iterable[Target], *, disabled: Iterable[str] = ()) -> TargetRegistry:
        """Return a new registry with these targets laid over this one.

        A project supplies its own targets and turns some shipped ones off. An overlay with
        an id this registry holds replaces that target. An overlay with a new id adds one.
        An id in ``disabled`` drops out, and that wins over an overlay of the same id,
        because a person who disabled a target and also replaced it has not decided.

        The result is a new registry. This one does not change, so a cycle that holds it
        keeps scoring against the set it started with.

        :param targets: The targets to add or replace.
        :param disabled: The target ids to leave out.
        :returns: The new registry.
        """
        dropped = set(disabled)
        merged = {target.id: target for target in self._targets.values()}
        for target in targets:
            merged[target.id] = target
        return TargetRegistry(
            target for target_id, target in merged.items() if target_id not in dropped
        )

    def active(self, project_maturity: int) -> list[Target]:
        """Return the targets that get scored at one maturity.

        :param project_maturity: The current project maturity, from 1 to 10.
        :returns: The active targets, in id order. A draft or retired target never appears.
        """
        return [target for target in self if target.is_active(project_maturity)]

    def enforced(self) -> list[Target]:
        """Return every enforced target, whatever its maturity.

        :returns: The enforced targets, in id order.
        """
        return [target for target in self if target.status is TargetStatus.ENFORCED]

    def by_tag(self, *tags: str) -> list[Target]:
        """Return the targets carrying any one of the given tags.

        The match is a union rather than an intersection. A sweep asks for the security
        targets or the style targets, and it never asks for a target that is both.

        :param tags: The tags to match. A tag is compared in lowercase.
        :returns: The matching targets, in id order.
        """
        wanted = {tag.strip().lower() for tag in tags if tag.strip()}
        if not wanted:
            return []
        return [target for target in self if wanted & set(target.tags)]

    def by_maturity(self) -> dict[int, list[Target]]:
        """Group the enforced targets by their maturity value.

        The dashboard plots the score per maturity band rather than one global average,
        because raising maturity activates new targets that start low by definition. This
        gives it the bands.

        :returns: One entry per maturity value present, in ascending order.
        """
        bands: dict[int, list[Target]] = {}
        for target in self.enforced():
            bands.setdefault(target.maturity, []).append(target)
        return {maturity: bands[maturity] for maturity in sorted(bands)}

    def tags(self) -> dict[str, int]:
        """Count how many targets carry each tag.

        :returns: One entry per tag, ordered by count and then by name.
        """
        counter: Counter[str] = Counter()
        for target in self:
            counter.update(set(target.tags))
        return dict(sorted(counter.items(), key=lambda item: (-item[1], item[0])))

    def summary(self) -> dict[str, object]:
        """Return a short report of what the registry holds.

        ``sodbreak targets validate`` prints this, and the web dashboard shows it.

        :returns: The counts a reader needs to see the library at a glance.
        """
        statuses: Counter[str] = Counter(str(target.status) for target in self)
        return {
            "targets": len(self),
            "status": dict(sorted(statuses.items())),
            "maturity": {
                maturity: len(targets) for maturity, targets in self.by_maturity().items()
            },
            "tags": self.tags(),
        }

    def _suggest(self, target_id: str) -> str:
        """Build the "did you mean" part of an unknown id message.

        The match is a shared prefix rather than an edit distance. A target id is a
        hyphenated path such as ``owasp-a05-injection``, so a prefix finds the family.

        :param target_id: The id the caller asked for.
        :returns: A sentence naming the near matches, or the count of known ids.
        """
        stem = target_id.split("-")[0].lower()
        near = [known for known in self._targets if known.startswith(stem)]
        if near:
            return f"Near matches: {', '.join(near[:5])}"
        return f"The registry holds {len(self._targets)} targets. Run sodbreak targets list"


def load_registry(directory: Path | None = None) -> TargetRegistry:
    """Load a registry from a directory, or from the shipped library.

    :param directory: A directory holding target files. ``None`` loads the shipped library.
    :raises TargetFileError: The directory is missing, or a file fails validation.
    :returns: The loaded registry.
    """
    root = directory if directory is not None else library_path()
    targets = load_directory(root)
    if not targets:
        raise TargetFileError(f"{root} holds no target file. A target file ends in .md")
    return TargetRegistry(targets)
