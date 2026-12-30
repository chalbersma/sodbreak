"""The JSON API.

flask-smorest builds the OpenAPI document from the marshmallow schemas the blueprints
declare. So a documented API costs no separate specification file, and a schema change
cannot drift from the document.

Two kinds of endpoint exist. A **project endpoint** sits under
``/api/v1/projects/<project_id>`` and reads one project through
:func:`sodbreak.web.scope.scope`. A **platform endpoint** sits under ``/api/v1`` and reads the
catalog, the queue across projects, or the health of the stores.
:data:`PROJECT_BLUEPRINT_MODULES` and :data:`PLATFORM_BLUEPRINT_MODULES` name the two sets.

Every endpoint except the health check, the status word, and the document itself needs a
bearer token. :mod:`sodbreak.web.security` resolves it, and each ``MethodView`` declares the
project role it needs through that module's decorators. A read needs a watcher and a write
needs an actor.

**The whole API is exempt from CSRF, and that is correct.** flask-wtf protects a form post
with a token that lives in the session cookie. An API path never reads the session cookie:
the gate authenticates an API request by its bearer header alone, and a browser attaches a
cookie on its own and never a bearer header. So a cross site form post reaches an API route
as nobody, and the CSRF token has nothing left to protect.

:func:`register_api` registers each blueprint under the configured prefix. The blueprints
carry no prefix of their own, so ``web.api_prefix`` stays one setting rather than a string
repeated in every module. The project id travels the way it does for the pages: the
application level URL preprocessor :func:`sodbreak.web.views.pull_project` pops it onto ``g``
before any view runs, so a view keeps its signature.

It also registers each one under a prefixed Flask name. One application holds both the API
and the HTML views, and the two name the same nouns. Flask refuses two blueprints with one
name, so the API takes ``api-targets`` and the views keep ``targets``. The views win the
plain name because every template writes it in a ``url_for`` call.

:var API_NAME_PREFIX: What :func:`register_api` puts in front of each blueprint name.
:var PROJECT_BLUEPRINT_MODULES: The project endpoint modules, in document order.
:var PLATFORM_BLUEPRINT_MODULES: The platform endpoint modules, in document order.
:var BLUEPRINT_MODULES: Every module, in document order.
:var PROJECT_SEGMENT: The URL segment project endpoints sit under, after the prefix.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from flask_smorest import Api
    from flask_wtf import CSRFProtect

__all__ = [
    "API_NAME_PREFIX",
    "BLUEPRINT_MODULES",
    "PLATFORM_BLUEPRINT_MODULES",
    "PROJECT_BLUEPRINT_MODULES",
    "PROJECT_SEGMENT",
    "register_api",
]

#: What :func:`register_api` puts in front of each blueprint name. It also becomes the
#: OpenAPI tag, so a reader of the document sees which half of the application answers.
API_NAME_PREFIX = "api-"

#: The URL segment project endpoints sit under, after the prefix.
PROJECT_SEGMENT = "/projects/<project_id>"

#: The platform endpoint modules, in document order. None of them reads one project.
PLATFORM_BLUEPRINT_MODULES: tuple[str, ...] = ("health", "projects", "queue")

#: The project endpoint modules, in document order. Each one reads one project.
PROJECT_BLUEPRINT_MODULES: tuple[str, ...] = (
    "cycles",
    "targets",
    "councils",
    "work",
    "questions",
)

#: Every module, in document order.
BLUEPRINT_MODULES: tuple[str, ...] = PLATFORM_BLUEPRINT_MODULES + PROJECT_BLUEPRINT_MODULES


def register_api(api: Api, *, prefix: str = "/api/v1", csrf: CSRFProtect | None = None) -> None:
    """Register every API blueprint.

    The import is lazy, by name, so the blueprint modules import after
    :mod:`sodbreak.web.context` rather than beside it.

    :param api: The flask-smorest API, already bound to an application.
    :param prefix: The URL prefix every endpoint sits under.
    :param csrf: The CSRF extension. Every blueprint is exempted from it, for the reason the
        module docstring gives. ``None`` skips the exemption, which leaves every API write
        unreachable. Pass it whenever the application protects its forms.
    """
    for name in PLATFORM_BLUEPRINT_MODULES:
        module = import_module(f"sodbreak.web.api.{name}")
        if csrf is not None:
            csrf.exempt(module.blp)
        api.register_blueprint(module.blp, url_prefix=prefix, name=f"{API_NAME_PREFIX}{name}")
    for name in PROJECT_BLUEPRINT_MODULES:
        module = import_module(f"sodbreak.web.api.{name}")
        if csrf is not None:
            csrf.exempt(module.blp)
        api.register_blueprint(
            module.blp,
            url_prefix=f"{prefix}{PROJECT_SEGMENT}",
            name=f"{API_NAME_PREFIX}{name}",
        )
