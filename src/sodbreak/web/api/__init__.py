"""The JSON API.

flask-smorest builds the OpenAPI document from the marshmallow schemas the blueprints
declare. So a documented API costs no separate specification file, and a schema change
cannot drift from the document.

Almost every endpoint here is a read. The loop and the worker own the writes that matter,
and the two human decisions, answering a question and confirming a maturity change, go
through the HTML forms in :mod:`sodbreak.web.views`. flask-wtf protects those with a CSRF
token, which an API client cannot carry.

Two writes are the exception, and both sit on one blueprint.
``POST /work/<issue_key>/requeue`` returns a failed issue to the queue.
``POST /work/<issue_key>/start`` drops the start delay on a held issue.
:func:`register_api` exempts the work blueprint from CSRF so an API client can reach them.
:mod:`sodbreak.web.api.work` states what that exemption costs and what bounds it today. Both
routes need authentication, and ``possible_todo.md`` records the work.

:func:`register_api` registers each blueprint under the configured prefix. The blueprints
carry no prefix of their own, so ``web.api_prefix`` stays one setting rather than a string
repeated in six modules.

It also registers each one under a prefixed Flask name. One application holds both the API
and the HTML views, and the two name the same nouns. Flask refuses two blueprints with one
name, so the API takes ``api-targets`` and the views keep ``targets``. The views win the
plain name because every template writes it in a ``url_for`` call.

:var API_NAME_PREFIX: What :func:`register_api` puts in front of each blueprint name.
:var BLUEPRINT_MODULES: The modules :func:`register_api` loads, in document order.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from flask_smorest import Api
    from flask_wtf import CSRFProtect

__all__ = ["API_NAME_PREFIX", "BLUEPRINT_MODULES", "CSRF_EXEMPT", "register_api"]

#: What :func:`register_api` puts in front of each blueprint name. It also becomes the
#: OpenAPI tag, so a reader of the document sees which half of the application answers.
API_NAME_PREFIX = "api-"

#: The modules :func:`register_api` loads, in document order.
BLUEPRINT_MODULES: tuple[str, ...] = (
    "health",
    "cycles",
    "targets",
    "councils",
    "work",
    "questions",
)

#: The modules that hold a write, and that therefore need a CSRF exemption. Keep this
#: tuple as short as the API allows. Every name here holds routes a person reaches with no
#: token, so a reader of this file can count the open modules in one line.
CSRF_EXEMPT: tuple[str, ...] = ("work",)


def register_api(api: Api, *, prefix: str = "/api/v1", csrf: CSRFProtect | None = None) -> None:
    """Register every API blueprint.

    The import is lazy, by name, so the blueprint modules import after
    :mod:`sodbreak.web.context` rather than beside it.

    :param api: The flask-smorest API, already bound to an application.
    :param prefix: The URL prefix every endpoint sits under.
    :param csrf: The CSRF extension. Each name in :data:`CSRF_EXEMPT` is exempted from it.
        ``None`` skips the exemption, which leaves the write routes unreachable. Pass it
        whenever the application protects its forms.
    """
    for name in BLUEPRINT_MODULES:
        module = import_module(f"sodbreak.web.api.{name}")
        if csrf is not None and name in CSRF_EXEMPT:
            csrf.exempt(module.blp)
        api.register_blueprint(
            module.blp,
            url_prefix=prefix,
            name=f"{API_NAME_PREFIX}{name}",
        )
