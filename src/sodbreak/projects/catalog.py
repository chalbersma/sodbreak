"""The projects one store holds, and what each one becomes at runtime.

:class:`ProjectCatalog` is the one place that reads and writes a
:class:`~sodbreak.models.project.ProjectConfig`. The web process, the worker, and the command
line all go through it, so the uniqueness rules live once.

Two rules the catalog enforces, each with a sentence that says why.

1. No two enabled projects share a Jira project key. ``WORK#<issue_key>`` and
   ``reports/<issue_key>/`` carry no project id, so two projects on one key would share
   every work record.
2. A project that can run names a repository. ``WorkspaceManager.from_settings`` defaults the
   organization and the repository to ``local/repo`` when both are empty, so two such
   projects would share one mirror on disk.

The catalog also turns a record into the two things every other layer takes: a
:class:`~sodbreak.config.Settings` object through :meth:`ProjectCatalog.settings_for`, and a
:class:`~sodbreak.targets.registry.TargetRegistry` through :meth:`ProjectCatalog.registry_for`.
The settings come from :meth:`~sodbreak.config.Settings.for_project`, with the project's
secrets laid over the global credentials. The registry is the shipped library with the
project's overrides laid over it.

**Seeding.** A fresh store holds no project. :meth:`ProjectCatalog.seed_from_settings` writes
one from the TOML file, with a conditional write so two processes starting together write it
once. After that the record is the truth, and the file seeds nothing.

:var ENABLED: The status index value of an enabled project.
:var DISABLED: The status index value of a disabled project.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sodbreak.config import PROCESS_FORGE_FIELDS, ForgeSettings
from sodbreak.logging import get_logger
from sodbreak.models.auth import Role, normalize_user_id
from sodbreak.models.project import ProjectConfig, TargetOverride
from sodbreak.projects.secrets import SecretStore, SecretStoreError
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import (
    project_config_key,
    target_override_key,
    target_override_prefix,
)
from sodbreak.targets.loader import TargetFileError, parse_target
from sodbreak.targets.registry import TargetRegistry, load_registry

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.config import Settings
    from sodbreak.models.target import Target
    from sodbreak.storage.base import RecordStore

__all__ = [
    "DISABLED",
    "ENABLED",
    "ProjectCatalog",
    "ProjectError",
    "project_config_record",
]

LOGGER = get_logger(__name__)

#: The status index value of an enabled project.
ENABLED = "enabled"

#: The status index value of a disabled project.
DISABLED = "disabled"


class ProjectError(Exception):
    """A project cannot be created, changed, or used as asked.

    The message says why in one sentence, because a form shows it to a person and a command
    prints it.
    """


def project_config_record(config: ProjectConfig, *, version: int = 0) -> Record:
    """Build the record one project configuration travels in.

    The status is ``enabled`` or ``disabled``, so the status index lists every project with
    two queries and no scan.

    :param config: The configuration.
    :param version: The version to write.
    :returns: The record.
    """
    pk, sk = project_config_key(config.id)
    return Record(
        pk=pk,
        sk=sk,
        kind=RecordKind.PROJECT_CONFIG,
        data=config.model_dump(mode="json"),
        status=config.status,
        version=version,
    )


def _override_record(override: TargetOverride, *, version: int = 0) -> Record:
    """Build the record one target override travels in.

    :param override: The override.
    :param version: The version to write.
    :returns: The record.
    """
    pk, sk = target_override_key(override.project_id, override.target_id)
    return Record(
        pk=pk,
        sk=sk,
        kind=RecordKind.TARGET_OVERRIDE,
        data=override.model_dump(mode="json"),
        version=version,
    )


@dataclass(slots=True)
class ProjectCatalog:
    """Read and write the projects one store holds.

    :ivar records: The record store.
    :ivar settings: The process settings. They supply the global tables a project overlays,
        the secrets key, and the seed.
    :ivar library: The shipped target library, which every project overlays. ``None`` loads
        it on first use.
    """

    records: RecordStore
    settings: Settings
    library: TargetRegistry | None = None
    _parsed: dict[tuple[str, str, str], Target] = field(default_factory=dict, repr=False)

    # --- reads -------------------------------------------------------------------------

    def get(self, project_id: str) -> ProjectConfig | None:
        """Read one project.

        :param project_id: The project id.
        :returns: The configuration, or ``None`` when the store holds none.
        """
        pk, sk = project_config_key(project_id)
        found = self.records.get(pk, sk)
        return None if found is None else ProjectConfig.model_validate(found.data)

    def require(self, project_id: str) -> ProjectConfig:
        """Read one project, or refuse.

        :param project_id: The project id.
        :raises ProjectError: The store holds no such project.
        :returns: The configuration.
        """
        found = self.get(project_id)
        if found is None:
            raise ProjectError(f"no project {project_id!r} exists")
        return found

    def list(self, *, enabled_only: bool = True) -> list[ProjectConfig]:
        """List the projects, in id order.

        :param enabled_only: Leave disabled projects out.
        :returns: The configurations.
        """
        statuses = (ENABLED,) if enabled_only else (ENABLED, DISABLED)
        found: list[ProjectConfig] = []
        for status in statuses:
            for record in self.records.query_status(status):
                if record.kind is RecordKind.PROJECT_CONFIG:
                    found.append(ProjectConfig.model_validate(record.data))
        return sorted(found, key=lambda config: config.id)

    def roles_for(self, user_id: str) -> dict[str, Role]:
        """Return the role one user holds in every enabled project.

        The web gate calls this once per request to build the principal, so an
        authorization check costs no read of its own.

        :param user_id: The user id, in any spelling.
        :returns: A project id mapped to the role held there.
        """
        normalized = normalize_user_id(user_id)
        roles: dict[str, Role] = {}
        for config in self.list():
            role = config.acl.get(normalized)
            if role is not None:
                roles[config.id] = role
        return roles

    # --- writes ------------------------------------------------------------------------

    def create(self, config: ProjectConfig, *, by: str) -> ProjectConfig:
        """Write a new project.

        :param config: The configuration.
        :param by: Who created it.
        :raises ProjectError: A project with that id exists, or a uniqueness rule fails.
        :returns: The stored configuration.
        """
        self._check(config)
        now = dt.datetime.now(tz=dt.UTC)
        stamped = config.model_copy(
            update={"created_by": by, "updated_by": by, "created_at": now, "updated_at": now}
        )
        if not self.records.put_if_unchanged(project_config_record(stamped), None):
            raise ProjectError(f"a project {config.id!r} already exists")
        LOGGER.info("a person created a project", extra={"project": config.id, "by": by})
        return stamped

    def update(self, config: ProjectConfig, *, by: str) -> ProjectConfig:
        """Replace one project's configuration.

        The write is conditional on the version the caller read, so two owners editing one
        project at once cannot overwrite each other without a word.

        :param config: The new configuration. Its id names the project to replace.
        :param by: Who changed it.
        :raises ProjectError: No such project exists, a uniqueness rule fails, or another
            writer changed the project first.
        :returns: The stored configuration.
        """
        pk, sk = project_config_key(config.id)
        found = self.records.get(pk, sk)
        if found is None:
            raise ProjectError(f"no project {config.id!r} exists")
        self._check(config)
        held = ProjectConfig.model_validate(found.data)
        stamped = config.model_copy(
            update={
                "created_by": held.created_by,
                "created_at": held.created_at,
                "updated_by": by,
                "updated_at": dt.datetime.now(tz=dt.UTC),
            }
        )
        record = project_config_record(stamped, version=found.version + 1)
        if not self.records.put_if_unchanged(record, found.version):
            raise ProjectError(f"another writer changed {config.id}. Reload and try again")
        LOGGER.info("a person changed a project", extra={"project": config.id, "by": by})
        return stamped

    def set_enabled(self, project_id: str, enabled: bool, *, by: str) -> ProjectConfig:
        """Turn one project on or off.

        A disabled project renders for an admin and for nobody else, and no worker polls it.
        Its records stay.

        :param project_id: The project id.
        :param enabled: True to enable, False to disable.
        :param by: Who pressed it.
        :raises ProjectError: No such project exists, or another writer won.
        :returns: The stored configuration.
        """
        held = self.require(project_id)
        return self.update(held.model_copy(update={"enabled": enabled}), by=by)

    def grant(self, project_id: str, user_id: str, role: Role, *, by: str) -> ProjectConfig:
        """Give one user a role in one project, replacing any role they held.

        :param project_id: The project id.
        :param user_id: The user id, in any spelling.
        :param role: The role to grant.
        :param by: Who granted it.
        :raises ProjectError: No such project exists, or another writer won.
        :returns: The stored configuration.
        """
        held = self.require(project_id)
        acl = {**held.acl, normalize_user_id(user_id): role}
        return self.update(held.model_copy(update={"acl": acl}), by=by)

    def revoke(self, project_id: str, user_id: str, *, by: str) -> ProjectConfig:
        """Remove one user from one project's ACL.

        :param project_id: The project id.
        :param user_id: The user id, in any spelling.
        :param by: Who revoked it.
        :raises ProjectError: No such project exists, the user holds no role there, or
            another writer won.
        :returns: The stored configuration.
        """
        held = self.require(project_id)
        normalized = normalize_user_id(user_id)
        if normalized not in held.acl:
            raise ProjectError(f"{normalized} holds no role in {project_id}")
        acl = {member: role for member, role in held.acl.items() if member != normalized}
        return self.update(held.model_copy(update={"acl": acl}), by=by)

    def seed_from_settings(self, *, by: str = "seed") -> ProjectConfig:
        """Write the first project from the TOML file, when the store holds none.

        Both the web process and the worker call this at startup. The write is conditional
        on the record being absent, so two processes starting together write it once and the
        loser reads what the winner wrote.

        :param by: Who the record names as its creator.
        :returns: The project the store holds afterwards, new or existing.
        """
        project_id = self.settings.project.id
        existing = self.get(project_id)
        if existing is not None:
            return existing
        try:
            created = self.create(self.config_from_settings(), by=by)
        except ProjectError:
            # Either another process won the race, in which case the record is there to
            # read, or the TOML describes a project the rules refuse, in which case the
            # refusal is the message an operator needs rather than "no project exists".
            found = self.get(project_id)
            if found is None:
                raise
            created = found
        else:
            LOGGER.info("seeded the first project from the settings", extra={"project": project_id})
        return created

    def config_from_settings(self) -> ProjectConfig:
        """Build the project the TOML file describes, without writing it.

        :meth:`seed_from_settings` writes this on a fresh store. A request whose store does
        not answer reads it too, so a page can still render against the configured project.

        :returns: The configuration.
        """
        return ProjectConfig(
            id=self.settings.project.id,
            jira=self.settings.jira,
            # The mirror and worktree roots describe this process, not the project, so the
            # record keeps the defaults rather than a laptop path. See PROCESS_FORGE_FIELDS.
            forge=self.settings.forge.model_copy(
                update={name: getattr(ForgeSettings(), name) for name in PROCESS_FORGE_FIELDS}
            ),
            rules=self.settings.project.model_dump(exclude={"id"}),
        )

    # --- target overrides --------------------------------------------------------------

    def target_overrides(self, project_id: str) -> list[TargetOverride]:
        """List the targets one project supplies or replaces.

        :param project_id: The project id.
        :returns: The overrides, in target id order.
        """
        pk, _ = target_override_key(project_id, "")
        found = self.records.query(pk, sk_prefix=target_override_prefix())
        return [TargetOverride.model_validate(record.data) for record in found]

    def set_target_override(self, project_id: str, source: str, *, by: str) -> TargetOverride:
        """Add or replace one target for one project.

        The text meets every rule a shipped file meets, through the same parser. The id comes
        from the frontmatter.

        :param project_id: The project id.
        :param source: The whole markdown text, frontmatter included.
        :param by: Who set it.
        :raises ProjectError: No such project exists, or the text is not a valid target.
        :returns: The stored override.
        """
        self.require(project_id)
        try:
            target = parse_target(source, f"{project_id} override")
        except TargetFileError as exc:
            raise ProjectError(str(exc)) from exc
        now = dt.datetime.now(tz=dt.UTC)
        pk, sk = target_override_key(project_id, target.id)
        found = self.records.get(pk, sk)
        created_at = now
        if found is not None:
            created_at = TargetOverride.model_validate(found.data).created_at or now
        override = TargetOverride(
            project_id=project_id,
            target_id=target.id,
            source=source,
            set_by=by,
            created_at=created_at,
            updated_at=now,
        )
        version = 0 if found is None else found.version + 1
        self.records.put(_override_record(override, version=version))
        LOGGER.info(
            "a person set a target override",
            extra={"project": project_id, "target": target.id, "by": by},
        )
        return override

    def remove_target_override(self, project_id: str, target_id: str, *, by: str) -> bool:
        """Remove one target override.

        :param project_id: The project id.
        :param target_id: The target id.
        :param by: Who removed it.
        :returns: True when an override was there to remove.
        """
        pk, sk = target_override_key(project_id, target_id)
        removed = self.records.delete(pk, sk)
        if removed:
            LOGGER.info(
                "a person removed a target override",
                extra={"project": project_id, "target": target_id, "by": by},
            )
        return removed

    def registry_for(self, project: ProjectConfig | str) -> TargetRegistry:
        """Build the target registry one project scores against.

        The shipped library is the base. The project's overrides replace or add targets, and
        its disabled list drops some. A parsed override is cached by its text, so a page that
        renders the registry on every request parses nothing twice.

        :param project: The project, or its id.
        :raises ProjectError: The id names no project, or an override no longer parses.
        :returns: The registry.
        """
        config = project if isinstance(project, ProjectConfig) else self.require(project)
        overlays: list[Target] = []
        for override in self.target_overrides(config.id):
            cache_key = (config.id, override.target_id, override.source)
            if cache_key not in self._parsed:
                try:
                    self._parsed[cache_key] = parse_target(
                        override.source, f"{config.id} override {override.target_id}"
                    )
                except TargetFileError as exc:
                    raise ProjectError(str(exc)) from exc
            overlays.append(self._parsed[cache_key])
        return self._library().overlay(overlays, disabled=config.disabled_targets)

    # --- runtime views -----------------------------------------------------------------

    def fingerprint(self, project: ProjectConfig | str) -> str:
        """Summarize everything a running project is built from, in one short string.

        The fleet rebuilds a project worker when this changes and leaves it alone when it
        does not. The configuration, the names and write times of the secrets, and the write
        times of the target overrides all go in. The secret values stay out, because the
        write time changes whenever a value does and the fingerprint lands in a log line.

        :param project: The project, or its id.
        :raises ProjectError: The id names no project.
        :returns: A hex digest, sixteen characters long.
        """
        config = project if isinstance(project, ProjectConfig) else self.require(project)
        parts = [config.model_dump_json()]
        parts.extend(
            f"secret {secret.name} {secret.updated_at}" for secret in self.secrets(config).names()
        )
        parts.extend(
            f"target {override.target_id} {override.updated_at}"
            for override in self.target_overrides(config.id)
        )
        return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]

    def secrets(self, project: ProjectConfig | str) -> SecretStore:
        """Return the secret store of one project.

        :param project: The project, or its id.
        :returns: The store, keyed with ``SODBREAK_SECRETS_KEY`` when that is set.
        """
        project_id = project.id if isinstance(project, ProjectConfig) else project
        key = self.settings.secrets_key
        return SecretStore(
            records=self.records,
            project_id=project_id,
            key=None if key is None else key.get_secret_value() or None,
        )

    def settings_for(self, project: ProjectConfig | str) -> Settings:
        """Build the settings object one project runs under.

        This is :meth:`~sodbreak.config.Settings.for_project` with the project's secrets laid
        over the global credentials. A store with no key, or a secret no configured key
        decrypts, falls back to the global credentials and logs once, because a project that
        cannot read its own token should still render its pages.

        :param project: The project, or its id.
        :raises ProjectError: The id names no project.
        :returns: The settings.
        """
        config = project if isinstance(project, ProjectConfig) else self.require(project)
        store = self.secrets(config)
        secrets: dict[str, str] = {}
        if store.has_key():
            try:
                secrets = store.reveal_all()
            except SecretStoreError as exc:
                LOGGER.warning(
                    "the project secrets are unreadable, so the global credentials apply",
                    extra={"project": config.id, "reason": str(exc)},
                )
        # The sandbox sees the secrets the owner marked for it and nothing else. A Jira or
        # forge token stays on the host, where the client and the push run.
        marked = [secret for secret in store.names() if secret.expose_to_sandbox]
        sandbox = {s.name: secrets[s.name] for s in marked if s.name in secrets}
        # Which runs each one reaches. An ops tool's key stays out of an Act cycle's
        # sandbox, so a pull request cannot carry it out. See `SecretUse`.
        uses = {s.name: [str(use) for use in s.uses] for s in marked if s.uses}
        return self.settings.for_project(config, secrets, sandbox=sandbox, sandbox_uses=uses)

    # --- internals ---------------------------------------------------------------------

    def _library(self) -> TargetRegistry:
        """Return the shipped library, loading it on first use.

        :returns: The registry.
        """
        if self.library is None:
            self.library = load_registry(self.settings.targets_root)
        return self.library

    def _check(self, config: ProjectConfig) -> None:
        """Apply the two uniqueness rules.

        :param config: The configuration about to be written.
        :raises ProjectError: A rule fails.
        """
        if not config.enabled:
            return
        if config.can_run():
            forge = config.forge
            if not forge.repo_url and not (forge.org and forge.repo):
                raise ProjectError(
                    f"{config.id} can poll Jira and names no repository. Set forge.org and "
                    "forge.repo, or forge.repo_url, because two projects with neither would "
                    "share one mirror on disk"
                )
        if not config.jira.project_key:
            return
        for other in self.list():
            if other.id != config.id and other.jira.project_key == config.jira.project_key:
                raise ProjectError(
                    f"{other.id} already uses the Jira project {config.jira.project_key}. "
                    "Two projects cannot share one, because a work record is keyed by the "
                    "issue key alone"
                )
