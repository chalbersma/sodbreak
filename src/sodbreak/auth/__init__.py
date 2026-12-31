"""Who a request is.

Identity comes from an OIDC provider, and sodbreak owns the session, the API tokens, and the
roles. This package holds that, and nothing in it imports Flask, so the worker and the command
line reach the same user store the web process does.

:mod:`sodbreak.auth.identity`
    The login. An :class:`~sodbreak.auth.identity.IdentityProvider` builds the authorize URL
    and exchanges the code for verified claims. :class:`~sodbreak.auth.identity.OidcProvider`
    does that against a real issuer.
:mod:`sodbreak.auth.tokens`
    The bearer tokens the API accepts: the ones sodbreak mints, and the ones a configured
    external issuer signs.
:mod:`sodbreak.auth.sessions`
    The browser sessions. The record store is the authority, so a logout works everywhere.
:mod:`sodbreak.auth.users`
    The user directory: who exists, who is an admin, and which tokens each one holds.
:mod:`sodbreak.auth.principal`
    Turns a cookie, a bearer token, or the dev user into one
    :class:`~sodbreak.models.auth.Principal`.
"""

from __future__ import annotations
