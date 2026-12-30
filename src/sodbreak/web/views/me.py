"""The profile page: who you are, where you are signed in, and your API tokens.

A token is shown once. :meth:`~sodbreak.auth.users.UserDirectory.mint_token` returns the JWT
and stores only its id, so the page renders the token on the response to the mint and never
again. The page says so beside it.

Every write here is a form post with a CSRF token, like every other page write.
"""

from __future__ import annotations

import datetime as dt

from flask import Blueprint, flash, redirect, render_template, url_for
from werkzeug.wrappers import Response

from sodbreak.auth.users import AuthError
from sodbreak.web.context import context
from sodbreak.web.forms import CloseSessionsForm, RevokeTokenForm, TokenForm
from sodbreak.web.security import actor, current_principal, logout_session, requires_login

__all__ = ["bp"]

bp = Blueprint("me", __name__, url_prefix="/me")


def _page(form: TokenForm | None = None, *, minted: str | None = None) -> str:
    """Render the profile page.

    :param form: The token form to render, with any errors. ``None`` renders a fresh one.
    :param minted: A token minted on this request, shown once.
    :returns: The page.
    """
    ctx = context()
    principal = current_principal()
    assert principal is not None  # The rule admits a signed in user alone.
    now = dt.datetime.now(tz=dt.UTC)
    return render_template(
        "me/index.html",
        principal=principal,
        roles=sorted(principal.roles.items()),
        sessions=ctx.sessions.live(principal.id, now=now),
        tokens=ctx.users.tokens(principal.id),
        token_form=form or TokenForm(),
        revoke_form=RevokeTokenForm(),
        close_form=CloseSessionsForm(),
        max_days=ctx.settings.auth.token_max_days,
        tokens_enabled=ctx.settings.token_signing_key() is not None,
        minted=minted,
        now=now,
    )


@bp.route("/")
@requires_login
def index() -> str:
    """Render the profile page.

    :returns: The page.
    """
    return _page()


@bp.route("/tokens", methods=["POST"])
@requires_login
def mint() -> str | Response:
    """Mint one API token and show it once.

    The response renders the page rather than redirecting, because the token exists in this
    response alone. A redirect would lose it.

    :returns: The page with the token, or a redirect when nothing was minted.
    """
    ctx = context()
    form = TokenForm()
    if not form.validate_on_submit():
        flash("that token request did not arrive whole. Check the name and the days.", "error")
        return _page(form)
    key = ctx.settings.token_signing_key()
    if key is None:
        flash("this deployment set no signing key, so it mints no API token.", "error")
        return redirect(url_for("me.index"))
    days = min(int(form.days.data or 1), ctx.settings.auth.token_max_days)
    try:
        _, encoded = ctx.users.mint_token(
            actor(), form.name.data or "", key=key, lifetime=dt.timedelta(days=days)
        )
    except AuthError as exc:
        flash(str(exc), "error")
        return redirect(url_for("me.index"))
    flash(f"the token is minted and works for {days} days. Copy it now.", "ok")
    return _page(minted=encoded)


@bp.route("/tokens/<jti>/revoke", methods=["POST"])
@requires_login
def revoke(jti: str) -> Response:
    """Revoke one of your own tokens.

    The path names the token and the principal names the user, so nobody revokes another
    person's token here.

    :param jti: The token id.
    :returns: A redirect back to the profile.
    """
    form = RevokeTokenForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and try again.", "error")
        return redirect(url_for("me.index"))
    if context().users.revoke_token(actor(), jti):
        flash("the token is revoked.", "ok")
    else:
        flash("that token is already revoked, or it is not yours.", "error")
    return redirect(url_for("me.index"))


@bp.route("/sessions/close-all", methods=["POST"])
@requires_login
def close_all() -> Response:
    """Close every session you hold, this one included.

    :returns: A redirect to the login page.
    """
    form = CloseSessionsForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and try again.", "error")
        return redirect(url_for("me.index"))
    closed = context().sessions.close_all(actor())
    logout_session()
    flash(f"{closed} sessions are closed. Sign in again to continue.", "ok")
    return redirect(url_for("auth.login"))
