"""What a request handler reaches for.

Everything a handler needs sits on one object. :func:`sodbreak.web.app.create_app` builds
it and stores it in ``app.extensions``. A handler calls :func:`context` to read it back.

The alternative, a module level global, breaks the moment a test builds two applications.
The Flask application already is the one object per process, so the context rides on it.

This sits apart from :mod:`sodbreak.web.app` for one reason. Every blueprint calls
:func:`context`, and the factory imports every blueprint. One module holding both would
import itself.

:var EXTENSION_KEY: Where the factory stores the context in ``app.extensions``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from flask import current_app

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.auth.identity import IdentityProvider
    from sodbreak.auth.principal import PrincipalResolver
    from sodbreak.auth.sessions import SessionStore
    from sodbreak.auth.users import UserDirectory
    from sodbreak.config import Settings
    from sodbreak.projects.catalog import ProjectCatalog
    from sodbreak.storage.base import BlobStore, RecordStore
    from sodbreak.targets.registry import TargetRegistry
    from sodbreak.web.reader import StoreReader

__all__ = ["EXTENSION_KEY", "WebContext", "context"]

#: Where the factory stores the context in ``app.extensions``.
EXTENSION_KEY = "sodbreak"


@dataclass(slots=True)
class WebContext:
    """Everything a request handler needs.

    Everything here belongs to the whole process. What belongs to one project, the reader,
    the writer, the groom, and the feedback channel bound to it, comes from
    :func:`sodbreak.web.scope.scope` once the gate has named the project.

    :ivar settings: The resolved settings.
    :ivar records: The record store.
    :ivar blobs: The blob store.
    :ivar reader: A reader for the store-wide reads alone: the health report, the worker
        heartbeats, and the fleet word. It is bound to the configured project, and nothing
        reads a project record through it.
    :ivar registry: The shipped target library, which every project overlays.
    :ivar catalog: The projects the store holds.
    :ivar users: The user directory.
    :ivar sessions: The browser sessions.
    :ivar resolver: Turns a cookie, a bearer token, or the dev user into a principal.
    :ivar identity: The OIDC provider the login uses, or ``None`` when none is configured.
    """

    settings: Settings
    records: RecordStore
    blobs: BlobStore
    reader: StoreReader
    registry: TargetRegistry
    catalog: ProjectCatalog
    users: UserDirectory
    sessions: SessionStore
    resolver: PrincipalResolver
    identity: IdentityProvider | None = None


def context() -> WebContext:
    """Return the context of the application handling this request.

    :raises RuntimeError: No sodbreak application is handling a request.
    :returns: The context.
    """
    found = current_app.extensions.get(EXTENSION_KEY)
    if not isinstance(found, WebContext):
        raise RuntimeError("no sodbreak context on this application. Call create_app first")
    return found
