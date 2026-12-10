"""The entry point gunicorn imports.

gunicorn needs a module level callable, so this module builds one application at import
time. Run it as ``gunicorn sodbreak.web.wsgi:application``.

Every value comes from the environment and from the TOML file, because a gunicorn worker
takes no command line argument of its own. ``sodbreak serve`` covers the development path,
and it passes the resolved settings straight to the factory.

:var application: The WSGI application.
"""

from __future__ import annotations

from sodbreak.config import load_settings
from sodbreak.logging import configure_logging
from sodbreak.web.app import create_app

__all__ = ["application"]

_settings = load_settings()
configure_logging(level=_settings.logs.level, json_output=_settings.logs.json_output)

#: The WSGI application. gunicorn imports this name.
application = create_app(_settings)
