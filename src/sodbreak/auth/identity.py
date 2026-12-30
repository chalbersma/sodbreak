"""The login, against an OIDC provider.

sodbreak runs the authorization code flow and nothing else. The provider owns the password,
the second factor, and the lockout. sodbreak sends the browser to the provider, gets a code
back, exchanges the code for an id token, verifies the id token against the provider's keys,
and reads three claims from it: ``sub``, ``email``, and ``name``.

:class:`IdentityProvider` is the seam. :class:`OidcProvider` does the real thing with
:mod:`httpx` and :mod:`joserfc`, and a test supplies a fake that returns the claims it wants.
Nothing in :mod:`sodbreak.web` knows which one it holds.

Two values travel through the browser and come back: ``state`` and ``nonce``. The web layer
stores both in the Flask session before the redirect, and :meth:`OidcProvider.exchange` refuses
an id token whose ``nonce`` differs. The state check belongs to the web layer, because the
state is what names the session the callback belongs to.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlencode

import httpx
from joserfc import jwt
from joserfc.errors import JoseError
from pydantic import BaseModel, Field

from sodbreak.auth.tokens import EXTERNAL_ALGORITHMS, DiscoveryKeySource, KeySource, TokenError
from sodbreak.logging import get_logger

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Sequence

__all__ = ["Claims", "IdentityError", "IdentityProvider", "OidcProvider"]

LOGGER = get_logger(__name__)

#: How far a clock may drift before an id token reads as expired.
_LEEWAY_SECONDS = 60


class IdentityError(Exception):
    """The provider did not prove an identity.

    The message says why in one sentence, because the login page shows it. It never carries
    a token.
    """


class Claims(BaseModel):
    """What the provider said about the person, once verified.

    :attr:`raw` holds every claim the id token carried, for a later reader. Nothing reads
    it today.
    """

    subject: str = Field(min_length=1, description="The sub claim, which the user record pins.")
    email: str = Field(default="", description="The email claim, lower cased.")
    name: str = Field(default="", description="The name claim, or an empty string.")
    raw: dict[str, Any] = Field(default_factory=dict)


class IdentityProvider(Protocol):
    """Where a login happens."""

    def authorize_url(self, *, state: str, nonce: str, redirect_uri: str) -> str:
        """Return where to send the browser.

        :param state: The value the callback has to carry back.
        :param nonce: The value the id token has to carry back.
        :param redirect_uri: Where the provider sends the browser afterwards.
        :raises IdentityError: The provider cannot be reached.
        :returns: The URL.
        """
        ...

    def exchange(self, *, code: str, redirect_uri: str, nonce: str) -> Claims:
        """Turn the code the callback carried into verified claims.

        :param code: The authorization code.
        :param redirect_uri: The same URI the authorize step used.
        :param nonce: The nonce the authorize step sent.
        :raises IdentityError: The exchange or the verification failed.
        :returns: The claims.
        """
        ...


@dataclass(slots=True)
class OidcProvider:
    """The authorization code flow against one issuer.

    :ivar issuer: The issuer URL, with no trailing slash.
    :ivar client_id: The client id the provider issued.
    :ivar client_secret: The client secret, or an empty string for a public client.
    :ivar scopes: The scopes to ask for.
    :ivar http: The client. ``None`` builds one per call with a short timeout.
    :ivar key_source: Where the issuer's keys come from. ``None`` reads discovery.
    """

    issuer: str
    client_id: str
    client_secret: str = field(default="", repr=False)
    scopes: Sequence[str] = ("openid", "email", "profile")
    http: httpx.Client | None = None
    key_source: KeySource | None = None
    _metadata: dict[str, Any] | None = field(default=None, repr=False)

    def authorize_url(self, *, state: str, nonce: str, redirect_uri: str) -> str:
        """Return where to send the browser.

        :param state: The value the callback has to carry back.
        :param nonce: The value the id token has to carry back.
        :param redirect_uri: Where the provider sends the browser afterwards.
        :raises IdentityError: Discovery failed.
        :returns: The URL.
        """
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self.client_id,
                "redirect_uri": redirect_uri,
                "scope": " ".join(self.scopes),
                "state": state,
                "nonce": nonce,
            }
        )
        return f"{self._endpoint('authorization_endpoint')}?{query}"

    def exchange(self, *, code: str, redirect_uri: str, nonce: str) -> Claims:
        """Turn the code into verified claims.

        :param code: The authorization code.
        :param redirect_uri: The same URI the authorize step used.
        :param nonce: The nonce the authorize step sent.
        :raises IdentityError: The token endpoint refused, the id token failed verification,
            or the nonce differs.
        :returns: The claims.
        """
        id_token = self._fetch_id_token(code=code, redirect_uri=redirect_uri)
        claims = self._verify(id_token)
        if claims.get("nonce") != nonce:
            raise IdentityError("the id token does not belong to this login attempt")
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject:
            raise IdentityError("the id token carries no subject")
        email = claims.get("email")
        name = claims.get("name")
        return Claims(
            subject=subject,
            email=email.strip().casefold() if isinstance(email, str) else "",
            name=name.strip() if isinstance(name, str) else "",
            raw=claims,
        )

    def _fetch_id_token(self, *, code: str, redirect_uri: str) -> str:
        """Post the code to the token endpoint and return the id token.

        :param code: The authorization code.
        :param redirect_uri: The redirect URI.
        :raises IdentityError: The endpoint refused or answered with no id token.
        :returns: The compact JWT.
        """
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": self.client_id,
        }
        auth = (self.client_id, self.client_secret) if self.client_secret else None
        try:
            response = self._client().post(self._endpoint("token_endpoint"), data=data, auth=auth)
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise IdentityError(f"the provider refused the code exchange: {_short(exc)}") from exc
        id_token = body.get("id_token") if isinstance(body, dict) else None
        if not isinstance(id_token, str) or not id_token:
            raise IdentityError("the provider answered with no id token")
        return id_token

    def _verify(self, id_token: str) -> dict[str, Any]:
        """Verify the id token against the issuer's keys.

        :param id_token: The compact JWT.
        :raises IdentityError: The signature, issuer, audience, or expiry fails.
        :returns: The claims.
        """
        source = self.key_source or DiscoveryKeySource(http=self.http)
        registry = jwt.JWTClaimsRegistry(
            now=int(dt.datetime.now(tz=dt.UTC).timestamp()),
            leeway=_LEEWAY_SECONDS,
            iss={"essential": True, "value": self.issuer},
            aud={"essential": True, "value": self.client_id},
            exp={"essential": True},
            sub={"essential": True},
        )
        try:
            key_set = source.keys(self.issuer)
            decoded = jwt.decode(id_token, key_set, algorithms=list(EXTERNAL_ALGORITHMS))
            registry.validate(decoded.claims)
        except TokenError as exc:
            raise IdentityError(str(exc)) from exc
        except (JoseError, ValueError, KeyError) as exc:
            raise IdentityError(f"the id token failed verification: {_short(exc)}") from exc
        return dict(decoded.claims)

    def _endpoint(self, name: str) -> str:
        """Read one endpoint from the discovery document.

        :param name: The document key, such as ``token_endpoint``.
        :raises IdentityError: Discovery failed or names no such endpoint.
        :returns: The URL.
        """
        if self._metadata is None:
            try:
                response = self._client().get(f"{self.issuer}/.well-known/openid-configuration")
                response.raise_for_status()
                document = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                raise IdentityError(
                    f"the provider's discovery document cannot be read: {_short(exc)}"
                ) from exc
            if not isinstance(document, dict):
                raise IdentityError("the provider's discovery document is not an object")
            self._metadata = document
        value = self._metadata.get(name)
        if not isinstance(value, str) or not value:
            raise IdentityError(f"the provider's discovery document names no {name}")
        return value

    def _client(self) -> httpx.Client:
        """Return the HTTP client.

        :returns: The configured client, or a fresh one with a short timeout.
        """
        return self.http or httpx.Client(timeout=10.0)


def _short(exc: Exception) -> str:
    """Render an error as a short phrase with no token text.

    :param exc: The raised error.
    :returns: The class name, spaced out.
    """
    name = type(exc).__name__.removesuffix("Error")
    return "".join(f" {char.lower()}" if char.isupper() else char for char in name).strip()
