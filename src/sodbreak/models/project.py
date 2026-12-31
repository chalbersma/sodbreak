"""A project, its secrets, its target overrides, and a rejected cycle.

One deployment runs several projects. Each one has its own Jira queue, its own repository,
its own maturity rule, its own members, and its own overrides. :class:`ProjectConfig` holds
all of that, and an owner edits it from a page or a command. The TOML file still exists, and
it seeds the first project on a fresh store. After that the record is the truth.

The record sits beside :class:`~sodbreak.models.score.ProjectState` rather than inside it.
The state record is written by the engine every cycle and by the queue switch, and an admin
edit must not race those writes.

**No secret value is in this module as plain text.** :class:`ProjectSecret` holds a
ciphertext, and :class:`~sodbreak.projects.secrets.SecretStore` is the one thing that reads
it back. A page lists names and nothing else.

:var PROJECT_ID_PATTERN: The shape a project id takes.
:var SECRET_NAME_PATTERN: The shape a secret name takes.
"""

from __future__ import annotations

import enum
import re
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator

from sodbreak.config import BudgetSettings, ForgeSettings, JiraSettings, ProjectRules
from sodbreak.models.auth import Role, normalize_user_id
from sodbreak.models.target import TARGET_ID_PATTERN

__all__ = [
    "PROJECT_ID_PATTERN",
    "SECRET_NAME_PATTERN",
    "ProjectConfig",
    "ProjectSecret",
    "Rejection",
    "SecretKind",
    "SecretUse",
    "TargetOverride",
    "rejection_lines",
]

#: A project id is lower case, with words joined by a hyphen. It reaches a partition key and
#: a URL, so it carries the same shape a target id does.
PROJECT_ID_PATTERN = TARGET_ID_PATTERN

#: A secret name is shaped like an environment variable, because that is what it becomes
#: inside a sandbox and what it replaces on the host.
SECRET_NAME_PATTERN = r"^[A-Z][A-Z0-9_]*$"


class ProjectConfig(BaseModel):
    """What one project is, and who may touch it.

    :attr:`jira`, :attr:`forge`, and :attr:`rules` reuse the settings models, so the
    validators that guard the TOML file guard this record too. An epic from the wrong
    project fails here the same way it fails at startup.

    :attr:`acl` maps a user id to a :class:`~sodbreak.models.auth.Role`. A platform admin
    needs no entry.

    :attr:`models` and :attr:`budget` are overlays. Each one names only the keys it changes,
    and :meth:`sodbreak.config.Settings.for_project` lays them over the global table.
    """

    id: str = Field(pattern=PROJECT_ID_PATTERN, min_length=1)
    name: str = Field(default="", description="What a page calls it. Empty shows the id.")
    enabled: bool = True
    jira: JiraSettings = Field(default_factory=JiraSettings)
    forge: ForgeSettings = Field(default_factory=ForgeSettings)
    rules: ProjectRules = Field(default_factory=ProjectRules)
    acl: dict[str, Role] = Field(
        default_factory=dict,
        description="A user id mapped to the role it holds here.",
    )
    models: dict[str, str] = Field(
        default_factory=dict,
        description="A role name mapped to a model string. It overlays the global table.",
    )
    budget: dict[str, Any] = Field(
        default_factory=dict,
        description="Budget fields this project changes. It overlays the global table.",
    )
    max_jobs: int | None = Field(
        default=None,
        ge=1,
        description=(
            "How many ephemeral worker Jobs the dispatcher may run for this project at "
            "once. None reads dispatch.max_jobs_per_project. A platform admin sets it, "
            "because a Job is cluster capacity every project shares."
        ),
    )
    disabled_targets: list[str] = Field(
        default_factory=list,
        description="Shipped target ids this project does not score.",
    )
    created_by: str = ""
    updated_by: str = ""
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @field_validator("acl")
    @classmethod
    def _one_spelling_per_member(cls, value: dict[str, Role]) -> dict[str, Role]:
        """Normalize every member id, so a grant and a login agree on the spelling.

        :param value: The ACL as supplied.
        :returns: The ACL with normalized ids.
        """
        return {normalize_user_id(user_id): role for user_id, role in value.items()}

    @field_validator("budget")
    @classmethod
    def _budget_keys_exist(cls, value: dict[str, Any]) -> dict[str, Any]:
        """Refuse a budget overlay that names a field the budget does not have.

        An unknown key would drop in silence, and a person who typed ``max_cycle_usd`` with
        a typo would believe a ceiling applied. The overlay also has to validate as a whole
        budget, so a negative value fails here rather than deep in a cycle.

        :param value: The overlay.
        :raises ValueError: A key is unknown, or the merged budget fails validation.
        :returns: The overlay unchanged.
        """
        unknown = sorted(set(value) - set(BudgetSettings.model_fields))
        if unknown:
            raise ValueError(f"budget names no such field: {', '.join(unknown)}")
        BudgetSettings.model_validate({**BudgetSettings().model_dump(), **value})
        return value

    @field_validator("disabled_targets")
    @classmethod
    def _target_ids_are_shaped(cls, value: list[str]) -> list[str]:
        """Refuse a disabled target id that no target could carry.

        :param value: The ids.
        :raises ValueError: An id does not match the target id shape.
        :returns: The ids, sorted and de-duplicated.
        """
        pattern = re.compile(TARGET_ID_PATTERN)
        bad = [target_id for target_id in value if not pattern.match(target_id)]
        if bad:
            raise ValueError(f"not a target id: {', '.join(bad)}")
        return sorted(set(value))

    @property
    def status(self) -> str:
        """Return the value the status index holds for this record.

        :returns: ``enabled`` or ``disabled``.
        """
        return "enabled" if self.enabled else "disabled"

    def title(self) -> str:
        """Return the name a page shows.

        :returns: The name, or the id when no name is set.
        """
        return self.name or self.id

    def role_of(self, user_id: str) -> Role | None:
        """Return the role one user holds here.

        :param user_id: The user id, in any spelling.
        :returns: The role, or ``None`` when the ACL holds no entry.
        """
        try:
            return self.acl.get(normalize_user_id(user_id))
        except ValueError:
            return None

    def can_run(self) -> bool:
        """Report whether a worker can poll this project at all.

        A project with no Jira site has no queue, so a worker skips it. A page still renders
        it, because a person may be setting it up.

        :returns: True when the Jira site and the epic are both set.
        """
        return bool(self.jira.url and self.jira.epic)


class SecretKind(enum.StrEnum):
    """What one project secret is for. A page groups by it, and nothing else reads it."""

    #: A Jira or forge credential the host side uses.
    CREDENTIAL = "credential"
    #: A model provider key.
    API_KEY = "api_key"
    #: Anything else a run needs.
    OTHER = "other"


class SecretUse(enum.StrEnum):
    """Which kind of run may read a sandbox secret.

    A project talks to several tools, and not every run should see every one. An ops errand
    that reads a third party dashboard needs that tool's key, and an Act cycle that delivers
    a pull request must not, because a value the agent can read is a value a pull request
    can carry out of the system. So a secret marked for the sandbox also says which runs it
    reaches, and the sandbox for any other run never holds it.

    ``CYCLE`` covers the Act stage, its repair pass, a requested turn, and a rebase, which all
    edit the repository. ``OPS`` covers an ops errand. ``PLANNING`` covers a report and a
    tickets errand, which read the repository and write to Jira.
    """

    CYCLE = "cycle"
    OPS = "ops"
    PLANNING = "planning"


class ProjectSecret(BaseModel):
    """One encrypted value a project owns.

    :attr:`ciphertext` is a Fernet token. The plain value exists in memory for the length of
    a call that needs it, and in no record, log, page, or transcript.

    :attr:`expose_to_sandbox` lets the value reach an Act sandbox as an environment variable.
    Leave it off for a credential the host side uses, such as a forge token, because the
    agent never needs it. :attr:`uses` then says which runs' sandboxes get it. A record an
    older build wrote names none, which reads as every run, so nothing an owner set before
    the field existed stops reaching the sandbox it reached.
    """

    project_id: str = Field(min_length=1)
    name: str = Field(pattern=SECRET_NAME_PATTERN, min_length=1)
    ciphertext: str = Field(min_length=1)
    kind: SecretKind = SecretKind.OTHER
    expose_to_sandbox: bool = False
    uses: list[SecretUse] = Field(
        default_factory=lambda: list(SecretUse),
        description="The runs whose sandbox may read this. Empty means every run.",
    )
    note: str = Field(default="", description="What the value is for, in one line.")
    set_by: str = ""
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def reaches(self, use: SecretUse | str) -> bool:
        """Say whether one kind of run's sandbox may read this secret.

        :param use: The run kind.
        :returns: True when the secret is marked for the sandbox and names that use, or
            names none at all.
        """
        return self.expose_to_sandbox and (not self.uses or SecretUse(use) in self.uses)


class TargetOverride(BaseModel):
    """One target a project supplies or replaces.

    :attr:`source` is the whole markdown file, frontmatter included. The catalog parses it
    with the same loader the shipped library uses, so an override meets the same rules a
    file does. The id comes from the frontmatter and :attr:`target_id` repeats it for the
    key.
    """

    project_id: str = Field(min_length=1)
    target_id: str = Field(pattern=TARGET_ID_PATTERN, min_length=3)
    source: str = Field(min_length=1)
    set_by: str = ""
    created_at: datetime | None = None
    updated_at: datetime | None = None


class Rejection(BaseModel):
    """A person rejected what one successful cycle delivered.

    The note is what the next cycle reads. The Plan stage and the Act stage both render it,
    so the next plan knows what went wrong and what to do instead.
    """

    issue_key: str = Field(min_length=1)
    cycle_id: str = Field(min_length=1)
    note: str = Field(default="", description="What went wrong, and what to do next time.")
    by: str = Field(min_length=1)
    at: datetime

    def line(self) -> str:
        """Render this rejection as one line for a prompt.

        The Plan prompt and the Act prompt both render the history, and one method keeps
        the two from drifting. The note is the person's own words and goes in whole.

        :returns: The line.
        """
        note = self.note.strip() or "(no note was written)"
        return f"- {self.at:%Y-%m-%d} by {self.by}, cycle {self.cycle_id}: {note}"


def rejection_lines(rejections: list[Rejection]) -> str:
    """Render a rejection history as the text a prompt carries.

    :param rejections: The rejections, oldest first.
    :returns: One line per rejection, or an empty string when there is none.
    """
    return "\n".join(rejection.line() for rejection in rejections)
