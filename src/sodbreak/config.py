"""Configuration for sodbreak.

Three sources supply a value. A TOML file holds the defaults. The environment overrides
the file. A keyword argument overrides both. This order lets the Helm chart set everything
through a ConfigMap and a Secret, and it lets a test override one field.

Every environment variable carries the ``SODBREAK_`` prefix. A nested field accepts one
underscore or two, so ``SODBREAK_JIRA_URL`` and ``SODBREAK_JIRA__URL`` both set the Jira
site. :class:`UnderscoreEnvSettingsSource` does that, and it explains the one case that
still needs the double form.

Secrets never enter the TOML file. :class:`SecretDeniedTomlSource` drops a secret key if a
file supplies one, so a committed configuration file cannot carry a credential. Read
secrets from the environment, which `direnv` populates from an uncommitted ``.envrc``.

A private value is not a credential, and it still must stay out of a public repository.
``config/sodbreak.local.toml`` is the home for one. git ignores that file, it reads last,
and it wins over every other file. The Jira site, the JQL query, and the forge coordinates
belong there. A ``SODBREAK_`` variable beats it in turn, so a deployment needs no file.

:var DEFAULT_CONFIG_PATHS: The files :func:`load_settings` reads when the caller names none.
"""

from __future__ import annotations

import enum
import itertools
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, PrivateAttr, SecretStr, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Collection, Iterator, Mapping

    from sodbreak.models.project import ProjectConfig

# autodoc documents the names listed here and nothing else. Without the list it would also
# document every imported name, such as pydantic's Field, and then try to resolve that
# library's own forward references. That fails and raises a warning, which fails the docs
# build. So this list is load bearing, not decoration.
__all__ = [
    "DEFAULT_CONFIG_PATHS",
    "DEFAULT_TIMEZONE",
    "ISSUE_KEY_PATTERN",
    "PROCESS_FORGE_FIELDS",
    "PROJECT_SECRET_FIELDS",
    "SECRET_FIELD_NAMES",
    "ActSettings",
    "Aggregator",
    "AuthSettings",
    "BudgetSettings",
    "CouncilShape",
    "ElectionStrategy",
    "ExternalIssuer",
    "ForgeSettings",
    "GoldenSettings",
    "JiraSettings",
    "LoggingSettings",
    "PermissionsMode",
    "ProjectRules",
    "ProjectSettings",
    "ProviderKind",
    "ProviderSettings",
    "Sandbox",
    "SecretDeniedTomlSource",
    "Settings",
    "StorageSettings",
    "UnderscoreEnvSettingsSource",
    "WebSettings",
    "WorkerSettings",
    "default_config_paths",
    "load_settings",
    "single_underscore_aliases",
]

#: Files that supply defaults, in increasing order of precedence. The two ``local`` files are
#: git ignored, so each one holds a private value such as the Jira site or the forge
#: organization. Both tracked and both ignored names mirror each other, so a file in the
#: repository root behaves the same as one under ``config/``.
DEFAULT_CONFIG_PATHS: tuple[Path, ...] = (
    Path("config/sodbreak.toml"),
    Path("sodbreak.toml"),
    Path("config/sodbreak.local.toml"),
    Path("sodbreak.local.toml"),
)

#: The zone that names a day in a Jira summary comment. This is the one display zone in the
#: project. Every stored time is UTC and stays UTC, so nothing else reads it.
DEFAULT_TIMEZONE = "America/Los_Angeles"

#: The shape of a Jira issue key, such as ``ABC-12``. A project key starts with a letter and
#: carries letters, digits, and underscores after it.
ISSUE_KEY_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*-[0-9]+$")

#: Field names that a TOML file must never supply. See :class:`SecretDeniedTomlSource`.
SECRET_FIELD_NAMES: frozenset[str] = frozenset(
    {
        "jira_user",
        "jira_token",
        "github_token",
        "bitbucket_token",
        "forge_deploy_key",
        "forge_known_hosts",
        "web_secret_key",
        "oidc_client_secret",
        "api_token_key",
        "secrets_key",
    }
)

#: The project secret names that replace a global credential, mapped to the field each one
#: fills. :meth:`Settings.for_project` reads a project's secret store through this table, so
#: a project with its own ``JIRA_TOKEN`` reaches its own Jira site and every other project
#: keeps the one the environment supplies.
PROJECT_SECRET_FIELDS: dict[str, str] = {
    "JIRA_USER": "jira_user",
    "JIRA_TOKEN": "jira_token",
    "GITHUB_TOKEN": "github_token",
    "BITBUCKET_TOKEN": "bitbucket_token",
    "FORGE_DEPLOY_KEY": "forge_deploy_key",
    "FORGE_KNOWN_HOSTS": "forge_known_hosts",
}

#: The ``[forge]`` fields that describe the running process rather than the project: where
#: it keeps the bare mirrors and the worktrees. :meth:`Settings.for_project` keeps the
#: process's own values for these whatever the project record holds, and the catalog leaves
#: them at their defaults when it seeds a record from the settings.
PROCESS_FORGE_FIELDS = ("mirror_root", "worktree_root")

#: The project secret names that reach the repository, and what each one covers. The
#: project settings page and the secrets table both read this, so the two say the same
#: thing about a name.
FORGE_SECRET_ROLES: dict[str, str] = {
    "GITHUB_TOKEN": "git over HTTPS and the GitHub API",
    "BITBUCKET_TOKEN": "git over HTTPS and the Bitbucket API",
    "FORGE_DEPLOY_KEY": "git over SSH",
    "FORGE_KNOWN_HOSTS": "the SSH host keys of a self hosted forge",
    "JIRA_USER": "Jira",
    "JIRA_TOKEN": "Jira",
}


class Aggregator(enum.StrEnum):
    """How a council turns a set of ballots into one recorded score.

    ``MEDIAN`` is the default because a president is one sample, and one sample adds
    variance for nothing. The sweep tool measures both against the golden set, so the
    data settles which one a project should use.
    """

    MEDIAN = "median"
    PRESIDENT = "president"


class ElectionStrategy(enum.StrEnum):
    """How a council picks the member that writes the final rationale."""

    PLURALITY = "plurality"
    MEDIAN_BALLOT = "median_ballot"
    HIGHEST_CONFIDENCE = "highest_confidence"
    ROTATING = "rotating"


class Sandbox(enum.StrEnum):
    """Which workspace capability the Act stage uses.

    ``LOCAL`` runs with no isolation. It exists for a test and for a trusted repository
    only. The harness documentation states that its own allowlists are not a security
    boundary, so an unattended run against untrusted input uses ``DOCKER`` or
    ``KUBERNETES``.
    """

    DOCKER = "docker"
    KUBERNETES = "kubernetes"
    LOCAL = "local"


class PermissionsMode(enum.StrEnum):
    """How the Act stage handles a command that needs approval."""

    FULL = "full"
    AUTO = "auto"
    READ_ONLY = "read-only"


class ProviderKind(enum.StrEnum):
    """What a ``[providers]`` entry does to the provider registry.

    ``BUILT_IN`` adjusts a backend :mod:`sodbreak.llm.providers` already carries. The entry
    key has to name one, such as ``ollama``.

    ``OPENAI_COMPATIBLE`` declares a backend the code does not know. The entry key becomes
    the model prefix, and sodbreak reaches it through ``OpenAIProvider``. This covers a self
    hosted vLLM, a vendor that serves the OpenAI API, and any other endpoint that speaks it.
    """

    BUILT_IN = "built-in"
    OPENAI_COMPATIBLE = "openai-compatible"


class ProjectRules(BaseModel):
    """The maturity a project holds, and the rule that raises it.

    A target becomes active when its ``maturity`` value is at or below
    :attr:`maturity`. So a project at maturity 1 scores against a handful of targets,
    which keeps the first cycles cheap.

    The promotion rule is a quorum with hysteresis, not a unanimity requirement. A
    unanimity requirement lets one hard target freeze the project forever.

    This carries no id. :class:`ProjectSettings` adds one for the TOML file, and
    :class:`~sodbreak.models.project.ProjectConfig` holds these rules beside its own id for
    every project the store knows.
    """

    maturity: int = Field(default=1, ge=1, le=10)
    pass_level: int = Field(
        default=4,
        ge=1,
        le=5,
        description="The rubric level that counts as a pass.",
    )
    promote_quorum: float = Field(
        default=0.9,
        ge=0.0,
        le=1.0,
        description="Share of active targets that must pass before maturity may rise.",
    )
    promote_cycles: int = Field(
        default=2,
        ge=1,
        description="Consecutive cycles that must meet the quorum.",
    )
    promote_blocking_fail: int = Field(
        default=0,
        ge=0,
        description="Targets in outright FAIL that block a promotion whatever the quorum says.",
    )
    promote_confirm: bool = Field(
        default=True,
        description="Raise a proposal for a human instead of promoting automatically.",
    )
    demote_cycles: int = Field(
        default=3,
        ge=1,
        description="Consecutive cycles below the quorum that raise a demotion proposal.",
    )


class ProjectSettings(ProjectRules):
    """The project the TOML file describes.

    On a fresh store this seeds the first project record. After that the record is the
    truth, and a change here reaches nothing until ``sodbreak project seed`` or a new store
    reads it. See :mod:`sodbreak.projects.catalog`.
    """

    id: str = "sodbreak"


class CouncilShape(BaseModel):
    """One council shape. This is the thing the central experiment varies.

    The member count, the round count, the election strategy, the aggregator, and the
    model mix are all configuration. No shape is hard coded anywhere, because the right
    shape is unknown and ``sodbreak council sweep`` has to be able to vary it.
    """

    members: int = Field(default=5, ge=1)
    rounds: int = Field(default=2, ge=1)
    election: ElectionStrategy = ElectionStrategy.PLURALITY
    aggregator: Aggregator = Aggregator.MEDIAN
    control_member: bool = Field(
        default=True,
        description="Hold one member out of the discussion, to measure what the discussion did.",
    )
    cache_verdicts: bool = Field(
        default=True,
        description="Skip a council when the evidence hash matches the last verdict.",
    )
    model_mix: list[str] = Field(
        default_factory=lambda: [
            "councilor.fast",
            "councilor.fast",
            "councilor.deep",
            "councilor.deep",
            "councilor.contrarian",
        ],
        description="Role names from the [models] table. The list cycles to fill `members`.",
    )

    @field_validator("model_mix")
    @classmethod
    def _mix_is_not_empty(cls, value: list[str]) -> list[str]:
        """Reject an empty model mix.

        An empty mix would leave the member builder with no role to resolve, and the
        failure would appear deep inside a council run rather than at startup.

        :param value: The configured role names.
        :raises ValueError: The list is empty.
        :returns: The unchanged list.
        """
        if not value:
            raise ValueError("model_mix must name at least one role from the [models] table")
        return value

    @model_validator(mode="after")
    def _control_member_needs_a_quorum(self) -> CouncilShape:
        """Reject a control member on a council too small to have one.

        A control member skips the discussion. With one member there is no discussion to
        skip, so the flag would silently do nothing.

        :raises ValueError: The council holds fewer than two members.
        :returns: The unchanged model.
        """
        if self.control_member and self.members < 2:
            raise ValueError("control_member needs at least 2 members")
        return self

    def roles(self) -> list[str]:
        """Return one role name per member.

        The model mix cycles when it is shorter than the member count. This lets a sweep
        vary the member count without rewriting the mix for every step of the grid.

        :returns: Exactly :attr:`members` role names.
        """
        return list(itertools.islice(itertools.cycle(self.model_mix), self.members))

    def discussion_members(self) -> int:
        """Return how many members take part in the discussion rounds.

        :returns: The member count, less one when a control member is held out.
        """
        return self.members - 1 if self.control_member else self.members


class JiraSettings(BaseModel):
    """The Jira work queue, and the issues sodbreak files into it.

    **One project, one epic.** :attr:`project_key` and :attr:`epic` together compose the
    queue, through :func:`~sodbreak.jira.queries.epic_queue`. Every issue under the epic
    that nobody has finished is work for sodbreak. So the query is derived rather than
    configured, and the epic is the whole gate on what the agent touches. A board that
    spells the epic link a different way still runs through ``sodbreak worker --jql``.

    Jira Cloud and Jira Data Center differ in two ways that reach the code. Cloud
    authenticates an email address and an API token through basic authentication, and Data
    Center authenticates a personal access token as a bearer token. Cloud also pages a
    search with a page token, and Data Center pages with an offset. :attr:`cloud` picks
    both. ``None`` derives the answer from :attr:`url`, because a Cloud site always sits
    under ``atlassian.net``.

    Four fields default to an empty string, and that is the safe default rather than a
    missing one. Each one is private, so the tracked configuration file leaves it blank. A
    default here would survive a replaced file, and ``SODBREAK_CONFIG_FILE`` pointing at an
    absent path leaves nothing else. So an unconfigured process reaches no board at all.

    **The framework files its own issues.** A failing target gets one Jira issue, of type
    :attr:`framework_type`, carrying a ``sbstandard:<target_id>`` label. That issue then
    enters the same queue as any other. :attr:`auto_file_framework` decides whether the
    worker files one on its own, and it is off by default. :attr:`max_framework_issues`
    caps how many stay open at once, and :attr:`refile_after_days` stops a closed issue
    from coming straight back.

    **A planning run files its own issues too.** An issue labelled ``sb:ticket`` researches a
    topic and then files one issue per decision, each joined back to it.
    :attr:`max_planning_issues` caps how many one run may file, for the reason
    :attr:`max_framework_issues` exists. :attr:`causes_link_type` names the link type, because
    no link type name is universal. Jira ships ``Problem/Incident`` on some sites and
    ``Causes`` on others, and an administrator renames either one. A refused link leaves the
    child issue filed, so a wrong name here costs a link rather than the work.

    :attr:`start_delay_seconds` holds a new issue back. A person writes an issue and then
    keeps editing it, and a cycle that starts at once plans against half an issue. The clock
    runs from the time Jira created the issue, so an edit does not move it. A person who
    wants the work sooner starts one issue early from the web UI, the API, or
    ``sodbreak work start``.

    :attr:`summary_timezone` is the only display zone in the project. Every stored time is
    UTC and stays UTC. A day heading in a summary comment is a reading aid though, and a
    person reads it in their own day. A cycle that finishes at 18:30 Pacific is already the
    next day in UTC, so a UTC heading would file half a week's work under the wrong date.
    """

    url: str = ""
    project_key: str = ""
    epic: str = Field(
        default="",
        description="The epic every work issue hangs under, such as ABC-12.",
    )
    framework_type: str = Field(
        default="",
        description="The issue type a framework issue takes. Empty files nothing.",
    )
    auto_file_framework: bool = Field(
        default=False,
        description="Let the worker file an issue for a failing target with no person asking.",
    )
    max_framework_issues: int = Field(
        default=3,
        ge=1,
        description="How many framework issues stay open in the epic at once, at most.",
    )
    refile_after_days: int = Field(
        default=180,
        ge=0,
        description="How long a closed framework issue blocks a replacement. 0 never refiles.",
    )
    max_planning_issues: int = Field(
        default=10,
        ge=1,
        description="How many Jira issues one sb:ticket planning run may file, at most.",
    )
    causes_link_type: str = Field(
        default="Causes",
        description="The Jira link type name a planning run uses to join a child to its source.",
    )
    lease_seconds: int = Field(default=3600, ge=60)
    start_delay_seconds: int = Field(
        default=21600,
        ge=0,
        description="How long a new issue waits after Jira created it. 0 starts work at once.",
    )
    page_size: int = Field(default=50, ge=1, le=100)
    cloud: bool | None = Field(
        default=None,
        description="True for Jira Cloud. None derives it from the URL.",
    )
    comment_on_question: bool = Field(
        default=True,
        description="Post a Jira comment when the loop needs a human answer.",
    )
    comment_summary: bool = Field(
        default=True,
        description="Comment one executive summary per ISO week of delivered work.",
    )
    summary_timezone: str = Field(
        default=DEFAULT_TIMEZONE,
        description="The IANA zone that names the day in a summary comment. Stored times stay UTC.",
    )
    summary_sweep_seconds: int = Field(
        default=900,
        ge=0,
        description=(
            "How often the groom looks at origin for commits people pushed to an issue's "
            "branches and closes yesterday's paragraph. 0 sweeps on every groom."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _no_jql(cls, data: Any) -> Any:
        """Refuse the removed ``jira.jql`` key by name.

        The model sets ``extra="ignore"``, so a stale ``jql`` in a local file or in the
        environment would otherwise drop in silence. The queue would then switch from the
        query a person wrote to the epic, and nothing would say so. The whole gate on what
        the agent touches must not move quietly.

        :param data: The raw input, before validation.
        :raises ValueError: The input carries ``jql``.
        :returns: The input unchanged.
        """
        if isinstance(data, dict) and "jql" in data:
            raise ValueError(
                "jira.jql is gone. The queue is now jira.project_key plus jira.epic, and "
                "sodbreak composes the query. Remove jql and set jira.epic, or export "
                "SODBREAK_JIRA_EPIC. Unset SODBREAK_JIRA_JQL as well. To keep a hand written "
                "query for one run, pass sodbreak worker --jql."
            )
        return data

    @field_validator("epic")
    @classmethod
    def _issue_key_shape(cls, value: str) -> str:
        """Refuse an epic that is not a Jira issue key.

        A person reaches for the epic name or its summary here, and both load fine and
        return an empty queue. An empty queue reads as a quiet board rather than as a
        misconfiguration, so the shape is checked at startup instead.

        :param value: The configured epic.
        :raises ValueError: The value is not an issue key.
        :returns: The value unchanged.
        """
        if value and not ISSUE_KEY_PATTERN.match(value):
            raise ValueError(
                f"jira.epic {value!r} is not a Jira issue key. It takes the shape ABC-12, "
                "which is the project key, a hyphen, and the issue number."
            )
        return value

    @field_validator("summary_timezone")
    @classmethod
    def _known_zone(cls, value: str) -> str:
        """Refuse a zone name the system cannot resolve.

        A typo here would otherwise pass startup and fail on the first finished cycle,
        which is hours later and far from the cause.

        :param value: The configured zone name.
        :raises ValueError: The name is not an IANA zone on this system.
        :returns: The name unchanged.
        """
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"jira.summary_timezone {value!r} is not an IANA zone") from exc
        return value

    @model_validator(mode="after")
    def _epic_belongs_to_the_project(self) -> JiraSettings:
        """Refuse an epic from a different project than :attr:`project_key`.

        A mismatched pair is a copy error, and it produces an empty queue with no stated
        reason. The two values arrive from different places often enough for this to happen.

        :raises ValueError: The epic carries a different project key.
        :returns: The settings unchanged.
        """
        if self.epic and self.project_key:
            prefix = self.epic.split("-", 1)[0]
            if prefix != self.project_key:
                raise ValueError(
                    f"jira.epic {self.epic!r} belongs to project {prefix!r}, and "
                    f"jira.project_key is {self.project_key!r}. One of the two is wrong."
                )
        return self


class WorkerSettings(BaseModel):
    """The polling loop that turns queued issues into cycles.

    :attr:`heartbeat_fraction` sets how often the worker renews its lease, as a share of
    ``jira.lease_seconds``. A long Act run outlives one lease period, and a lapsed lease
    lets a second worker claim the issue the first one is still working on.

    :attr:`jira_backoff_seconds` is how long the worker waits after a queue poll Jira did
    not answer. The list is the whole schedule, so its length is also the number of retries.
    The default waits 30, then 30, then 90, then 200 seconds, which covers about six minutes
    of a site that is slow or restarting. A fifth failure in a row ends the run.

    An empty list restores the behaviour this setting replaced, where one read timeout ended
    the worker. A value of ``0.0`` retries at once, which only a test wants.

    :attr:`catalog_refresh_polls` is how often the fleet re-reads the project catalog. One
    worker serves every enabled project, and an owner enables, disables, or reconfigures a
    project from a page. The fleet notices on the next refresh, so a new project waits at
    most this many polls before its first claim. Every poll costs one status index query,
    which is why the default is ten rather than one.
    """

    poll_seconds: float = Field(
        default=30.0,
        gt=0.0,
        description="How long to wait after a poll that claimed nothing.",
    )
    catalog_refresh_polls: int = Field(
        default=10,
        ge=1,
        description="Re-read the project catalog every this many polls.",
    )
    jira_backoff_seconds: list[float] = Field(
        default_factory=lambda: [30.0, 30.0, 90.0, 200.0],
        description="Wait these many seconds after each queue poll Jira did not answer.",
    )
    max_cycles: int = Field(
        default=0,
        ge=0,
        description="Stop after this many cycles. 0 runs until something stops the worker.",
    )
    heartbeat_fraction: float = Field(
        default=0.5,
        gt=0.0,
        le=1.0,
        description="Renew the lease after this share of the lease period passes.",
    )
    remove_workspace: bool = Field(
        default=True,
        description="Remove the worktree once a cycle finishes. A long lived worker needs this.",
    )

    @field_validator("jira_backoff_seconds")
    @classmethod
    def _backoff_is_not_negative(cls, value: list[float]) -> list[float]:
        """Refuse a negative wait.

        ``asyncio.sleep`` takes a negative delay and returns at once, so a typed minus sign
        would turn the whole schedule into a tight retry loop against a site that is already
        struggling. That is the one failure mode here worth refusing at startup.

        :param value: The configured schedule.
        :raises ValueError: An entry is negative.
        :returns: The unchanged list.
        """
        if any(delay < 0.0 for delay in value):
            raise ValueError("every jira_backoff_seconds entry must be zero or more")
        return value


class ActSettings(BaseModel):
    r"""The Act stage sandbox, its command allowlist, and its operator denylist.

    :attr:`allowed_commands` matches the first token of a command and nothing else. The
    harness reads ``shlex.split(command)[0]`` and compares that one word. It does not
    split a compound command, so ``git status; curl http://elsewhere`` passes the
    allowlist on the word ``git``. :attr:`denied_operators` closes that path, because the
    harness rejects a command that holds any listed substring.

    Two layers remain porous even so. ``python`` and ``make`` run whatever a file tells
    them to, and the agent can write that file. So the allowlist stops an accident, and
    the container sandbox is the boundary.

    The default list holds two groups. The first group builds and tests. The second group
    reads and never writes, and it is there because the agent reaches for it to orient
    itself. A refusal costs a retry, and one observed run ended after three consecutive
    refusals of ``which``, ``command -v``, and ``ls``.

    ``find``, ``xargs``, ``sed``, and ``awk`` stay out. Each one runs another program, and
    the gate reads the first token alone, so ``find . -exec rm {} \;`` would pass on the
    word ``find``. Every name in the second group only ever reads.
    """

    sandbox: Sandbox = Sandbox.DOCKER
    allowed_commands: list[str] = Field(
        default_factory=lambda: [
            "git",
            "python",
            "uv",
            "pytest",
            "ruff",
            "make",
            "ls",
            "cat",
            "head",
            "tail",
            "wc",
            "which",
            "grep",
        ]
    )
    denied_operators: list[str] = Field(
        default_factory=lambda: [";", "&&", "||", "|", "&", "$(", "`", ">", "<"],
        description=(
            "Substrings that make the harness refuse a command. These block chaining, "
            "command substitution, and redirection, which is how a command reaches past "
            "the allowlist. Note that > covers >> and < covers a heredoc."
        ),
    )
    permissions_mode: PermissionsMode = PermissionsMode.AUTO
    shell_timeout: float = Field(default=120.0, gt=0.0)
    container_image: str = Field(
        default="sodbreak-sandbox:local",
        description=(
            "The image the Act sandbox runs. Build it with `make sandbox-build`, which is "
            "the `sandbox` target in docker/Dockerfile. Every name in allowed_commands has "
            "to resolve inside it. A stock image such as python:3.14-slim-trixie provides "
            "python alone, and the agent then fails every plan step that asks it to run the "
            "tests."
        ),
    )
    working_dir: str = "/work"
    sub_agents: bool = Field(
        default=False,
        description="Off by default. A sub agent bypasses Permissions without shared wiring.",
    )

    @model_validator(mode="after")
    def _allowlist_is_not_empty(self) -> ActSettings:
        """Reject an empty command allowlist.

        An empty list does not mean "allow nothing" in the harness. It selects
        allow-everything mode. So an empty list here is almost always a mistake, and a
        silent one.

        :raises ValueError: The allowlist is empty.
        :returns: The unchanged model.
        """
        if not self.allowed_commands:
            raise ValueError(
                "act.allowed_commands must not be empty: the harness reads an empty "
                "allowlist as allow-all, not as deny-all"
            )
        return self


class BudgetSettings(BaseModel):
    """Spend and step ceilings.

    The ``act_*`` values map onto harness ``UsageLimits`` fields, so the harness enforces
    them inside one run. The ``max_cycle_*`` values span several runs, which the harness
    cannot see, so :mod:`sodbreak.loop.budget` enforces those itself.

    Note that ``UsageLimits.request_limit`` defaults to 50 even when a caller passes
    nothing. :attr:`act_request_limit` therefore sets it on purpose.

    :attr:`turn_tokens` is the one ceiling a person's turn reads instead of
    ``max_cycle_tokens``. A cycle that used its whole token ceiling would otherwise refuse
    every turn, so a run that stopped mid plan could never be told to continue. See
    :meth:`~sodbreak.loop.budget.CycleBudget.for_turn`.

    The ``repair_*`` values bound the repair pass, which runs after an Act run fails the
    verification gate. They sit apart from the ``act_*`` values because the task is
    different. The repair agent reads a short prompt and fixes one check, where the Act
    agent reads a repository and runs a plan. :attr:`repair_run_usd` at ``0.0`` turns the
    pass off, which is why that one field allows zero where :attr:`act_run_usd` does not.

    The ``summary_*`` values bound the paragraph a summarizer writes after a cycle
    succeeds. That call reads one short prompt and uses no tool, so it needs far less than
    a repair pass. :attr:`summary_run_usd` at ``0.0`` turns the call off, and the comment
    then carries the commit subject alone.
    """

    max_cycle_tokens: int = Field(default=6_000_000, gt=0)
    max_cycle_usd: float = Field(default=25.0, gt=0.0)
    turn_tokens: int = Field(
        default=2_000_000,
        gt=0,
        description=(
            "Tokens one Act turn a person asked for may use. It replaces max_cycle_tokens "
            "for that turn, because that ceiling bounds the unattended loop."
        ),
    )
    max_act_runs: int = Field(default=3, ge=1)
    act_request_limit: int = Field(default=200, gt=0)
    act_tool_calls_limit: int = Field(default=400, gt=0)
    act_run_usd: float = Field(default=5.0, gt=0.0)
    repair_run_usd: float = Field(
        default=1.0,
        ge=0.0,
        description="Dollars one repair pass may spend. 0.0 turns the pass off.",
    )
    repair_request_limit: int = Field(default=40, gt=0)
    repair_tool_calls_limit: int = Field(default=60, gt=0)
    rebase_run_usd: float = Field(
        default=2.0,
        ge=0.0,
        description=(
            "Dollars one rebase ask may spend resolving conflicts. 0.0 lets a clean rebase "
            "through and aborts one that conflicts rather than asking a model."
        ),
    )
    rebase_request_limit: int = Field(default=40, gt=0)
    rebase_tool_calls_limit: int = Field(default=80, gt=0)
    summary_run_usd: float = Field(
        default=0.25,
        ge=0.0,
        description=(
            "Dollars one day's summary paragraph may spend. 0.0 turns the model call off and "
            "the comment carries the rows alone."
        ),
    )
    summary_request_limit: int = Field(default=4, gt=0)
    council_run_usd: float = Field(default=2.0, gt=0.0)


class DispatchSettings(BaseModel):
    """The CronJob that starts one ephemeral worker Job per unit of outstanding work.

    ``sodbreak dispatch`` runs once per schedule, lists what every enabled project has
    waiting, and starts one Kubernetes Job per unit, each running ``sodbreak worker`` with
    one unit flag and ``--ephemeral``. See :mod:`sodbreak.worker.dispatch`.

    :attr:`job_template` is the Job's pod shape as JSON: the image, the service account,
    the resources, the security context, and the ``envFrom`` that hands the ConfigMap and
    the Secret to the container. The Helm chart renders it into the ConfigMap, so every
    deployment detail stays in values rather than in Python. The dispatcher fills the
    arguments, the labels, and the name.

    :attr:`scrub_environment` makes an ephemeral worker drop the platform credentials from
    its own process environment once its clients hold them, so an Act agent running in the
    pod with the local sandbox inherits the sandbox secrets and nothing else.
    """

    namespace: str = Field(
        default="", description="Where the Jobs run. Empty reads the pod's own namespace."
    )
    max_jobs: int = Field(default=4, ge=1, description="Jobs in flight across every project.")
    max_jobs_per_project: int = Field(
        default=2,
        ge=1,
        description="Jobs in flight for one project, unless the project record sets its own.",
    )
    job_deadline_seconds: int = Field(
        default=7200,
        ge=60,
        description="activeDeadlineSeconds on every Job. Keep it above jira.lease_seconds.",
    )
    keep_finished_seconds: int = Field(
        default=3600,
        ge=0,
        description="ttlSecondsAfterFinished on every Job, and when the dispatcher reaps one.",
    )
    schedule_seconds: int = Field(
        default=300,
        ge=60,
        description=(
            "How often the CronJob runs. The dispatcher heartbeat reads it as its interval."
        ),
    )
    job_template: str = Field(
        default="",
        description="The Job pod shape as JSON. The chart renders it. Empty runs nothing.",
    )
    scrub_environment: bool = Field(
        default=True,
        description="An ephemeral worker drops the platform credentials from its environment.",
    )


class StorageSettings(BaseModel):
    """The DynamoDB table and the object store bucket.

    No endpoint URL appears here. boto3 reads ``AWS_ENDPOINT_URL_DYNAMODB`` and
    ``AWS_ENDPOINT_URL_S3`` from the environment, and the Helm chart sets them on the
    local path only. So the application code is identical locally and in the cloud.
    """

    backend: str = Field(default="dynamo", description="dynamo | memory")
    table_name: str = "sodbreak"
    bucket: str = "sodbreak-artifacts"
    region: str = "us-east-1"
    status_index: str = "gsi_status"


class WebSettings(BaseModel):
    """The Flask application and the API.

    :attr:`htmx_url` points at the vendored build this package ships. htmx swaps the page
    fragments, so the council transcript and the requested turns panel refresh themselves.

    The default is same origin rather than a CDN. A default pointing at a public CDN would
    load a third party script on every page with nothing checking what arrived, which is the
    failure the ``owasp-a08-integrity-failures`` target scores. ``web-assets.toml`` pins the
    version and the digest, ``make vendor-htmx`` fetches it, and
    :mod:`tests.test_web_assets` fails when the committed file stops matching the pin.

    Two overrides stay available. An empty value loads no script at all, and every page still
    works. The transcript stops refreshing itself and offers a refresh link instead. A value
    naming a CDN wants :attr:`htmx_integrity` set to the ``integrity`` value in
    ``web-assets.toml``, because a same origin file needs no such check and a remote one does.
    """

    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    api_prefix: str = "/api/v1"
    api_title: str = "sodbreak"
    api_version: str = "v1"
    openapi_version: str = "3.1.0"
    debug: bool = False
    htmx_url: str = Field(
        default="/static/htmx.min.js",
        description=(
            "Where the pages load htmx from. The default serves the vendored build from "
            "this package. Empty loads no script, and every page still works."
        ),
    )
    htmx_integrity: str = Field(
        default="",
        description=(
            "The subresource integrity hash of that script. Empty omits the check, which "
            "is right for the same origin default and wrong for a CDN."
        ),
    )
    secure_cookies: bool | None = Field(
        default=None,
        description=(
            "Mark the session cookie Secure, so a browser sends it over HTTPS alone. None "
            "derives it: on when a real login is configured, off for a dev shell on plain "
            "HTTP, where a Secure cookie never arrives and every form then fails."
        ),
    )

    def cookies_are_secure(self, login_enabled: bool) -> bool:
        """Report whether the session cookie carries the ``Secure`` flag.

        :param login_enabled: Whether an identity provider is configured.
        :returns: The configured value, or ``login_enabled`` when none is set.
        """
        if self.secure_cookies is not None:
            return self.secure_cookies
        return login_enabled


class ExternalIssuer(BaseModel):
    """One OIDC issuer whose tokens the API accepts beside sodbreak's own.

    A GitHub Actions run or a Bitbucket pipeline can mint an OIDC token that names the
    repository, the branch, and the workflow in its claims. This entry says which issuer to
    trust, which audience the token has to name, which further claims it has to carry, and
    which service principal it acts as.

    :attr:`required_claims` maps a claim name to one value or to a list of accepted values. A
    token claim that is itself a list matches when the two share a value. Every entry has to
    match, so ``{"repository": "org/repo", "ref": "refs/heads/main"}`` admits a run from one
    branch of one repository and nothing else.

    The issuer and the audience are both checked before the required claims. An entry with
    no audience accepts any audience, which is right only when the issuer's tokens are
    scoped some other way.
    """

    issuer: str = Field(
        min_length=1, description="The iss claim, which is also the discovery base."
    )
    audience: str = Field(default="", description="The aud the token must carry. Empty skips it.")
    required_claims: dict[str, str | list[str]] = Field(
        default_factory=dict,
        description="Claims the token must carry, each with one value or a list of values.",
    )
    user_id: str = Field(
        min_length=1,
        description="The service principal a matching token acts as, such as svc:ci.",
    )

    @field_validator("issuer")
    @classmethod
    def _issuer_is_https(cls, value: str) -> str:
        """Refuse an issuer that is not an HTTPS URL.

        Discovery reads ``<issuer>/.well-known/openid-configuration``, and a key set fetched
        over plain HTTP is a key set anyone on the path chose.

        :param value: The configured issuer.
        :raises ValueError: The value does not start with ``https://``.
        :returns: The issuer with no trailing slash.
        """
        stripped = value.strip().rstrip("/")
        if not stripped.startswith("https://"):
            raise ValueError(f"an external issuer must be an https URL, got {value!r}")
        return stripped

    @field_validator("user_id")
    @classmethod
    def _one_spelling(cls, value: str) -> str:
        """Normalize the principal id the way the user store does.

        :param value: The configured id.
        :returns: The normalized id.
        """
        from sodbreak.models.auth import normalize_user_id

        return normalize_user_id(value)


class AuthSettings(BaseModel):
    """Who may log in, how long a session lasts, and which tokens the API accepts.

    :attr:`issuer` is the OIDC provider that owns the password, the second factor, and the
    lockout. sodbreak owns the session alone. An empty issuer means no login page works, and
    the web gate then answers every page request with a refusal, unless :attr:`dev_user` is
    set.

    :attr:`dev_user` signs every page request in as that user, as a platform admin, with no
    provider. ``make dev`` and the test suite use it. It refuses to coexist with an issuer,
    so a deployment cannot carry both by accident.

    :attr:`admins` lists the email addresses that become platform admins on their first
    login. That is how the first admin exists on a fresh store. ``sodbreak user grant`` is the
    other way.

    :attr:`issuers` is keyed by a name the operator chose, exactly like ``providers``. So its
    environment variables need the double underscore, such as
    ``SODBREAK_AUTH__ISSUERS__GITHUB__AUDIENCE``.

    The two credentials sit on :class:`Settings` itself, as ``oidc_client_secret`` and
    ``api_token_key``, so :class:`SecretDeniedTomlSource` keeps them out of a file.
    """

    issuer: str = Field(default="", description="The OIDC issuer URL. Empty turns login off.")
    client_id: str = ""
    scopes: list[str] = Field(default_factory=lambda: ["openid", "email", "profile"])
    admins: list[str] = Field(
        default_factory=list,
        description="Email addresses that become platform admins on first login.",
    )
    session_hours: int = Field(default=12, ge=1, le=24 * 30)
    token_max_days: int = Field(
        default=90,
        ge=1,
        description="The longest life an API token may be minted with.",
    )
    dev_user: str = Field(
        default="",
        description="Sign every page request in as this admin, with no provider. Dev only.",
    )
    issuers: dict[str, ExternalIssuer] = Field(
        default_factory=dict,
        description="External OIDC issuers whose tokens the API accepts.",
    )

    @field_validator("issuer")
    @classmethod
    def _issuer_is_https_or_empty(cls, value: str) -> str:
        """Refuse a provider that is not an HTTPS URL.

        :param value: The configured issuer.
        :raises ValueError: The value is set and does not start with ``https://``.
        :returns: The issuer with no trailing slash, or an empty string.
        """
        stripped = value.strip().rstrip("/")
        if stripped and not stripped.startswith("https://"):
            raise ValueError(f"auth.issuer must be an https URL, got {value!r}")
        return stripped

    @field_validator("admins")
    @classmethod
    def _admins_are_user_ids(cls, value: list[str]) -> list[str]:
        """Normalize every admin address, so a login matches it whatever the case.

        :param value: The configured addresses.
        :returns: The normalized, de-duplicated list.
        """
        from sodbreak.models.auth import normalize_user_id

        return sorted({normalize_user_id(address) for address in value})

    @field_validator("dev_user")
    @classmethod
    def _dev_user_is_a_user_id(cls, value: str) -> str:
        """Normalize the dev user, or leave it empty.

        :param value: The configured id.
        :returns: The normalized id, or an empty string.
        """
        from sodbreak.models.auth import normalize_user_id

        return normalize_user_id(value) if value.strip() else ""

    @model_validator(mode="after")
    def _one_identity_source(self) -> AuthSettings:
        """Refuse a dev user beside a real provider.

        The dev user bypasses the provider. A deployment that set both would carry a door
        that needs no key, and nothing on a page would say so.

        :raises ValueError: Both are set.
        :returns: The unchanged settings.
        """
        if self.dev_user and self.issuer:
            raise ValueError(
                "auth.dev_user and auth.issuer cannot both be set. The dev user signs every "
                "request in with no provider, so it belongs to a development shell alone"
            )
        return self

    @property
    def enabled(self) -> bool:
        """Report whether a login through a provider can work.

        :returns: True when an issuer and a client id are both set.
        """
        return bool(self.issuer and self.client_id)


class ForgeSettings(BaseModel):
    """The git forge that holds the repository under development.

    :attr:`repo_url` is what git clones. It stays separate from :attr:`base_url`, which is
    the API root, because the two differ on every forge. A test points
    :attr:`repo_url` at a scratch repository on disk and never reaches the network.

    :attr:`kind` takes two values, ``github`` and ``bitbucket``. The spelling is lower case
    and exact, because nothing normalizes it. ``bitbucket`` covers Cloud and Data Center
    both, and :attr:`base_url` picks between them. An unknown value loads without a
    complaint and raises later in :func:`~sodbreak.forges.forge_for`.

    :attr:`git_username` exists because a token needs a user name beside it over HTTPS, and
    each forge wants a different one. Leave it empty. See
    :data:`~sodbreak.forges.workspace.GIT_USERNAMES`.
    """

    kind: str = Field(default="github", description="github | bitbucket")
    base_url: str = ""
    org: str = ""
    repo: str = ""
    repo_url: str = Field(
        default="",
        description="What git clones. Empty derives an HTTPS URL from the kind, org, and repo.",
    )
    default_branch: str = "main"
    branch_prefix: str = "sodbreak/"
    mirror_root: Path = Path("var/mirrors")
    worktree_root: Path = Path("var/worktrees")
    git_username: str = Field(
        default="",
        description=(
            "The user name git sends beside the token. Empty picks the one the kind "
            "wants: x-access-token for github, x-token-auth for bitbucket."
        ),
    )
    committer_name: str = Field(
        default="sodbreak",
        description="Who the commits name as the author.",
    )
    committer_email: str = Field(
        default="sodbreak@sodbreak.invalid",
        description="The commit address. The .invalid suffix is reserved, so it bounces.",
    )
    draft_pull_requests: bool = Field(
        default=False,
        description=(
            "Open each pull request as a draft. Bitbucket Cloud ignores this, so a "
            "reviewer there sees an ordinary pull request either way."
        ),
    )


class LoggingSettings(BaseModel):
    """Log output. JSON by default, because a cluster ships JSON."""

    level: str = "INFO"
    # Named json_output rather than json, because a field named json shadows a
    # BaseModel attribute and pydantic warns about it.
    json_output: bool = True


class GoldenSettings(BaseModel):
    """The labeled cases that give the council experiment its ground truth.

    :attr:`require_reviewed` is the review gate. While any case carries
    ``reviewed: false`` the sweep prints its table with a warning banner and writes no
    result file. This keeps an unreviewed label from quietly becoming the benchmark.
    """

    root: Path = Path("tests/golden")
    require_reviewed: bool = True


class ProviderSettings(BaseModel):
    """One model backend, set from configuration rather than from code.

    :mod:`sodbreak.llm.providers` ships five backends as Python. This model is how a
    deployment adjusts one of those, or adds one the code never heard of. Two kinds do the
    two jobs. See :class:`ProviderKind`.

    **No credential goes in this model.** :attr:`api_key_var` names the environment variable
    that holds the key. It never holds the key. This is deliberate and it closes a real gap:
    :class:`SecretDeniedTomlSource` drops the five names in :data:`SECRET_FIELD_NAMES`, and
    those are fields on :class:`Settings` itself. A key written into a nested table would
    reach the process, and then a committed file would carry a credential.

    :ivar kind: What the entry does. See :class:`ProviderKind`.
    :ivar base_url: The endpoint. Required for an ``openai-compatible`` entry. On a built in
        entry it replaces whatever the provider's own variable supplies.
    :ivar model: The default model string, written as ``prefix:model``. The prefix has to
        match the entry key. Required for an ``openai-compatible`` entry.
    :ivar api_key_var: The variable that holds the credential. Empty means the backend needs
        none, which a self hosted server usually does not.
    :ivar credentials: How a backend with no key signs its requests. Only ``bedrock`` reads
        it, and the one value is ``chain``, which opts into the boto3 credential chain.
        Bedrock is off until either this says ``chain`` or ``AWS_BEARER_TOKEN_BEDROCK`` holds
        a token, because a local stack exports throwaway AWS keys for its own DynamoDB and
        the chain would otherwise pick those up and call Bedrock reachable.
    """

    kind: ProviderKind = ProviderKind.BUILT_IN
    base_url: str = ""
    model: str = ""
    api_key_var: str = ""
    credentials: str = ""

    @field_validator("credentials")
    @classmethod
    def _credentials_is_a_known_word(cls, value: str) -> str:
        """Refuse anything but the one opt-in word.

        :param value: The configured value.
        :raises ValueError: The value is neither empty nor ``chain``.
        :returns: The unchanged value.
        """
        if value not in ("", "chain"):
            raise ValueError(f"credentials takes chain or nothing, not {value!r}")
        return value

    @model_validator(mode="after")
    def _custom_entry_is_complete(self) -> ProviderSettings:
        """Reject a custom entry that names no endpoint or no model.

        Neither value has a usable default. An absent endpoint would send the evidence pack
        to the OpenAI API, which is the same silent misroute that ``litellm:`` already has.
        An absent model would leave ``sodbreak llm list`` printing a bare prefix.

        :raises ValueError: The entry declares a custom kind and omits a required value.
        :returns: The unchanged model.
        """
        if self.kind is not ProviderKind.OPENAI_COMPATIBLE:
            return self
        for name in ("base_url", "model"):
            if not getattr(self, name):
                raise ValueError(f"an openai-compatible provider needs {name}")
        return self


class SecretDeniedTomlSource(TomlConfigSettingsSource):
    """A TOML settings source that refuses to supply a secret.

    A configuration file belongs in git. A credential does not. So this source drops any
    key in :data:`SECRET_FIELD_NAMES` rather than trusting a reviewer to notice one.
    Read secrets from the environment instead.

    This source merges the files in :data:`DEFAULT_CONFIG_PATHS` key by key. The base class
    defaults to ``deep_merge=False``, which replaces a whole table. That default turns a
    partial override into a silent revert. A file that set ``jira.url`` alone would drop
    every other ``[jira]`` key back to its model default, and the run would read a value no
    file on disk holds. So this subclass flips the default rather than leaving the trap.
    """

    def __init__(self, *args: Any, deep_merge: bool = True, **kwargs: Any) -> None:
        """Build the source with a key by key merge.

        :param args: Positional arguments for the base class, starting with the settings
            class.
        :param deep_merge: Merge each table key by key. See the class docstring for why
            this reverses the base class default.
        :param kwargs: Keyword arguments for the base class.
        """
        super().__init__(*args, deep_merge=deep_merge, **kwargs)

    def __call__(self) -> dict[str, Any]:
        """Read the TOML file and remove every denied key.

        :returns: The file contents, with no secret field.
        """
        data = super().__call__()
        for name in SECRET_FIELD_NAMES:
            data.pop(name, None)
        return data


def _leaf_paths(model: type[BaseModel], prefix: tuple[str, ...] = ()) -> Iterator[tuple[str, ...]]:
    """Walk a settings model and yield the field path of every leaf.

    A field whose annotation is a model gets walked. Every other field is a leaf, which
    includes ``council`` and ``providers``. Each of those is a ``dict`` keyed by a name the
    operator chose, so its keys are data rather than fields and this function cannot
    enumerate them.

    :param model: The model to walk.
    :param prefix: The path that leads to this model.
    :returns: One tuple of field names per leaf.
    """
    for name, field in model.model_fields.items():
        path = (*prefix, name)
        annotation = field.annotation
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            yield from _leaf_paths(annotation, path)
        else:
            yield path


def single_underscore_aliases(settings_cls: type[BaseSettings]) -> dict[str, str]:
    """Map a single underscore variable name to its double underscore equivalent.

    ``SODBREAK_JIRA_URL`` maps to ``SODBREAK_JIRA__URL``. See
    :class:`UnderscoreEnvSettingsSource` for why.

    Both names come back upper case, which is what a person types in a shell. The lookup
    folds case, because ``case_sensitive`` is false. A class that sets ``case_sensitive``
    instead gets the literal spelling that pydantic-settings composes, which joins an
    upper case prefix to a lower case field name.

    Three rules keep the map unambiguous.

    A path of one part gets no alias, because the two forms are already identical.
    A field on :class:`Settings` itself always wins, so ``SODBREAK_WEB_SECRET_KEY`` keeps
    reaching the ``web_secret_key`` secret even if :class:`WebSettings` later grows a
    ``secret_key`` field. And a single underscore name that two paths both claim gets
    dropped, because this code must not guess which one a person meant. The double
    underscore form still reaches both.

    :param settings_cls: The settings class to read the field tree from.
    :returns: A single underscore name mapped to a double underscore name.
    """
    prefix = settings_cls.model_config.get("env_prefix", "")
    delimiter = settings_cls.model_config.get("env_nested_delimiter") or "__"
    folded = str.upper if not settings_cls.model_config.get("case_sensitive") else str
    roots = {folded(f"{prefix}{name}") for name in settings_cls.model_fields}
    aliases: dict[str, str] = {}
    claimed: set[str] = set()
    for path in _leaf_paths(settings_cls):
        if len(path) < 2:
            continue
        flat = folded(f"{prefix}{'_'.join(path)}")
        canonical = folded(f"{prefix}{delimiter.join(path)}")
        if flat == canonical or flat in roots:
            continue
        if flat in aliases and aliases[flat] != canonical:
            claimed.add(flat)
        aliases[flat] = canonical
    for name in claimed:
        del aliases[name]
    return aliases


class UnderscoreEnvSettingsSource(EnvSettingsSource):
    """An environment source that accepts one underscore where the nesting wants two.

    ``SODBREAK_JIRA__URL`` is the pydantic-settings spelling, and it is easy to mistype.
    ``extra="ignore"`` then drops ``SODBREAK_JIRA_URL`` in silence, and the process starts
    with no Jira site and no complaint. Two variables make the trap worse:
    ``SODBREAK_JIRA_USER`` and ``SODBREAK_WEB_SECRET_KEY`` are real names that carry one
    underscore, so the file teaches both spellings at once.

    So this source reads ``SODBREAK_JIRA_URL`` too. It builds the accepted names from the
    real field tree rather than splitting a variable name on every underscore, because a
    field name may hold an underscore itself. ``base_url``, ``mirror_root``, and
    ``project_key`` all do.

    The double underscore form keeps working, and it wins when both are set. So no
    existing compose file, document, or test changes meaning.

    One rule keeps needing the double underscore. A table keyed by a name the operator chose
    holds data in the middle of the path, and no field tree can predict it. ``council`` and
    ``providers`` are both such tables, so ``SODBREAK_COUNCIL__DEFAULT__MEMBERS`` and
    ``SODBREAK_PROVIDERS__VLLM__BASE_URL`` each need the double form.
    """

    def _load_env_vars(self) -> Mapping[str, str | None]:
        """Read the environment and add a double underscore name for each single one.

        This rewrites the name and never the value. Every later step, which includes the
        prefix handling, the nesting, and the JSON decoding of a list field, then runs in
        pydantic-settings exactly as before.

        :returns: The environment, plus one entry per resolved single underscore name.
        """
        env = dict(super()._load_env_vars())
        for flat, canonical in single_underscore_aliases(self.settings_cls).items():
            source = self._apply_case_sensitive(flat)
            target = self._apply_case_sensitive(canonical)
            if target not in env and source in env:
                env[target] = env[source]
        return env


class Settings(BaseSettings):
    """The resolved configuration for one sodbreak process.

    Build this with :func:`load_settings` rather than calling the constructor, because
    the helper wires the TOML source to the right path.

    :ivar project: The project under development and its promotion rule.
    :ivar council: Named council shapes. ``default`` scores targets. ``meta`` writes plans.
    :ivar models: A role name mapped to a pydantic-ai model string.
    :ivar providers: Backends set from configuration. See :class:`ProviderSettings`.
    """

    model_config: ClassVar[SettingsConfigDict] = SettingsConfigDict(
        env_prefix="SODBREAK_",
        env_nested_delimiter="__",
        extra="ignore",
        toml_file=DEFAULT_CONFIG_PATHS,
        nested_model_default_partial_update=True,
    )

    project: ProjectSettings = Field(default_factory=ProjectSettings)
    council: dict[str, CouncilShape] = Field(
        default_factory=lambda: {
            "default": CouncilShape(),
            "meta": CouncilShape(
                members=3,
                rounds=2,
                election=ElectionStrategy.MEDIAN_BALLOT,
                aggregator=Aggregator.PRESIDENT,
                control_member=False,
                model_mix=["planner.deep", "planner.deep", "planner.contrarian"],
            ),
        }
    )
    models: dict[str, str] = Field(
        default_factory=lambda: {
            "councilor.fast": "fireworks:llama-v3p3-70b-instruct",
            "councilor.deep": "fireworks:deepseek-v3",
            "councilor.contrarian": "anthropic:claude-sonnet-5",
            "planner.deep": "anthropic:claude-opus-5-5",
            "planner.contrarian": "fireworks:deepseek-v3",
            "actor": "anthropic:claude-opus-5-5",
            "evidence": "anthropic:claude-sonnet-5",
        }
    )
    providers: dict[str, ProviderSettings] = Field(
        default_factory=dict,
        description="Backends set from configuration. Empty uses the shipped registry alone.",
    )
    jira: JiraSettings = Field(default_factory=JiraSettings)
    forge: ForgeSettings = Field(default_factory=ForgeSettings)
    act: ActSettings = Field(default_factory=ActSettings)
    worker: WorkerSettings = Field(default_factory=WorkerSettings)
    dispatch: DispatchSettings = Field(default_factory=DispatchSettings)
    budget: BudgetSettings = Field(default_factory=BudgetSettings)
    storage: StorageSettings = Field(default_factory=StorageSettings)
    web: WebSettings = Field(default_factory=WebSettings)
    auth: AuthSettings = Field(default_factory=AuthSettings)
    logs: LoggingSettings = Field(default_factory=LoggingSettings)
    golden: GoldenSettings = Field(default_factory=GoldenSettings)

    # None means the shipped library, which sodbreak.targets.library_path() finds through
    # importlib.resources. A relative default would break in an installed wheel, because
    # the library then sits in site-packages rather than beside the checkout.
    targets_root: Path | None = None

    # Secrets. These read from the environment only. SecretDeniedTomlSource drops them
    # from a TOML file, and SecretStr keeps them out of a repr or a log line.
    jira_user: SecretStr | None = None
    jira_token: SecretStr | None = None
    github_token: SecretStr | None = None
    bitbucket_token: SecretStr | None = None
    # An SSH private key for git alone, PEM text. The forge API still needs a token, so a
    # deploy key always pairs with one. A project usually supplies it as FORGE_DEPLOY_KEY.
    forge_deploy_key: SecretStr | None = None
    # known_hosts lines for a self hosted forge. github.com and bitbucket.org ship with
    # the package, so a hosted forge needs none.
    forge_known_hosts: SecretStr | None = None
    web_secret_key: SecretStr | None = None
    # The OIDC client secret, for the login code exchange.
    oidc_client_secret: SecretStr | None = None
    # Signs the API tokens sodbreak mints. Unset falls back to web_secret_key.
    api_token_key: SecretStr | None = None
    # Encrypts the per project secret store. One Fernet key, or several joined by a comma
    # with the newest first, which is how a rotation works. Unset refuses every secret write.
    secrets_key: SecretStr | None = None
    # The project secrets marked for the Act sandbox, by name. A private attribute rather
    # than a field, so no file, no variable, and no dump ever carries it. Only `for_project`
    # fills it, from the project's secret store, through `with_sandbox`. Each value reaches
    # the container as an environment variable and every record the run writes is redacted
    # against it.
    _sandbox_env: dict[str, SecretStr] = PrivateAttr(default_factory=dict)
    # Which kinds of run each sandbox secret reaches, by name. A name absent here reaches
    # every run. See `sodbreak.models.project.SecretUse`.
    _sandbox_uses: dict[str, frozenset[str]] = PrivateAttr(default_factory=dict)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,  # noqa: ARG003 - replaced, see below
        dotenv_settings: PydanticBaseSettingsSource,  # noqa: ARG003 - required by the base class
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Order the configuration sources.

        A keyword argument wins. The environment comes next. The TOML file supplies the
        defaults. The dotenv source is absent on purpose: ``.envrc`` is a `direnv` file
        rather than a dotenv file, and this process reads the environment that `direnv`
        already populated.

        :class:`UnderscoreEnvSettingsSource` replaces the supplied environment source. It
        does everything that source does, and it also accepts a single underscore in place
        of the nesting delimiter.

        :param settings_cls: The settings class under construction.
        :param init_settings: Values the caller passed to the constructor.
        :param env_settings: Unused. The subclass above reads the environment instead.
        :param dotenv_settings: Unused. Listed because the base class passes it.
        :param file_secret_settings: Values from a secrets directory, such as a mounted volume.
        :returns: The sources, highest precedence first.
        """
        return (
            init_settings,
            UnderscoreEnvSettingsSource(settings_cls),
            file_secret_settings,
            SecretDeniedTomlSource(settings_cls),
        )

    def council_shape(self, name: str = "default") -> CouncilShape:
        """Return one named council shape.

        :param name: The key under ``[council]``, such as ``default`` or ``meta``.
        :raises KeyError: No shape carries that name.
        :returns: The shape.
        """
        try:
            return self.council[name]
        except KeyError as exc:
            known = ", ".join(sorted(self.council)) or "none"
            raise KeyError(f"no council shape named {name!r}. Configured shapes: {known}") from exc

    def model_for_role(self, role: str) -> str:
        """Resolve a council role name to a pydantic-ai model string.

        Council code names a role and never a model. One table then swaps the whole mix,
        which is what makes a sweep cheap to run.

        :param role: A key from the ``[models]`` table, such as ``councilor.fast``.
        :raises KeyError: The table holds no such role.
        :returns: A pydantic-ai model string, such as ``anthropic:claude-sonnet-5``.
        """
        try:
            return self.models[role]
        except KeyError as exc:
            known = ", ".join(sorted(self.models)) or "none"
            raise KeyError(f"no model configured for role {role!r}. Known roles: {known}") from exc

    def redacted(self) -> dict[str, Any]:
        """Return the settings as a dictionary with every secret masked.

        ``sodbreak config show`` prints this. A secret renders as ``**********`` when it
        holds a value, and as ``null`` when it does not, so an operator can tell a set
        secret from an unset one without seeing either.

        :returns: A JSON ready dictionary holding no credential.
        """
        return self.model_dump(mode="json")

    def token_signing_key(self) -> str | None:
        """Return the key that signs an API token.

        ``api_token_key`` wins when set. The web secret key stands in otherwise, so a
        deployment that set one key still mints tokens. ``None`` means neither is set, and
        the API then accepts no minted token.

        :returns: The key, or ``None``.
        """
        for candidate in (self.api_token_key, self.web_secret_key):
            if candidate is not None and candidate.get_secret_value():
                return candidate.get_secret_value()
        return None

    def sandbox_values(self, use: str | None = None) -> dict[str, str]:
        """Reveal the secrets marked for the Act sandbox.

        Two callers read this, and nothing else should. :func:`sodbreak.act.harness
        .sandbox_capability` hands each value to the container as an environment variable,
        and :class:`sodbreak.act.redaction.Redactor` learns what to strip from every record.

        :param use: The kind of run the sandbox is for, one of
            :class:`~sodbreak.models.project.SecretUse`. A secret marked for other runs
            alone is left out. ``None`` returns every sandbox secret, which is what the
            redactor wants: it strips a value whichever run it could have reached.
        :returns: The values, by secret name. Empty for a process that runs no project.
        """
        return {
            name: value.get_secret_value()
            for name, value in self._sandbox_env.items()
            if use is None or name not in self._sandbox_uses or use in self._sandbox_uses[name]
        }

    def with_sandbox(
        self, values: Mapping[str, str], uses: Mapping[str, Collection[str]] | None = None
    ) -> Settings:
        """Return a copy of these settings that hands the given secrets to the sandbox.

        This is the one way the sandbox secrets are set. :meth:`for_project` calls it with
        what the project's owner marked, and a test calls it directly.

        :param values: The secrets, by name. An empty value is dropped.
        :param uses: Which kinds of run each secret reaches, by name. A name absent here
            reaches every run.
        :returns: A copy carrying the values. The original is unchanged.
        """
        copy = self.model_copy()
        copy._sandbox_env = {name: SecretStr(value) for name, value in values.items() if value}
        copy._sandbox_uses = {
            name: frozenset(str(use) for use in kinds)
            for name, kinds in (uses or {}).items()
            if name in copy._sandbox_env
        }
        return copy

    def for_project(
        self,
        config: ProjectConfig,
        secrets: Mapping[str, str] | None = None,
        *,
        sandbox: Mapping[str, str] | None = None,
        sandbox_uses: Mapping[str, Collection[str]] | None = None,
    ) -> Settings:
        """Return a copy of these settings that describes one project.

        Every consumer below the worker takes a :class:`Settings` and reads ``project``,
        ``jira``, ``forge``, ``models``, and ``budget`` from it. So a project record becomes
        a settings object, and the engine, the stages, the groom, the feedback channel, and
        the budget all run unchanged against it.

        Four things change. The three project tables come from the record. The model and
        budget overlays lay over the global tables, key by key. A credential the project's
        secret store holds under one of the names in :data:`PROJECT_SECRET_FIELDS` replaces
        the one the environment supplied, and every other secret stays. And the secrets the
        owner marked for the sandbox travel on the result, through :meth:`with_sandbox`,
        which is the only way they are ever set.

        Validation runs again on the result, so an epic from the wrong project fails here
        the same way it fails at startup.

        :param config: The project record.
        :param secrets: The project's decrypted secrets, by name. ``None`` means none.
        :param sandbox: The subset of those the Act sandbox may see, by name. ``None`` means
            none, and a cycle then runs with no project value in its container.
        :param sandbox_uses: Which kinds of run each sandbox secret reaches, by name. See
            :meth:`with_sandbox`.
        :returns: A new settings object.
        """
        data = self.model_dump()
        data["project"] = {"id": config.id, **config.rules.model_dump()}
        data["jira"] = config.jira.model_dump()
        data["forge"] = {
            **config.forge.model_dump(),
            # Where this process keeps its mirrors and worktrees is a fact about the
            # process, not the project. A record seeded on a laptop, or by a worker with a
            # host mount, carries that machine's paths, and a Job on a fresh pod must not
            # try to create them.
            **{name: data["forge"][name] for name in PROCESS_FORGE_FIELDS},
        }
        data["models"] = {**self.models, **config.models}
        data["budget"] = {**self.budget.model_dump(), **config.budget}
        for name, field in PROJECT_SECRET_FIELDS.items():
            if secrets and secrets.get(name):
                data[field] = SecretStr(secrets[name])
        return Settings(**data).with_sandbox(sandbox or {}, sandbox_uses)


def default_config_paths() -> tuple[Path, ...]:
    """Return the TOML files that supply defaults.

    ``SODBREAK_CONFIG_FILE`` replaces the list when it holds a value. This gives the
    Helm chart one variable to point at a mounted ConfigMap.

    The two ``local`` paths are git ignored. Each one wins over the tracked file, so a
    private value such as the Jira site stays out of a public repository. An absent file is
    not an error, and no entry in the list is required.

    :returns: The candidate paths, in increasing order of precedence.
    """
    override = os.environ.get("SODBREAK_CONFIG_FILE")
    if override:
        return (Path(override),)
    return DEFAULT_CONFIG_PATHS


def load_settings(config_file: Path | str | None = None, **overrides: Any) -> Settings:
    """Build the settings for this process.

    :param config_file: A TOML file to read instead of :func:`default_config_paths`.
    :param overrides: Values that beat both the file and the environment. Tests use these.
    :returns: The resolved settings.

    .. note::
       A missing TOML file is not an error. Every field carries a default, so sodbreak
       runs with no configuration file at all.
    """
    paths: tuple[Path, ...] = (Path(config_file),) if config_file else default_config_paths()

    class _ScopedSettings(Settings):
        model_config: ClassVar[SettingsConfigDict] = SettingsConfigDict(
            **{**Settings.model_config, "toml_file": paths}
        )

    return _ScopedSettings(**overrides)
