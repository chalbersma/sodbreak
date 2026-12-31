"""The login, the callback, and the logout.

The login sends the browser to the OIDC provider. The callback takes the code the provider
sent back, exchanges it for verified claims through :class:`~sodbreak.auth.identity
.IdentityProvider`, creates or updates the user, opens a session, and sends the browser to
the page it first asked for. The logout closes the session record, so the cookie stops
working on every web replica at once.

Two values guard the round trip. The ``state`` ties the callback to the browser that started
the login, and the Flask session holds it. The ``nonce`` ties the id token to the same
attempt, and the provider checks it. A callback that carries a state the session does not
hold is refused before any exchange runs.

The page a person asked for travels as ``next``. :func:`~sodbreak.web.security.safe_next`
keeps it on this site, because a redirect target a person can edit is an open redirect.

With no provider configured the login page says so and offers nothing. ``make dev`` sets the
dev user instead, and the gate never sends that browser here.

:var STATE_KEY: The session key that holds the OIDC state.
:var NONCE_KEY: The session key that holds the OIDC nonce.
:var NEXT_KEY: The session key that holds where to go afterwards.
"""

from __future__ import annotations

import secrets

from flask import Blueprint, flash, redirect, render_template, request, session, url_for
from werkzeug.wrappers import Response

from sodbreak.auth.identity import IdentityError
from sodbreak.auth.users import AuthError
from sodbreak.logging import get_logger
from sodbreak.web.context import context
from sodbreak.web.forms import LogoutForm
from sodbreak.web.security import (
    current_principal,
    login_session,
    logout_session,
    public,
    requires_login,
    safe_next,
)

__all__ = ["NEXT_KEY", "NONCE_KEY", "STATE_KEY", "bp"]

LOGGER = get_logger(__name__)

#: The session key that holds the OIDC state.
STATE_KEY = "oidc_state"

#: The session key that holds the OIDC nonce.
NONCE_KEY = "oidc_nonce"

#: The session key that holds where to go afterwards.
NEXT_KEY = "oidc_next"

#: How many random bytes the state and the nonce each hold.
_TOKEN_BYTES = 24

bp = Blueprint("auth", __name__, url_prefix="/auth")


@bp.route("/login")
@public
def login() -> Response | str:
    """Start a login, or say why none can start.

    A signed in person goes straight to where they were headed. With no provider the page
    renders a sentence rather than a button that cannot work. Otherwise the browser leaves
    for the provider.

    :returns: A redirect, or the page.
    """
    wanted = safe_next(request.args.get("next"))
    if current_principal() is not None:
        return redirect(wanted)
    ctx = context()
    if ctx.identity is None:
        return render_template("auth/login.html", configured=False, error=None)
    state = secrets.token_urlsafe(_TOKEN_BYTES)
    nonce = secrets.token_urlsafe(_TOKEN_BYTES)
    session[STATE_KEY] = state
    session[NONCE_KEY] = nonce
    session[NEXT_KEY] = wanted
    try:
        location = ctx.identity.authorize_url(
            state=state, nonce=nonce, redirect_uri=url_for("auth.callback", _external=True)
        )
    except IdentityError as exc:
        LOGGER.warning("the login could not start", extra={"reason": str(exc)})
        return render_template("auth/login.html", configured=True, error=str(exc)), 503
    return redirect(location)


@bp.route("/callback")
@public
def callback() -> Response | str:
    """Finish a login.

    :returns: A redirect to the page the login started from, or the login page with the
        refusal.
    """
    ctx = context()
    held_state = session.pop(STATE_KEY, None)
    nonce = session.pop(NONCE_KEY, None)
    wanted = safe_next(session.pop(NEXT_KEY, None))
    if ctx.identity is None:
        return render_template("auth/login.html", configured=False, error=None), 403
    if request.args.get("error"):
        reason = request.args.get("error_description") or request.args["error"]
        LOGGER.warning("the provider refused the login", extra={"reason": reason})
        return render_template("auth/login.html", configured=True, error=reason), 403
    code = request.args.get("code", "")
    state = request.args.get("state", "")
    if not code or not state or not held_state or not nonce or state != held_state:
        return _refuse("this login did not start in this browser. Start it again")
    try:
        claims = ctx.identity.exchange(
            code=code, redirect_uri=url_for("auth.callback", _external=True), nonce=nonce
        )
        user = ctx.users.upsert_on_login(claims, admins=ctx.settings.auth.admins)
    except (IdentityError, AuthError) as exc:
        return _refuse(str(exc))
    opened = ctx.sessions.open(user.id, user_agent=request.user_agent.string)
    login_session(user.id, opened.id)
    LOGGER.info("a person signed in", extra={"user": user.id})
    return redirect(wanted)


@bp.route("/logout", methods=["POST"])
@requires_login
def logout() -> Response:
    """End the session.

    The record goes first and the cookie second, so a cookie that survives in another tab
    authenticates nothing.

    :returns: A redirect to the login page.
    """
    form = LogoutForm()
    if not form.validate_on_submit():
        flash("that form is stale. Reload the page and try again.", "error")
        return redirect(url_for("dashboard.index"))
    held = logout_session()
    if held is not None:
        context().sessions.close(*held)
    flash("you are signed out.", "ok")
    return redirect(url_for("auth.login"))


def _refuse(reason: str) -> tuple[str, int]:
    """Render the login page with one refusal.

    :param reason: What went wrong, in one sentence.
    :returns: The page and a 403.
    """
    LOGGER.warning("a login was refused", extra={"reason": reason})
    return render_template("auth/login.html", configured=True, error=reason), 403
