"""The application factory.

:func:`create_app` builds one Flask application. ``sodbreak serve`` calls it with the
resolved settings, gunicorn reaches it through :mod:`sodbreak.web.wsgi`, and a test calls
it with in-memory stores. One factory covers all three, so no code path is exercised in
production alone.

The factory takes the stores as arguments rather than building them from the settings
alone. That is what lets a test pass the memory implementation without patching a factory
function, and it keeps boto3 out of the import path of every web test. It takes the identity
provider the same way, so a test logs in through a fake and no test reaches a provider.

:class:`~sodbreak.web.context.WebContext` holds what the handlers need, and
:func:`~sodbreak.web.context.context` reads it back.

Every request passes :func:`sodbreak.web.security.install_gate`. A route declares what it
needs, and a route that declares nothing is refused. See that module for the rules.

:var SECRET_KEY_LENGTH: How many bytes a generated session key holds.
"""

from __future__ import annotations

import datetime as dt
import json
import secrets
from typing import TYPE_CHECKING, Any

from flask import Flask, render_template, request
from flask_smorest import Api
from flask_wtf import CSRFProtect
from flask_wtf.csrf import CSRFError

from sodbreak.auth.identity import OidcProvider
from sodbreak.auth.principal import PrincipalResolver
from sodbreak.auth.sessions import SessionStore
from sodbreak.auth.tokens import DiscoveryKeySource, ExternalVerifier
from sodbreak.auth.users import UserDirectory
from sodbreak.config import load_settings
from sodbreak.logging import get_logger
from sodbreak.projects.catalog import ProjectCatalog, ProjectError
from sodbreak.storage import StorageError, blob_store, record_store
from sodbreak.targets.registry import load_registry
from sodbreak.web.api import register_api
from sodbreak.web.context import EXTENSION_KEY, WebContext
from sodbreak.web.reader import StoreReader
from sodbreak.web.security import install_gate
from sodbreak.web.views import register_views

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.auth.identity import IdentityProvider
    from sodbreak.config import Settings
    from sodbreak.storage import BlobStore, RecordStore
    from sodbreak.targets.registry import TargetRegistry

__all__ = ["SECRET_KEY_LENGTH", "create_app", "pretty_json"]

LOGGER = get_logger(__name__)

#: How many bytes a generated session key holds.
SECRET_KEY_LENGTH = 32

#: The HTTP status codes that get a rendered page rather than the Flask default. The two
#: refusals and the 503 are here because flask-smorest's own handler would turn a page
#: refusal into JSON.
_ERROR_CODES = (401, 403, 404, 500, 503)


def create_app(
    settings: Settings | None = None,
    *,
    records: RecordStore | None = None,
    blobs: BlobStore | None = None,
    registry: TargetRegistry | None = None,
    config_file: str | None = None,
    identity: IdentityProvider | None = None,
) -> Flask:
    """Build the application.

    :param settings: The resolved settings. ``None`` loads them.
    :param records: The record store. ``None`` builds the configured one.
    :param blobs: The blob store. ``None`` builds the configured one.
    :param registry: The target library. ``None`` loads the shipped one.
    :param config_file: A TOML file to load settings from. Ignored when ``settings`` holds
        a value.
    :param identity: The OIDC provider the login uses. ``None`` builds one from ``auth`` when
        an issuer is configured, and otherwise leaves the login off.
    :returns: The configured application.
    """
    resolved = settings if settings is not None else load_settings(config_file=config_file)
    app = Flask(__name__)
    _configure(app, resolved)

    store = records if records is not None else record_store(resolved)
    bucket = blobs if blobs is not None else blob_store(resolved)
    library = registry if registry is not None else load_registry()
    catalog = ProjectCatalog(records=store, settings=resolved, library=library)
    _seed(catalog)
    users = UserDirectory(records=store)
    sessions = SessionStore(records=store, lifetime=dt.timedelta(hours=resolved.auth.session_hours))
    verifier = None
    if resolved.auth.issuers:
        verifier = ExternalVerifier(issuers=resolved.auth.issuers, key_source=DiscoveryKeySource())
    resolver = PrincipalResolver(
        users=users,
        sessions=sessions,
        catalog=catalog,
        token_key=resolved.token_signing_key(),
        verifier=verifier,
        dev_user=resolved.auth.dev_user,
    )
    app.extensions[EXTENSION_KEY] = WebContext(
        settings=resolved,
        records=store,
        blobs=bucket,
        reader=StoreReader.from_settings(resolved, records=store, blobs=bucket),
        registry=library,
        catalog=catalog,
        users=users,
        sessions=sessions,
        resolver=resolver,
        identity=identity if identity is not None else _identity(resolved),
    )

    csrf = CSRFProtect(app)
    api = Api(app)
    register_api(api, prefix=resolved.web.api_prefix, csrf=csrf)
    register_views(app)
    install_gate(app)
    _register_error_pages(app, api, resolved.web.api_prefix)
    login = "provider" if resolved.auth.enabled else "dev" if resolved.auth.dev_user else "off"
    LOGGER.info(
        "built the web application",
        extra={
            "project": resolved.project.id,
            "api_prefix": resolved.web.api_prefix,
            "login": login,
        },
    )
    return app


def _seed(catalog: ProjectCatalog) -> None:
    """Write the first project from the settings, when the store holds none.

    A store that does not answer is not a reason to refuse to start. The health endpoint has
    to report it, and every page renders its error state. So a failed seed logs and moves on.

    :param catalog: The catalog over the record store.
    """
    try:
        catalog.seed_from_settings(by="web")
    except (StorageError, ProjectError) as exc:
        LOGGER.warning("the first project could not be seeded", extra={"reason": str(exc)})
    except Exception as exc:
        # A missing AWS credential surfaces as a botocore error, not as a StorageError, and
        # `sodbreak serve --check` builds the application with no store at all. The seed is a
        # convenience, so nothing it raises may stop the build.
        LOGGER.warning("the first project could not be seeded", extra={"reason": repr(exc)})


def _identity(settings: Settings) -> IdentityProvider | None:
    """Build the OIDC provider the settings name, or none.

    :param settings: The resolved settings.
    :returns: The provider, or ``None`` when no issuer and client id are configured.
    """
    auth = settings.auth
    if not auth.enabled:
        return None
    secret = settings.oidc_client_secret
    return OidcProvider(
        issuer=auth.issuer,
        client_id=auth.client_id,
        client_secret=secret.get_secret_value() if secret is not None else "",
        scopes=tuple(auth.scopes),
    )


def _configure(app: Flask, settings: Settings) -> None:
    """Apply the settings to the Flask configuration.

    flask-smorest reads its options from ``app.config`` rather than from a constructor
    argument, so this runs before :class:`flask_smorest.Api` sees the application.

    The session cookie is HTTP only and same site by default. ``Secure`` follows
    ``web.secure_cookies``, which derives from whether a real login is configured, because a
    secure cookie over plain HTTP never reaches the server and every form then fails.

    :param app: The application.
    :param settings: The resolved settings.
    """
    app.config.update(
        SECRET_KEY=_secret_key(settings),
        PERMANENT_SESSION_LIFETIME=dt.timedelta(hours=settings.auth.session_hours),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=settings.web.cookies_are_secure(settings.auth.enabled),
        API_TITLE=settings.web.api_title,
        API_VERSION=settings.web.api_version,
        OPENAPI_VERSION=settings.web.openapi_version,
        OPENAPI_URL_PREFIX=settings.web.api_prefix,
        OPENAPI_JSON_PATH="openapi.json",
        API_SPEC_OPTIONS={
            "info": {
                "description": (
                    "Read what the sodbreak loop recorded, and make the few writes a person "
                    "makes. Every endpoint except /health, /status, and this document needs "
                    "an Authorization: Bearer header carrying either a token sodbreak minted "
                    "on the profile page or a token a configured external issuer signed. A "
                    "read needs the watcher role on the project, and a write needs the actor "
                    "role."
                )
            }
        },
    )
    app.debug = settings.web.debug
    app.jinja_env.globals["project_id"] = settings.project.id
    app.jinja_env.globals["api_prefix"] = settings.web.api_prefix
    app.jinja_env.globals["htmx_url"] = settings.web.htmx_url
    app.jinja_env.globals["htmx_integrity"] = settings.web.htmx_integrity
    app.jinja_env.filters["pretty_json"] = pretty_json


def pretty_json(value: Any) -> str:
    """Render one value as indented JSON for a person to read.

    Flask ships a ``tojson`` filter, and it is the wrong tool here. That filter escapes
    ``<``, ``>``, ``&``, and ``'`` so the result is safe inside a ``<script>`` element. A
    transcript holds shell commands, so ``tojson`` renders ``cd src && pytest`` as a run of
    escape sequences. This filter escapes nothing, and Jinja escapes the result as ordinary
    text instead.

    ``default=str`` turns a value JSON cannot hold into text. A circular reference still
    raises, so the fallback returns ``repr``. A transcript line arrived as JSON, so neither
    path is reachable through the reader. Both beat a 500 on a page whose whole job is to
    show what went wrong.

    :param value: Whatever the payload holds.
    :returns: The indented JSON, or the ``repr`` when the value is not serializable.
    """
    try:
        return json.dumps(value, indent=2, sort_keys=True, default=str)
    except TypeError, ValueError:  # pragma: no cover - a transcript line arrived as JSON
        return repr(value)


def _secret_key(settings: Settings) -> str:
    """Return the session key, or generate one.

    A generated key logs a warning rather than raising. A developer who runs
    ``sodbreak serve`` against a scratch store wants a dashboard, not a configuration
    error. One process generates one key, so ``sodbreak serve`` works.

    Two processes generate two keys, and that breaks every form. Worker A renders the page
    and signs the session cookie. Worker B receives the post and cannot read that cookie, so
    flask-wtf reports ``The CSRF session token is missing`` and answers 400. The outcome
    looks random, because the failure follows whichever worker answers. The image passes
    ``--preload`` to gunicorn for this reason. The master then builds the application once
    and forks, so every worker inherits one key.

    An empty value counts as absent. A blank ``SODBREAK_WEB_SECRET_KEY`` reaches here as an
    empty ``SecretStr`` rather than as ``None``, and Flask reads an empty key as no key at
    all. Every page carrying a form then answers 500 with ``The session is unavailable
    because no secret key was set``, which names the wrong cause. A shell that exports the
    variable blank is ordinary, and ``${SODBREAK_WEB_SECRET_KEY:-}`` in a compose file
    always does it.

    :param settings: The resolved settings.
    :returns: The key.
    """
    configured = settings.web_secret_key
    if configured is not None and configured.get_secret_value():
        return configured.get_secret_value()
    LOGGER.warning(
        "no web secret key is configured, so this process generated one. A session and an "
        "open form will not survive a restart, and a second process that generates its own "
        "key answers 400 on every form. Set SODBREAK_WEB_SECRET_KEY to fix both"
    )
    return secrets.token_urlsafe(SECRET_KEY_LENGTH)


def _register_error_pages(app: Flask, api: Api, prefix: str) -> None:
    """Render an error page rather than the Flask default.

    An API path keeps the JSON body instead. flask-smorest registers one handler for every
    :class:`werkzeug.exceptions.HTTPException`, and a handler registered for one status code
    beats it. So a handler added here would turn the API's own 404 into an HTML page, and an
    API client would read a stylesheet link rather than a message.

    :class:`flask_wtf.csrf.CSRFError` gets the same handler, registered by class rather than
    by code. flask-wtf rejects a stale form in a before-request hook, so the view never runs
    and the view's own ``validate_on_submit`` branch never reports it. Without this the
    person pressing a button reads a bare ``400 Bad Request`` from werkzeug, which names no
    cause and offers no way forward. A plain 400 keeps the werkzeug page, because a 400 from
    anywhere else is a malformed request rather than a stale form.

    :param app: The application.
    :param api: The flask-smorest API, whose handler builds the JSON body.
    :param prefix: The URL prefix the API sits under.
    """

    def render_error(error: Any) -> Any:
        """Render one error, as a page or as JSON.

        :param error: The raised error.
        :returns: The JSON body for an API path, otherwise the page and the status code.
        """
        if request.path.startswith(prefix):
            return api.handle_http_exception(error)
        code = getattr(error, "code", 500)
        return render_template("error.html", code=code, error=error), code

    for code in _ERROR_CODES:
        app.register_error_handler(code, render_error)
    app.register_error_handler(CSRFError, render_error)
