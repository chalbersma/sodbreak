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
    from sodbreak.config import Settings
    from sodbreak.jira.feedback import FeedbackChannel
    from sodbreak.jira.groom import GroomChannel
    from sodbreak.targets.registry import TargetRegistry
    from sodbreak.web.reader import StoreReader
    from sodbreak.web.writer import StoreWriter

__all__ = ["EXTENSION_KEY", "WebContext", "context"]

#: Where the factory stores the context in ``app.extensions``.
EXTENSION_KEY = "sodbreak"


@dataclass(slots=True)
class WebContext:
    """Everything a request handler needs.

    :ivar settings: The resolved settings.
    :ivar reader: The read layer over both stores.
    :ivar registry: The loaded target library.
    :ivar feedback: The question channel. It writes an answer and never posts to Jira,
        because the web process holds no Jira credential.
    :ivar groom: The framework issue channel. It carries no queue, for the same reason, so
        it composes a draft and files nothing.
    :ivar writer: The project writes a person makes.
    """

    settings: Settings
    reader: StoreReader
    registry: TargetRegistry
    feedback: FeedbackChannel
    groom: GroomChannel
    writer: StoreWriter


def context() -> WebContext:
    """Return the context of the application handling this request.

    :raises RuntimeError: No sodbreak application is handling a request.
    :returns: The context.
    """
    found = current_app.extensions.get(EXTENSION_KEY)
    if not isinstance(found, WebContext):
        raise RuntimeError("no sodbreak context on this application. Call create_app first")
    return found
