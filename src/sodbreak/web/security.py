"""The gate every request passes, and the rule every route declares.

Authorization here is deny by default. Every route declares what it needs with one of four
decorators, and a route that declares nothing answers 403. So a forgotten decorator is a
refusal rather than a hole, which is the structural fix the ``owasp-a01-access-control`` and
``api-authn-authz`` targets ask for.

:func:`requires` names the project role a route needs, and may name a different role per HTTP
method, so one ``MethodView`` can read as a watcher and write as an actor.
:func:`requires_admin` names the platform flag. :func:`requires_login` admits any signed in
user, for a page that belongs to no project. :func:`public` admits everyone, and
:data:`PUBLIC_ENDPOINTS` lists the two endpoints Flask and flask-smorest register that this
module cannot decorate. The security test walks the URL map and asserts that every endpoint is
one or the other.

**A page proves itself with a session cookie. An API path proves itself with a bearer
token.** A cookie on an API path is ignored, and a bearer on a page is ignored. That one rule
is what makes the CSRF exemption on the API correct: a browser attaches a cookie on its own
and never a bearer header, so a cross site form post reaches an API route as nobody.

The dev user is the one exception to both. ``auth.dev_user`` signs every request in as that
admin, so ``make dev`` and the test suite need no provider. ``auth.issuer`` and the dev user
refuse to coexist, so a deployment cannot carry the door.

:var RULE_ATTRIBUTE: Where a decorator leaves the rule on a view function.
:var PUBLIC_ENDPOINTS: The endpoints that need no rule, because this module cannot decorate them.
:var SESSION_USER: The session key that holds the user id.
:var SESSION_ID: The session key that holds the session id.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import urlsplit

from flask import abort, current_app, g, jsonify, redirect, request, session, url_for
from werkzeug.wrappers import Response

from sodbreak.logging import get_logger
from sodbreak.models.auth import Principal, Role
from sodbreak.storage.base import StorageError
from sodbreak.web.context import context

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Callable

    from flask import Flask

    from sodbreak.models.project import ProjectConfig

__all__ = [
    "PUBLIC_ENDPOINTS",
    "RULE_ATTRIBUTE",
    "SESSION_ID",
    "SESSION_USER",
    "Rule",
    "actor",
    "current_principal",
    "install_gate",
    "is_api_request",
    "login_session",
    "logout_session",
    "public",
    "requires",
    "requires_admin",
    "requires_login",
    "rule_for",
    "safe_next",
]

LOGGER = get_logger(__name__)

#: Where a decorator leaves the rule on a view function. The gate reads it back from
#: ``app.view_functions``.
RULE_ATTRIBUTE = "sodbreak_rule"

#: The endpoints that need no rule, because this module cannot decorate them. Flask registers
#: ``static`` and flask-smorest registers the OpenAPI document. Both are reads of a file that
#: ships in the wheel, and neither touches the store.
PUBLIC_ENDPOINTS: tuple[str, ...] = ("static", "api-docs.openapi_json")

#: The session key that holds the user id.
SESSION_USER = "uid"

#: The session key that holds the session id.
SESSION_ID = "sid"

#: The authentication scheme the API accepts.
_BEARER = "Bearer"

View = TypeVar("View", bound="Callable[..., Any]")


@dataclass(frozen=True, slots=True)
class Rule:
    """What one route requires.

    Exactly one of the four shapes applies. A project role, which may differ per method. The
    platform admin flag. A login and nothing more. Or nothing at all.

    :ivar role: The project role every method needs, unless :attr:`methods` names one.
    :ivar methods: A method name mapped to the role that method needs instead.
    :ivar admin: The route needs the platform admin flag.
    :ivar login: The route needs a signed in user and no particular role.
    :ivar public: The route admits everyone.
    """

    role: Role | None = None
    methods: tuple[tuple[str, Role], ...] = ()
    admin: bool = False
    login: bool = False
    public: bool = False

    def role_for(self, method: str) -> Role | None:
        """Return the project role one HTTP method needs.

        :param method: The HTTP method, in any case.
        :returns: The role, or ``None`` when the rule is not a project rule.
        """
        wanted = method.upper()
        for name, role in self.methods:
            if name == wanted:
                return role
        return self.role

    def describe(self) -> str:
        """Render the rule in one word or two, for a log line and the security test.

        :returns: The description.
        """
        if self.public:
            return "public"
        if self.admin:
            return "admin"
        if self.login:
            return "login"
        parts = [str(self.role)] if self.role is not None else []
        parts += [f"{method}={role}" for method, role in self.methods]
        return " ".join(parts) or "none"


def _mark(rule: Rule) -> Callable[[View], View]:
    """Build a decorator that leaves one rule on a view.

    The decorator returns the view unchanged. Flask's ``as_view`` applies a ``MethodView``'s
    ``decorators`` to the view function it builds, so the attribute lands on the function
    ``app.view_functions`` holds either way.

    :param rule: The rule to leave.
    :returns: The decorator.
    """

    def decorator(view: View) -> View:
        setattr(view, RULE_ATTRIBUTE, rule)
        return view

    return decorator


def requires(role: Role, **methods: Role) -> Callable[[View], View]:
    """Require a project role, with an optional different role per HTTP method.

    ``requires(Role.WATCHER, POST=Role.ACTOR)`` reads as a watcher and writes as an actor,
    which is what a ``MethodView`` with a ``get`` and a ``post`` wants.

    :param role: The role every method needs by default.
    :param methods: A method name, such as ``POST``, mapped to the role it needs instead.
    :returns: The decorator.
    """
    overrides = tuple((name.upper(), wanted) for name, wanted in sorted(methods.items()))
    return _mark(Rule(role=role, methods=overrides))


def requires_admin[Decorated: Callable[..., Any]](view: Decorated) -> Decorated:
    """Require the platform admin flag.

    :param view: The view function or ``MethodView`` view.
    :returns: The same view.
    """
    return _mark(Rule(admin=True))(view)


def requires_login[Decorated: Callable[..., Any]](view: Decorated) -> Decorated:
    """Require a signed in user and no particular role.

    :param view: The view function or ``MethodView`` view.
    :returns: The same view.
    """
    return _mark(Rule(login=True))(view)


def public[Decorated: Callable[..., Any]](view: Decorated) -> Decorated:
    """Admit everyone.

    :param view: The view function or ``MethodView`` view.
    :returns: The same view.
    """
    return _mark(Rule(public=True))(view)


def rule_for(app: Flask, endpoint: str) -> Rule | None:
    """Return the rule one endpoint declared.

    :param app: The application.
    :param endpoint: The Flask endpoint name.
    :returns: The rule, or ``None`` when the endpoint declared none.
    """
    if endpoint in PUBLIC_ENDPOINTS:
        return Rule(public=True)
    view = app.view_functions.get(endpoint)
    found = getattr(view, RULE_ATTRIBUTE, None)
    return found if isinstance(found, Rule) else None


def install_gate(app: Flask) -> None:
    """Register the gate on one application.

    Call this after :class:`flask_wtf.CSRFProtect`, so a stale form is refused before the gate
    runs and a person reads the reload message rather than a refusal.

    :param app: The application.
    """
    app.before_request(_gate)


def is_api_request() -> bool:
    """Report whether the current request is for the API rather than a page.

    :returns: True under the configured API prefix.
    """
    prefix = context().settings.web.api_prefix.rstrip("/")
    return request.path == prefix or request.path.startswith(f"{prefix}/")


def current_principal() -> Principal | None:
    """Return who the current request is, once the gate has run.

    :returns: The principal, or ``None`` for an anonymous request.
    """
    found = g.get("principal")
    return found if isinstance(found, Principal) else None


def actor() -> str:
    """Return the id every write records as the actor.

    :raises RuntimeError: The gate admitted nobody, which a declared rule never allows on a
        write route.
    :returns: The user id.
    """
    principal = current_principal()
    if principal is None:
        raise RuntimeError("no principal on this request. The route declared no rule")
    return principal.id


def login_session(user_id: str, session_id: str) -> None:
    """Start the browser session a login opened.

    The Flask session is cleared first, so nothing a browser held before the login survives
    it. That includes the OIDC state and nonce, which have done their job.

    :param user_id: The user id.
    :param session_id: The session id the store holds.
    """
    session.clear()
    session[SESSION_USER] = user_id
    session[SESSION_ID] = session_id
    session.permanent = True


def logout_session() -> tuple[str, str] | None:
    """End the browser session and return what it held.

    :returns: The user id and the session id the cookie carried, or ``None``.
    """
    user_id = session.get(SESSION_USER)
    session_id = session.get(SESSION_ID)
    session.clear()
    if isinstance(user_id, str) and isinstance(session_id, str):
        return user_id, session_id
    return None


def safe_next(value: str | None) -> str:
    """Return a path the login may send a browser back to.

    Only a relative path on this site passes. A scheme, a host, or a protocol relative ``//``
    is an open redirect, which the ``owasp-a01-access-control`` target scores.

    :param value: The ``next`` value a form or a query carried.
    :returns: The path, or ``/`` when the value is unsafe or absent.
    """
    if not value:
        return "/"
    parts = urlsplit(value)
    if parts.scheme or parts.netloc or not value.startswith("/") or value.startswith("//"):
        return "/"
    return value


def _gate() -> Response | None:
    """Resolve the principal and apply the route's rule.

    :returns: A response that ends the request, or ``None`` to let the view run.
    """
    g.principal = None
    g.project = None
    endpoint = request.endpoint
    if endpoint is None:
        return None
    rule = rule_for(current_app, endpoint)
    if rule is None:
        LOGGER.error(
            "a route declared no authorization rule, so the gate refused it",
            extra={"endpoint": endpoint, "path": request.path},
        )
        abort(403)
    try:
        principal = _resolve()
    except StorageError as exc:
        # A store that does not answer makes every request anonymous rather than a 500. The
        # health endpoint and the login page still answer, which is what says why.
        LOGGER.warning("the principal could not be resolved", extra={"reason": str(exc)})
        principal = None
    g.principal = principal
    if rule.public:
        return None
    if principal is None:
        return _refuse_anonymous()
    if rule.admin:
        if not principal.is_admin:
            abort(403)
        return None
    if rule.login:
        return None
    required = rule.role_for(request.method)
    if required is None:
        return None
    g.project = _project_for(principal, required)
    return None


def _resolve() -> Principal | None:
    """Build the principal from what the request carried.

    :returns: The principal, or ``None``.
    """
    resolver = context().resolver
    dev = resolver.dev()
    if dev is not None:
        return dev
    if is_api_request():
        header = request.headers.get("Authorization", "")
        scheme, _, token = header.partition(" ")
        if scheme.lower() != _BEARER.lower() or not token.strip():
            return None
        return resolver.from_bearer(token.strip())
    user_id = session.get(SESSION_USER)
    session_id = session.get(SESSION_ID)
    if not isinstance(user_id, str) or not isinstance(session_id, str):
        return None
    return resolver.from_session(user_id, session_id)


def _refuse_anonymous() -> Response:
    """Answer a request that proved nothing.

    An API path answers 401 with the scheme it accepts. A page redirects to the login, with
    the path to come back to.

    :returns: The response.
    """
    if is_api_request():
        response = jsonify(
            code=401,
            status="Unauthorized",
            message="this endpoint needs a bearer token",
        )
        response.status_code = 401
        response.headers["WWW-Authenticate"] = _BEARER
        return response
    wanted = request.full_path.rstrip("?") if request.method == "GET" else request.path
    return redirect(url_for("auth.login", next=safe_next(wanted)))


def _project_for(principal: Principal, required: Role) -> ProjectConfig | None:
    """Load the project the request names and check the principal against it.

    A request names its project in the path, as ``project_id``. A route with no such value
    belongs to the one project the settings describe, which is every route today.

    A store that does not answer cannot say whether the project exists. An admin gets
    through with no project, because the pages an admin reads in that state are the ones
    that say the store is down. Everyone else reads a 503.

    :param principal: Who the request is.
    :param required: The role the route needs.
    :returns: The project, or ``None`` when the store could not be read by an admin.
    """
    ctx = context()
    # A project blueprint's URL preprocessor pops the id out of the view arguments and onto
    # ``g`` before this hook runs. A platform route that names a project keeps it in the view
    # arguments. A route naming neither belongs to the configured project.
    project_id = (
        g.get("project_id")
        or (request.view_args or {}).get("project_id")
        or ctx.settings.project.id
    )
    g.project_id = project_id
    try:
        config = ctx.catalog.get(project_id)
    except StorageError as exc:
        LOGGER.warning("the project could not be read", extra={"reason": str(exc)})
        if principal.is_admin:
            return None
        abort(503)
    if config is None or (not config.enabled and not principal.is_admin):
        abort(404)
    if not principal.can(project_id, required):
        abort(403)
    return config
