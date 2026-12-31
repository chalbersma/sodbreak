"""The project settings page, where an owner configures one project.

Six things an owner changes here, each a form on one page. The project record itself: the
Jira site and epic, the repository, the maturity rule. The members, as an ACL of user ids
and roles. The targets: a markdown file pasted in replaces a shipped target or adds one, and
a shipped target can be turned off. The model overlay: one council role pointed at another
model for this project alone. The budget overlay: one ceiling changed for this project alone.
The secrets: a value set once and never read back.

The queue switch sits here too, because this is the page an owner opens to ask what the
project is doing, and holding it is the next thing they want. The dashboard carries the
same control.

Every write passes through :class:`~sodbreak.projects.catalog.ProjectCatalog`, so the
uniqueness rules and the conditional writes apply here the same as on the command line. A
refused value comes back as one sentence on the page.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from flask import Blueprint, flash, redirect, render_template, url_for
from pydantic import ValidationError
from werkzeug.wrappers import Response

from sodbreak.config import FORGE_SECRET_ROLES
from sodbreak.forges.access import ForgeAccess, probe_api, probe_git, token_secret_name
from sodbreak.forges.base import ForgeError, bitbucket_cloud
from sodbreak.forges.workspace import GitError
from sodbreak.llm.providers import resolve_providers
from sodbreak.logging import get_logger
from sodbreak.models.auth import Role
from sodbreak.models.project import ProjectConfig, SecretKind
from sodbreak.projects.catalog import ProjectError
from sodbreak.projects.secrets import SecretStoreError
from sodbreak.web.context import context
from sodbreak.web.forms import (
    BudgetOverrideForm,
    DeployKeyForm,
    ForgeCheckForm,
    ForgeTokenForm,
    KnownHostsForm,
    MaxJobsForm,
    MemberForm,
    ModelOverrideForm,
    ProjectForm,
    QueuePauseForm,
    RemoveKeyForm,
    RevokeMemberForm,
    SecretForm,
    SecretNameForm,
    TargetIdForm,
    TargetOverrideForm,
)
from sodbreak.web.scope import scope
from sodbreak.web.seats import budget_rows, seat_rows
from sodbreak.web.security import actor, requires, requires_admin

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.models.score import ProjectState

__all__ = ["bp"]

LOGGER = get_logger(__name__)

bp = Blueprint("project_settings", __name__, url_prefix="/settings")


def _back() -> Response:
    """Return to the settings page of the current project.

    :returns: The redirect.
    """
    return redirect(url_for("project_settings.index"))


def _project_form(config: ProjectConfig) -> ProjectForm:
    """Fill the project form from one record.

    :param config: The record.
    :returns: The form, with every field set.
    """
    cloud = config.jira.cloud
    return ProjectForm(
        data={
            "name": config.name,
            "jira_url": config.jira.url,
            "jira_project_key": config.jira.project_key,
            "jira_epic": config.jira.epic,
            "jira_framework_type": config.jira.framework_type,
            "jira_cloud": "" if cloud is None else str(cloud).lower(),
            "forge_kind": config.forge.kind,
            "forge_base_url": config.forge.base_url,
            "forge_org": config.forge.org,
            "forge_repo": config.forge.repo,
            "forge_repo_url": config.forge.repo_url,
            "forge_default_branch": config.forge.default_branch,
            "forge_branch_prefix": config.forge.branch_prefix,
            "pass_level": config.rules.pass_level,
            "promote_quorum": f"{config.rules.promote_quorum:g}",
            "promote_cycles": config.rules.promote_cycles,
            "promote_blocking_fail": config.rules.promote_blocking_fail,
            "promote_confirm": config.rules.promote_confirm,
            "demote_cycles": config.rules.demote_cycles,
        }
    )


def _apply(form: ProjectForm, config: ProjectConfig) -> ProjectConfig:
    """Build the record the form describes, running every validator.

    :param form: The submitted form.
    :param config: The record it edits.
    :raises ValidationError: A value fails a settings rule.
    :returns: The new record.
    """
    data: dict[str, Any] = config.model_dump()
    data["name"] = (form.name.data or "").strip()
    cloud = form.jira_cloud.data or ""
    data["jira"].update(
        {
            "url": (form.jira_url.data or "").strip(),
            "project_key": (form.jira_project_key.data or "").strip(),
            "epic": (form.jira_epic.data or "").strip(),
            "framework_type": (form.jira_framework_type.data or "").strip(),
            "cloud": None if not cloud else cloud == "true",
        }
    )
    data["forge"].update(
        {
            "kind": form.forge_kind.data or "github",
            "base_url": (form.forge_base_url.data or "").strip(),
            "org": (form.forge_org.data or "").strip(),
            "repo": (form.forge_repo.data or "").strip(),
            "repo_url": (form.forge_repo_url.data or "").strip(),
            "default_branch": (form.forge_default_branch.data or "main").strip() or "main",
            "branch_prefix": (form.forge_branch_prefix.data or "sodbreak/").strip() or "sodbreak/",
        }
    )
    data["rules"].update(
        {
            "pass_level": form.pass_level.data,
            "promote_quorum": form.promote_quorum.data,
            "promote_cycles": form.promote_cycles.data,
            "promote_blocking_fail": form.promote_blocking_fail.data,
            "promote_confirm": bool(form.promote_confirm.data),
            "demote_cycles": form.demote_cycles.data,
        }
    )
    return ProjectConfig.model_validate(data)


def _first_line(exc: Exception) -> str:
    """Render an error as the one line a flash can hold.

    :param exc: The raised error.
    :returns: The first line.
    """
    if isinstance(exc, ValidationError):
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first.get("loc", ())) or "the project"
        return f"{where}: {first.get('msg', 'is not valid')}"
    return str(exc).splitlines()[0]


def _queue_state() -> ProjectState | None:
    """Read the queue switch, or ``None`` when the store did not answer.

    :returns: The state.
    """
    from sodbreak.storage.base import StorageError

    try:
        return scope().reader.project()
    except StorageError:
        LOGGER.warning("the settings page could not read the queue switch", exc_info=True)
        return None


@bp.route("/")
@requires(Role.OWNER)
def index() -> str:
    """Render every setting of the current project.

    :returns: The page.
    """
    held = scope()
    ctx = context()
    config = held.project
    shipped = ctx.registry
    overrides = {
        override.target_id: override for override in ctx.catalog.target_overrides(config.id)
    }
    secrets = ctx.catalog.secrets(config)
    names = {secret.name for secret in secrets.names()}
    return render_template(
        "project_settings/index.html",
        config=config,
        project_form=_project_form(config),
        max_jobs_form=MaxJobsForm(data={"max_jobs": config.max_jobs}),
        platform_max_jobs=ctx.settings.dispatch.max_jobs_per_project,
        access=_access(config, names),
        token_name=token_secret_name(config.forge.kind),
        bitbucket_cloud=config.forge.kind == "bitbucket" and bitbucket_cloud(config.forge.base_url),
        self_hosted=bool(config.forge.base_url)
        and not (config.forge.kind == "bitbucket" and bitbucket_cloud(config.forge.base_url)),
        held_secrets=names,
        secret_roles=FORGE_SECRET_ROLES,
        token_form=ForgeTokenForm(),
        key_form=DeployKeyForm(),
        hosts_form=KnownHostsForm(),
        check_form=ForgeCheckForm(),
        members=sorted(config.acl.items()),
        member_form=MemberForm(),
        revoke_form=RevokeMemberForm(),
        shipped=list(shipped),
        overrides=overrides,
        disabled_targets=set(config.disabled_targets),
        target_form=TargetOverrideForm(),
        target_id_form=TargetIdForm(),
        model_rows=seat_rows(
            ctx.settings.models,
            resolve_providers(ctx.settings.providers),
            overrides=config.models,
        ),
        model_form=ModelOverrideForm(),
        remove_form=RemoveKeyForm(),
        budget_rows=budget_rows(ctx.settings.budget, config.budget),
        budget_form=BudgetOverrideForm(),
        secrets=secrets.names(),
        secrets_enabled=secrets.has_key(),
        secret_form=SecretForm(),
        secret_name_form=SecretNameForm(),
        queue=_queue_state(),
        pause_form=QueuePauseForm(back="settings"),
    )


def _access(config: ProjectConfig, held: set[str]) -> ForgeAccess | None:
    """Work out which credential reaches the repository, or ``None`` when that fails.

    The derivation reads the secret store. A store that does not answer must not take the
    whole settings page down with it, so the card says it could not tell rather than 500.

    :param config: The project.
    :param held: The secret names the project holds.
    :returns: The picture, or ``None``.
    """
    try:
        return ForgeAccess.resolve(context().catalog.settings_for(config), held)
    except Exception:
        LOGGER.warning("the settings page could not resolve the forge access", exc_info=True)
        return None


@bp.route("/max-jobs", methods=["POST"])
@requires_admin
def save_max_jobs() -> Response:
    """Set or clear how many ephemeral worker Jobs this project may run at once.

    An admin's write rather than an owner's, because a Job is cluster capacity every
    project shares. An empty value clears the override. The dispatcher reads the record on
    its next run, so nothing restarts.

    :returns: A redirect back to the page.
    """
    form = MaxJobsForm()
    if not form.validate_on_submit():
        flash("the jobs cap has to be a whole number from 1 to 64, or empty.", "error")
        return _back()
    config = scope().project
    try:
        updated = context().catalog.update(
            config.model_copy(update={"max_jobs": form.max_jobs.data}), by=actor()
        )
    except ProjectError as exc:
        flash(_first_line(exc), "error")
    else:
        if updated.max_jobs is None:
            flash(f"{updated.id} reads the platform jobs cap again.", "ok")
        else:
            flash(f"{updated.id} may run {updated.max_jobs} jobs at once.", "ok")
    return _back()


@bp.route("/project", methods=["POST"])
@requires(Role.OWNER)
def save_project() -> Response:
    """Replace the project record with what the form says.

    :returns: A redirect back to the page.
    """
    form = ProjectForm()
    if not form.validate_on_submit():
        flash("that form did not arrive whole. Check the numbers and try again.", "error")
        return _back()
    try:
        config = _apply(form, scope().project)
        context().catalog.update(config, by=actor())
    except (ValidationError, ValueError, ProjectError) as exc:
        flash(_first_line(exc), "error")
    else:
        flash("the project is saved. The next request reads it.", "ok")
    return _back()


@bp.route("/members", methods=["POST"])
@requires(Role.OWNER)
def grant() -> Response:
    """Give one user a role here.

    :returns: A redirect back to the page.
    """
    form = MemberForm()
    if not form.validate_on_submit():
        flash("that form did not arrive whole. Name a user and a role.", "error")
        return _back()
    ctx = context()
    try:
        role = Role(form.role.data or "watcher")
        user = ctx.users.ensure(form.user_id.data or "", by=actor())
        ctx.catalog.grant(scope().project.id, user.id, role, by=actor())
    except (ValueError, ProjectError) as exc:
        flash(str(exc), "error")
    except Exception as exc:  # AuthError from ensure, which has its own sentence.
        flash(str(exc), "error")
    else:
        flash(f"{user.id} is a {role} here.", "ok")
    return _back()


@bp.route("/members/revoke", methods=["POST"])
@requires(Role.OWNER)
def revoke() -> Response:
    """Remove one user from the ACL.

    An owner cannot remove themself. The last owner would otherwise leave a project nobody
    configures, and a platform admin is the one who fixes that.

    :returns: A redirect back to the page.
    """
    form = RevokeMemberForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and try again.", "error")
        return _back()
    wanted = (form.user_id.data or "").strip().casefold()
    if wanted == actor():
        flash("you cannot revoke your own role. Ask another owner or a platform admin.", "error")
        return _back()
    try:
        context().catalog.revoke(scope().project.id, wanted, by=actor())
    except (ValueError, ProjectError) as exc:
        flash(str(exc), "error")
    else:
        flash(f"{wanted} holds no role here now.", "ok")
    return _back()


@bp.route("/targets", methods=["POST"])
@requires(Role.OWNER)
def save_target() -> Response:
    """Add or replace one target from pasted markdown.

    :returns: A redirect back to the page.
    """
    form = TargetOverrideForm()
    if not form.validate_on_submit():
        flash("paste the whole target file, frontmatter included.", "error")
        return _back()
    try:
        override = context().catalog.set_target_override(
            scope().project.id, form.source.data or "", by=actor()
        )
    except ProjectError as exc:
        flash(str(exc), "error")
    else:
        flash(f"{override.target_id} is this project's target now.", "ok")
    return _back()


@bp.route("/targets/remove", methods=["POST"])
@requires(Role.OWNER)
def remove_target() -> Response:
    """Drop one override, so the shipped target applies again.

    :returns: A redirect back to the page.
    """
    form = TargetIdForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and try again.", "error")
        return _back()
    target_id = form.target_id.data or ""
    if context().catalog.remove_target_override(scope().project.id, target_id, by=actor()):
        flash(f"{target_id} reads the shipped file again.", "ok")
    else:
        flash(f"{target_id} carried no override.", "error")
    return _back()


@bp.route("/targets/disable", methods=["POST"])
@requires(Role.OWNER)
def disable_target() -> Response:
    """Turn one target off for this project, or back on.

    :returns: A redirect back to the page.
    """
    form = TargetIdForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and try again.", "error")
        return _back()
    target_id = form.target_id.data or ""
    config = scope().project
    disabled = set(config.disabled_targets)
    turning_off = target_id not in disabled
    disabled.symmetric_difference_update({target_id})
    try:
        context().catalog.update(
            config.model_copy(update={"disabled_targets": sorted(disabled)}), by=actor()
        )
    except (ValidationError, ProjectError) as exc:
        flash(_first_line(exc), "error")
    else:
        flash(f"{target_id} is {'off' if turning_off else 'on'} for this project.", "ok")
    return _back()


@bp.route("/models", methods=["POST"])
@requires(Role.OWNER)
def save_model() -> Response:
    """Point one role at a model for this project.

    :returns: A redirect back to the page.
    """
    form = ModelOverrideForm()
    if not form.validate_on_submit():
        flash("name a role and a model.", "error")
        return _back()
    config = scope().project
    role = (form.role.data or "").strip()
    models = {**config.models, role: (form.model.data or "").strip()}
    try:
        context().catalog.update(config.model_copy(update={"models": models}), by=actor())
    except (ValidationError, ProjectError) as exc:
        flash(_first_line(exc), "error")
    else:
        flash(f"{role} reaches {models[role]} in this project.", "ok")
    return _back()


@bp.route("/models/remove", methods=["POST"])
@requires(Role.OWNER)
def remove_model() -> Response:
    """Drop one model override, so the global table applies again.

    :returns: A redirect back to the page.
    """
    form = RemoveKeyForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and try again.", "error")
        return _back()
    config = scope().project
    key = form.key.data or ""
    models = {role: model for role, model in config.models.items() if role != key}
    try:
        context().catalog.update(config.model_copy(update={"models": models}), by=actor())
    except (ValidationError, ProjectError) as exc:
        flash(_first_line(exc), "error")
    else:
        flash(f"{key} reads the global table again.", "ok")
    return _back()


@bp.route("/budget", methods=["POST"])
@requires(Role.OWNER)
def save_budget() -> Response:
    """Change one budget ceiling for this project.

    :returns: A redirect back to the page.
    """
    form = BudgetOverrideForm()
    if not form.validate_on_submit():
        flash("name a budget field and a value.", "error")
        return _back()
    config = scope().project
    key = (form.key.data or "").strip()
    raw = (form.value.data or "").strip()
    try:
        value: float | int = int(raw) if raw.lstrip("-").isdigit() else float(raw)
        updated = ProjectConfig.model_validate(
            {**config.model_dump(), "budget": {**config.budget, key: value}}
        )
        context().catalog.update(updated, by=actor())
    except (ValueError, ValidationError, ProjectError) as exc:
        flash(_first_line(exc), "error")
    else:
        flash(f"{key} is {value:g} in this project.", "ok")
    return _back()


@bp.route("/budget/remove", methods=["POST"])
@requires(Role.OWNER)
def remove_budget() -> Response:
    """Drop one budget override, so the global ceiling applies again.

    :returns: A redirect back to the page.
    """
    form = RemoveKeyForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and try again.", "error")
        return _back()
    config = scope().project
    key = form.key.data or ""
    budget = {name: value for name, value in config.budget.items() if name != key}
    try:
        context().catalog.update(config.model_copy(update={"budget": budget}), by=actor())
    except (ValidationError, ProjectError) as exc:
        flash(_first_line(exc), "error")
    else:
        flash(f"{key} reads the global ceiling again.", "ok")
    return _back()


@bp.route("/secrets", methods=["POST"])
@requires(Role.OWNER)
def save_secret() -> Response:
    """Set one secret. The value is encrypted and never shown again.

    :returns: A redirect back to the page.
    """
    form = SecretForm()
    if not form.validate_on_submit():
        flash("name the secret and give it a value.", "error")
        return _back()
    store = context().catalog.secrets(scope().project)
    try:
        secret = store.set(
            (form.name.data or "").strip().upper(),
            form.value.data or "",
            by=actor(),
            kind=SecretKind(form.kind.data or "other"),
            expose_to_sandbox=bool(form.expose_to_sandbox.data),
            note=(form.note.data or "").strip(),
            uses=form.uses(),
        )
    except (SecretStoreError, ValidationError, ValueError) as exc:
        flash(_first_line(exc), "error")
    else:
        if secret.expose_to_sandbox and not secret.uses:
            flash(
                f"{secret.name} is set and marked for the sandbox, but no run may read it. "
                "Tick at least one kind of run, or clear the sandbox box.",
                "error",
            )
        else:
            flash(f"{secret.name} is set. Nobody reads it back.", "ok")
    return _back()


def _set_forge_secret(name: str, value: str, note: str) -> Response:
    """Write one of the well known repository secrets.

    The three forge forms fix the name on the server, so this is the one write they share.
    A forge credential is host side, so it never reaches the sandbox.

    :param name: ``GITHUB_TOKEN``, ``BITBUCKET_TOKEN``, ``FORGE_DEPLOY_KEY``, or
        ``FORGE_KNOWN_HOSTS``.
    :param value: The secret.
    :param note: What the secrets table shows beside it.
    :returns: A redirect back to the page.
    """
    store = context().catalog.secrets(scope().project)
    try:
        store.set(
            name,
            value,
            by=actor(),
            kind=SecretKind.CREDENTIAL,
            expose_to_sandbox=False,
            note=note,
        )
    except (SecretStoreError, ValidationError, ValueError) as exc:
        flash(_first_line(exc), "error")
    else:
        flash(
            f"{name} is set for this project. Press Check access to prove it reaches the "
            "repository.",
            "ok",
        )
    return _back()


@bp.route("/forge/token", methods=["POST"])
@requires(Role.OWNER)
def save_forge_token() -> Response:
    """Set the repository token for this project alone.

    :returns: A redirect back to the page.
    """
    form = ForgeTokenForm()
    if not form.validate_on_submit():
        flash("paste the repository token.", "error")
        return _back()
    name = token_secret_name(scope().project.forge.kind)
    return _set_forge_secret(name, form.value.data or "", "repository token, set on the page")


@bp.route("/forge/key", methods=["POST"])
@requires(Role.OWNER)
def save_deploy_key() -> Response:
    """Set the SSH deploy key for this project alone.

    :returns: A redirect back to the page.
    """
    form = DeployKeyForm()
    if not form.validate_on_submit():
        flash("paste the private key.", "error")
        return _back()
    config = scope().project
    if config.forge.kind == "bitbucket" and bitbucket_cloud(config.forge.base_url):
        flash(
            "Bitbucket Cloud access keys cannot push, so a deploy key cannot carry a cycle. "
            "Set a repository access token instead.",
            "error",
        )
        return _back()
    return _set_forge_secret(
        "FORGE_DEPLOY_KEY", form.value.data or "", "deploy key, set on the page"
    )


@bp.route("/forge/hosts", methods=["POST"])
@requires(Role.OWNER)
def save_known_hosts() -> Response:
    """Set the SSH host keys of a self hosted forge for this project alone.

    :returns: A redirect back to the page.
    """
    form = KnownHostsForm()
    if not form.validate_on_submit():
        flash("paste the known_hosts lines.", "error")
        return _back()
    return _set_forge_secret(
        "FORGE_KNOWN_HOSTS", form.value.data or "", "ssh host keys, set on the page"
    )


@bp.route("/forge/check", methods=["POST"])
@requires(Role.ACTOR)
def check_forge() -> Response:
    """Prove the project's credentials reach the repository, and say what each one saw.

    Two probes, two sentences. git asks the remote for the default branch with the
    project's git credential. The forge API reads the repository with the project's token.
    A credential that cannot work at all is refused before either probe runs, with the
    sentence :class:`~sodbreak.forges.access.ForgeAccess` carries.

    :returns: A redirect back to the page.
    """
    form = ForgeCheckForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and try again.", "error")
        return _back()
    ctx = context()
    config = scope().project
    settings = ctx.catalog.settings_for(config)
    held = {secret.name for secret in ctx.catalog.secrets(config).names()}
    access = ForgeAccess.resolve(settings, held)
    for warning in access.warnings:
        flash(warning, "error")
    if access.warnings:
        return _back()
    try:
        sha = probe_git(settings)
    except (ForgeError, GitError) as exc:
        flash(f"git could not reach {access.clone_url}: {_first_line(exc)}", "error")
    else:
        flash(
            f"git reached {access.clone_url} with the {access.git_credential}. "
            f"{config.forge.default_branch} is at {sha[:12]}.",
            "ok",
        )
    if access.transport == "local":
        return _back()
    try:
        name = probe_api(settings)
    except ForgeError as exc:
        flash(
            f"the {config.forge.kind} API refused the {access.api_credential}: {_first_line(exc)}",
            "error",
        )
    else:
        flash(f"the {config.forge.kind} API reached {name} with the {access.api_credential}.", "ok")
    return _back()


@bp.route("/secrets/delete", methods=["POST"])
@requires(Role.OWNER)
def delete_secret() -> Response:
    """Remove one secret.

    :returns: A redirect back to the page.
    """
    form = SecretNameForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and try again.", "error")
        return _back()
    name = form.name.data or ""
    if context().catalog.secrets(scope().project).delete(name, by=actor()):
        flash(f"{name} is gone. The global credential applies, if one exists.", "ok")
    else:
        flash(f"no secret named {name} exists.", "error")
    return _back()
