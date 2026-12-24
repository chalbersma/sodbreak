"""The Flask application, the JSON API, and the htmx views.

Three layers sit here, and each one has one job.

:mod:`sodbreak.web.reader`
    Read what the loop recorded. Every endpoint and every page reads through it, so the
    API and the HTML cannot disagree about what a cycle holds.
:mod:`sodbreak.web.api`
    The flask-smorest blueprints. Each one declares a marshmallow schema, and
    flask-smorest builds the OpenAPI document from those schemas.
:mod:`sodbreak.web.views`
    The Jinja pages and the htmx partials. No JavaScript build step runs, and no bundler
    enters the repository.

The web process reads and barely writes. It answers a question, and it confirms or rejects
a maturity proposal. Those are the two human decisions the loop cannot make for itself.
Everything else on these pages is a view of a record the loop wrote.

Call :func:`sodbreak.web.app.create_app` to build the application. ``sodbreak serve`` runs
it on the Flask development server, and gunicorn imports
:data:`sodbreak.web.wsgi.application` in a container.
"""

from __future__ import annotations

__all__: list[str] = []
