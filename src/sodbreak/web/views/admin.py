"""The platform admin writes: a new project, and the users.

Every route here needs the platform admin flag. An admin creates a project and names its
first owner, and from then on the owner configures it from the project's own settings page.
An admin also manages the users: creates one ahead of their first login, grants or revokes
the admin flag, disables an account, and resets a pinned OIDC subject.

The user forms post from the platform settings page and land back there.
"""

from __future__ import annotations

import csv
import io
from typing import Any

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from pydantic import ValidationError
from werkzeug.wrappers import Response

from sodbreak.auth.users import AuthError
from sodbreak.models.auth import Role, UserKind, normalize_user_id
from sodbreak.models.project import ProjectConfig
from sodbreak.models.spend import SPEND_KINDS
from sodbreak.projects.catalog import ProjectError
from sodbreak.web.context import context
from sodbreak.web.forms import EnsureUserForm, NewProjectForm, UserIdForm
from sodbreak.web.scope import scope_for
from sodbreak.web.security import actor, requires_admin

__all__ = ["bp"]

bp = Blueprint("admin", __name__, url_prefix="/admin")


@bp.route("/projects/new", methods=["GET", "POST"])
@requires_admin
def new_project() -> str | Response:
    """Create one project.

    The first owner is the address the form names, or the admin who presses the button. A
    user record is written for a named owner who has never logged in, so the ACL names a
    person the directory knows.

    :returns: The form, or a redirect to the new project's settings page.
    """
    form = NewProjectForm()
    if not form.validate_on_submit():
        return render_template("admin/new_project.html", form=form)
    ctx = context()
    owner = (form.owner.data or "").strip() or actor()
    try:
        owner_id = normalize_user_id(owner)
        config = ProjectConfig(
            id=(form.project_id.data or "").strip(),
            name=(form.name.data or "").strip(),
            acl={owner_id: Role.OWNER},
        )
    except (ValueError, ValidationError) as exc:
        flash(_first_line(exc), "error")
        return render_template("admin/new_project.html", form=form), 400
    try:
        ctx.users.ensure(owner_id, by=actor())
        created = ctx.catalog.create(config, by=actor())
    except (AuthError, ProjectError) as exc:
        flash(str(exc), "error")
        return render_template("admin/new_project.html", form=form), 400
    flash(
        f"{created.title()} exists. {owner_id} owns it. Set its Jira site and repository next.",
        "ok",
    )
    return redirect(url_for("project_settings.index", project_id=created.id))


@bp.route("/projects/<project_id>/spend/")
@requires_admin
def project_spend() -> str | Response:
    """Show what one project spent, one row per UTC day, with a chart and a CSV.

    The window is ``?days=N`` and defaults to 90. ``?format=csv`` answers the same rows as a
    file a billing job can read, with one header line and no rounding. The chart is inline
    SVG the template draws from the rows, so the page needs no script.

    The project id arrives on ``g`` rather than as an argument, because the application's
    URL preprocessor pulls every ``project_id`` out of the view arguments, for the project
    blueprints' sake, and this route shares the application.

    :returns: The page, or the CSV.
    """
    project_id = str(g.get("project_id") or "")
    config = context().catalog.get(project_id)
    if config is None:
        abort(404)
    try:
        days = max(1, min(int(request.args.get("days", 90)), 3660))
    except ValueError:
        days = 90
    rows = scope_for(config).reader.spend(days)
    if request.args.get("format") == "csv":
        return _spend_csv(config, rows)
    total_usd = sum(row.usd for row in rows)
    peak = max((row.usd for row in rows), default=0.0)
    return render_template(
        "admin/spend.html",
        project=config,
        rows=list(reversed(rows)),
        chart=rows,
        days=days,
        kinds=SPEND_KINDS,
        total_usd=total_usd,
        total_tokens=sum(row.total_tokens() for row in rows),
        total_runs=sum(row.total_runs() for row in rows),
        peak=peak,
    )


def _spend_csv(config: ProjectConfig, rows: list[Any]) -> Response:
    """Render the days as CSV for a billing job.

    :param config: The project.
    :param rows: The days, oldest first.
    :returns: The file.
    """
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(
        [
            "project_id",
            "day",
            "usd",
            "input_tokens",
            "output_tokens",
            "cached_tokens",
            "requests",
            "seconds",
            *SPEND_KINDS,
        ]
    )
    for row in rows:
        writer.writerow(
            [
                row.project_id,
                row.day,
                f"{row.usd:.6f}",
                row.input_tokens,
                row.output_tokens,
                row.cached_tokens,
                row.requests,
                f"{row.seconds:.1f}",
                *(row.runs.get(kind, 0) for kind in SPEND_KINDS),
            ]
        )
    response = Response(out.getvalue(), mimetype="text/csv")
    response.headers["Content-Disposition"] = f'attachment; filename="{config.id}-spend.csv"'
    return response


@bp.route("/users", methods=["POST"])
@requires_admin
def ensure_user() -> Response:
    """Create one user record ahead of their first login.

    :returns: A redirect to the platform settings page.
    """
    form = EnsureUserForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and try again.", "error")
        return redirect(url_for("settings.index"))
    wanted = (form.user_id.data or "").strip()
    kind = UserKind.SERVICE if wanted.casefold().startswith("svc:") else UserKind.HUMAN
    try:
        user = context().users.ensure(wanted, by=actor(), kind=kind)
    except AuthError as exc:
        flash(str(exc), "error")
    else:
        flash(f"{user.id} exists. Grant it a role on a project's settings page.", "ok")
    return redirect(url_for("settings.index"))


@bp.route("/users/admin", methods=["POST"])
@requires_admin
def toggle_admin() -> Response:
    """Grant or revoke the platform admin flag on one user.

    An admin cannot remove their own flag here. The last admin would otherwise lock the
    platform, and the command line is the place for a change that deliberate.

    :returns: A redirect to the platform settings page.
    """
    form = UserIdForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and try again.", "error")
        return redirect(url_for("settings.index"))
    users = context().users
    try:
        user = users.require(form.user_id.data or "")
        if user.id == actor():
            flash(
                "you cannot change your own admin flag here. Use sodbreak user from a shell.",
                "error",
            )
            return redirect(url_for("settings.index"))
        changed = users.set_admin(user.id, not user.is_admin, by=actor())
    except AuthError as exc:
        flash(str(exc), "error")
    else:
        word = "is now a platform admin" if changed.is_admin else "is no longer a platform admin"
        flash(f"{changed.id} {word}.", "ok")
    return redirect(url_for("settings.index"))


@bp.route("/users/disabled", methods=["POST"])
@requires_admin
def toggle_disabled() -> Response:
    """Turn one account off or on.

    Disabling closes every session the account holds, so the change takes effect before the
    sessions would have expired.

    :returns: A redirect to the platform settings page.
    """
    form = UserIdForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and try again.", "error")
        return redirect(url_for("settings.index"))
    ctx = context()
    try:
        user = ctx.users.require(form.user_id.data or "")
        if user.id == actor():
            flash("you cannot disable your own account.", "error")
            return redirect(url_for("settings.index"))
        changed = ctx.users.set_disabled(user.id, not user.disabled, by=actor())
        if changed.disabled:
            ctx.sessions.close_all(changed.id)
    except AuthError as exc:
        flash(str(exc), "error")
    else:
        word = "is disabled and signed out everywhere" if changed.disabled else "may sign in again"
        flash(f"{changed.id} {word}.", "ok")
    return redirect(url_for("settings.index"))


@bp.route("/users/subject", methods=["POST"])
@requires_admin
def reset_subject() -> Response:
    """Forget one user's pinned OIDC subject, so their next login pins a new one.

    :returns: A redirect to the platform settings page.
    """
    form = UserIdForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and try again.", "error")
        return redirect(url_for("settings.index"))
    try:
        user = context().users.reset_subject(form.user_id.data or "", by=actor())
    except AuthError as exc:
        flash(str(exc), "error")
    else:
        flash(f"{user.id} pins a new identity on the next login.", "ok")
    return redirect(url_for("settings.index"))


def _first_line(exc: Exception) -> str:
    """Render a validation error as the one line a flash can hold.

    :param exc: The raised error.
    :returns: The first line of the message.
    """
    if isinstance(exc, ValidationError):
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first.get("loc", ())) or "the project"
        return f"{where}: {first.get('msg', 'is not valid')}"
    return str(exc).splitlines()[0]
