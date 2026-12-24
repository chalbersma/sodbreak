"""A target, which is one markdown policy file with YAML frontmatter.

A target says what "good" means for one concern. The frontmatter carries the metadata. The
markdown body carries the guidance a council reads.

Two frontmatter blocks carry the weight. ``evidence`` tells the pack builder what to
gather, so a council reads the right files rather than a file tree. ``rubric`` anchors five
levels, each naming the evidence that justifies it, so a ballot picks a level instead of
inventing a number. A file with no ``rubric`` block fails validation.

:var TARGET_ID_PATTERN: The shape a target id must match.
"""

from __future__ import annotations

import enum
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

from sodbreak.models.score import RUBRIC_LEVELS

__all__ = [
    "TARGET_ID_PATTERN",
    "EvidenceSpec",
    "Target",
    "TargetStatus",
]

#: A target id is lowercase, with words joined by a hyphen. The id reaches a DynamoDB sort
#: key, a SARIF rule id, and a commit trailer, so it stays free of a space or a slash.
TARGET_ID_PATTERN = r"^[a-z0-9]+(-[a-z0-9]+)*$"


class TargetStatus(enum.StrEnum):
    """The lifecycle of a policy file.

    The values match the ``status`` frontmatter key, including the capital letter, so the
    file reads as prose. A ``RETIRED`` target never runs.
    """

    DRAFT = "Draft"
    ENFORCED = "Enforced"
    RETIRED = "Retired"


class EvidenceSpec(BaseModel):
    """What a council needs to read before it scores one target.

    No council shape can beat its input. A pack that dumps a file tree and some excerpts
    produces vocabulary matching rather than code reading, and then every sweep result
    measures the wrong thing. So each target declares its own evidence.
    """

    globs: list[str] = Field(
        default_factory=list,
        description="Path patterns the pack builder reads, such as src/**/web/*.py.",
    )
    greps: list[str] = Field(
        default_factory=list,
        description="Literal strings the pack builder searches for, such as login_required.",
    )
    commands: list[str] = Field(
        default_factory=list,
        description="Commands whose output joins the pack, such as a coverage report.",
    )

    def is_empty(self) -> bool:
        """Report whether the spec asks for nothing.

        :returns: True when no glob, grep, or command is declared.
        """
        return not (self.globs or self.greps or self.commands)


class Target(BaseModel):
    """One policy the councils score the project against.

    A target becomes active when its :attr:`maturity` value is at or below the project
    maturity. So a project at maturity 1 scores against a handful of targets, which keeps
    the first cycles cheap.
    """

    id: str = Field(pattern=TARGET_ID_PATTERN, min_length=3)
    title: str = Field(min_length=1)
    description: str = Field(min_length=1)
    maturity: int = Field(
        ge=1,
        le=10,
        description="The project maturity at which this target starts being evaluated.",
    )
    status: TargetStatus = TargetStatus.ENFORCED
    edition: str | None = Field(
        default=None,
        description="Which version of an external standard this file encodes, such as 2021.",
    )
    tags: list[str] = Field(default_factory=list)
    references: list[str] = Field(default_factory=list)
    evidence: EvidenceSpec = Field(default_factory=EvidenceSpec)
    rubric: dict[int, str] = Field(
        description="One anchor per rubric level. Every level from 1 to 5 needs an anchor.",
    )
    body: str = Field(
        default="",
        description="The markdown body, which the council reads as the guidance text.",
    )
    source_path: Path | None = Field(
        default=None,
        description="Where the file came from. The loader fills it, and no store holds it.",
    )

    @field_validator("rubric")
    @classmethod
    def _rubric_anchors_every_level(cls, value: dict[int, str]) -> dict[int, str]:
        """Reject a rubric that leaves a level unanchored.

        A missing anchor would let a member pick that level with nothing to justify it.
        The whole point of the rubric is that each level names its own evidence.

        :param value: The rubric from the frontmatter.
        :raises ValueError: A level is missing, extra, or anchored by an empty string.
        :returns: The unchanged rubric.
        """
        missing = sorted(set(RUBRIC_LEVELS) - set(value))
        if missing:
            raise ValueError(f"rubric is missing an anchor for level {missing}")
        extra = sorted(set(value) - set(RUBRIC_LEVELS))
        if extra:
            raise ValueError(f"rubric holds a level outside 1 to 5: {extra}")
        blank = sorted(level for level, text in value.items() if not text.strip())
        if blank:
            raise ValueError(f"rubric anchor is empty for level {blank}")
        return value

    @field_validator("tags")
    @classmethod
    def _tags_are_lowercase(cls, value: list[str]) -> list[str]:
        """Normalize the tags, so a filter does not miss a capitalized one.

        :param value: The tags from the frontmatter.
        :returns: The tags, lowercased and stripped.
        """
        return [tag.strip().lower() for tag in value if tag.strip()]

    def is_active(self, project_maturity: int) -> bool:
        """Report whether this target gets scored at a given project maturity.

        :param project_maturity: The current project maturity, from 1 to 10.
        :returns: True when the target runs. A retired or draft target never runs.
        """
        return self.status is TargetStatus.ENFORCED and self.maturity <= project_maturity

    def anchor(self, level: int) -> str:
        """Return the rubric anchor for one level.

        :param level: A rubric level from 1 to 5.
        :raises KeyError: The rubric holds no such level.
        :returns: The anchor text.
        """
        try:
            return self.rubric[level]
        except KeyError as exc:
            known = ", ".join(str(key) for key in sorted(self.rubric))
            raise KeyError(f"target {self.id!r} has no level {level}. Levels: {known}") from exc

    def rubric_text(self) -> str:
        """Render the rubric as prompt text, one line per level.

        Every member of a council reads the identical text, so the rendering lives here
        rather than in a prompt template.

        :returns: One line per level, in level order.
        """
        return "\n".join(f"{level}. {self.rubric[level]}" for level in sorted(self.rubric))
