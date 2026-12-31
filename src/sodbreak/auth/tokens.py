"""The bearer tokens the API accepts.

Two kinds arrive in the same ``Authorization: Bearer`` header.

A **service token** is one sodbreak minted for one user from the profile page. It is an HS256
JWT signed with ``api_token_key``, and its ``jti`` names a record under the user, so a
revocation works and the token itself is stored nowhere. :func:`mint_token` and
:func:`read_token` are the two halves.

An **external token** is one a configured OIDC issuer signed, such as the token a GitHub
Actions run or a Bitbucket pipeline can request. :class:`ExternalVerifier` finds the issuer
entry by the ``iss`` claim, fetches that issuer's key set, verifies the signature, checks the
audience and the expiry, checks every required claim, and maps the token onto the service
principal the entry names.

Key sets come through a :class:`KeySource`, so no test reaches the network.
:class:`DiscoveryKeySource` reads ``<issuer>/.well-known/openid-configuration`` and then the
``jwks_uri`` it names, and caches the result. :class:`StaticKeySource` holds key sets a test
built.

:var SERVICE_ISSUER: The ``iss`` claim a minted token carries.
:var SERVICE_ALGORITHM: The algorithm a minted token uses.
:var EXTERNAL_ALGORITHMS: The algorithms an external token may use.
:var KEY_CACHE_SECONDS: How long a fetched key set stays cached.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

import httpx
from joserfc import jwt
from joserfc.errors import InvalidKeyIdError, JoseError
from joserfc.jwk import KeySet, OctKey
from pydantic import BaseModel, Field

from sodbreak.logging import get_logger

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Callable, Mapping

    from sodbreak.config import ExternalIssuer

__all__ = [
    "EXTERNAL_ALGORITHMS",
    "KEY_CACHE_SECONDS",
    "SERVICE_ALGORITHM",
    "SERVICE_ISSUER",
    "DiscoveryKeySource",
    "ExternalMatch",
    "ExternalVerifier",
    "KeySource",
    "ServiceClaims",
    "StaticKeySource",
    "TokenError",
    "mint_token",
    "read_token",
    "unverified_issuer",
]

LOGGER = get_logger(__name__)

#: The ``iss`` claim a minted token carries, so a reader can tell it from an external one.
SERVICE_ISSUER = "sodbreak"

#: The algorithm a minted token uses. One shared key signs and verifies.
SERVICE_ALGORITHM = "HS256"

#: The algorithms an external token may use. Every public issuer signs with one of these,
#: and ``HS256`` stays out so a public key set can never be read as a shared secret.
EXTERNAL_ALGORITHMS: tuple[str, ...] = ("RS256", "RS384", "RS512", "ES256", "ES384", "ES512")

#: How long a fetched key set stays cached. A key rotation at the issuer forces one miss.
KEY_CACHE_SECONDS = 3600

#: How far a clock may drift before a token reads as expired or not yet valid.
_LEEWAY_SECONDS = 60


class TokenError(Exception):
    """A bearer token is not acceptable.

    The message says why, and the API answers 401 with it. It never carries the token.
    """


class ServiceClaims(BaseModel):
    """What a minted token says about itself, once verified."""

    user_id: str = Field(min_length=1)
    jti: str = Field(min_length=1)
    expires_at: dt.datetime


class ExternalMatch(BaseModel):
    """Which issuer entry an external token matched, and the claims it carried."""

    name: str = Field(min_length=1, description="The entry key under [auth.issuers].")
    user_id: str = Field(min_length=1, description="The service principal the entry maps to.")
    claims: dict[str, Any] = Field(default_factory=dict)


def mint_token(
    *,
    key: str,
    user_id: str,
    jti: str,
    issued_at: dt.datetime,
    expires_at: dt.datetime,
) -> str:
    """Sign one service token.

    :param key: The signing key, from ``Settings.token_signing_key``.
    :param user_id: The user the token acts as.
    :param jti: The token id. The matching record holds the revocation state.
    :param issued_at: When the token was minted.
    :param expires_at: When it stops working.
    :returns: The compact JWT.
    """
    claims = {
        "iss": SERVICE_ISSUER,
        "sub": user_id,
        "jti": jti,
        "iat": int(issued_at.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    return jwt.encode({"alg": SERVICE_ALGORITHM}, claims, _oct_key(key))


def read_token(token: str, *, key: str, now: dt.datetime | None = None) -> ServiceClaims:
    """Verify one service token and return what it says.

    This checks the signature, the issuer, and the expiry. It does not check the revocation
    record, because that is a store read and this module reads no store.
    :meth:`sodbreak.auth.principal.PrincipalResolver.from_bearer` does both.

    :param token: The compact JWT.
    :param key: The signing key.
    :param now: The current time. ``None`` reads the clock.
    :raises TokenError: The token is malformed, forged, expired, or not a service token.
    :returns: The verified claims.
    """
    moment = now or dt.datetime.now(tz=dt.UTC)
    try:
        decoded = jwt.decode(token, _oct_key(key), algorithms=[SERVICE_ALGORITHM])
        registry = jwt.JWTClaimsRegistry(
            now=int(moment.timestamp()),
            leeway=_LEEWAY_SECONDS,
            iss={"essential": True, "value": SERVICE_ISSUER},
            sub={"essential": True},
            jti={"essential": True},
            exp={"essential": True},
        )
        registry.validate(decoded.claims)
    except (JoseError, ValueError) as exc:
        raise TokenError(f"the token is not acceptable: {_reason(exc)}") from exc
    claims = decoded.claims
    return ServiceClaims(
        user_id=str(claims["sub"]),
        jti=str(claims["jti"]),
        expires_at=dt.datetime.fromtimestamp(int(claims["exp"]), tz=dt.UTC),
    )


def unverified_issuer(token: str) -> str | None:
    """Read the ``iss`` claim of a token without verifying it.

    The verifier needs the issuer to pick the key set, and the key set is what verifies the
    token. So one unverified read is unavoidable, and this is the only thing it is used for.
    Nothing else trusts the result.

    :param token: The compact JWT.
    :returns: The issuer, or ``None`` when the token does not parse.
    """
    parts = token.split(".")
    if len(parts) != 3:
        return None
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except ValueError, UnicodeDecodeError:
        return None
    issuer = claims.get("iss") if isinstance(claims, dict) else None
    return str(issuer) if isinstance(issuer, str) else None


class KeySource(Protocol):
    """Where an issuer's public keys come from."""

    def keys(self, issuer: str, *, refresh: bool = False) -> KeySet:
        """Return the key set of one issuer.

        :param issuer: The issuer URL.
        :param refresh: Fetch again rather than reading a cached set.
        :raises TokenError: The key set cannot be read.
        :returns: The key set.
        """
        ...


@dataclass(slots=True)
class StaticKeySource:
    """Key sets a caller supplied. A test builds one from a generated key.

    :ivar key_sets: The key set of each issuer.
    """

    key_sets: dict[str, KeySet] = field(default_factory=dict)

    def keys(self, issuer: str, *, refresh: bool = False) -> KeySet:
        """Return the key set of one issuer.

        :param issuer: The issuer URL.
        :param refresh: Ignored. Nothing here is fetched.
        :raises TokenError: No key set is held for that issuer.
        :returns: The key set.
        """
        del refresh
        try:
            return self.key_sets[issuer]
        except KeyError as exc:
            raise TokenError(f"no key set is known for {issuer}") from exc


@dataclass(slots=True)
class DiscoveryKeySource:
    """Key sets read through OIDC discovery, and cached.

    :ivar http: The client. ``None`` builds one with a short timeout.
    :ivar cache_seconds: How long a fetched set stays cached.
    :ivar now: The clock. A test replaces it.
    """

    http: httpx.Client | None = None
    cache_seconds: int = KEY_CACHE_SECONDS
    now: Callable[[], float] = field(default=lambda: dt.datetime.now(tz=dt.UTC).timestamp())
    _cache: dict[str, tuple[float, KeySet]] = field(default_factory=dict, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def keys(self, issuer: str, *, refresh: bool = False) -> KeySet:
        """Return the key set of one issuer, fetching it when the cache is cold or stale.

        :param issuer: The issuer URL, with no trailing slash.
        :param refresh: Fetch again, which a signature miss on an unknown key id asks for.
        :raises TokenError: Discovery or the key set cannot be read.
        :returns: The key set.
        """
        with self._lock:
            held = self._cache.get(issuer)
            if held is not None and not refresh and self.now() - held[0] < self.cache_seconds:
                return held[1]
        fetched = self._fetch(issuer)
        with self._lock:
            self._cache[issuer] = (self.now(), fetched)
        return fetched

    def _fetch(self, issuer: str) -> KeySet:
        """Read discovery, then the key set it names.

        :param issuer: The issuer URL.
        :raises TokenError: Either document cannot be read or parsed.
        :returns: The key set.
        """
        client = self.http or httpx.Client(timeout=10.0)
        try:
            discovery = client.get(f"{issuer}/.well-known/openid-configuration")
            discovery.raise_for_status()
            jwks_uri = discovery.json().get("jwks_uri")
            if not isinstance(jwks_uri, str) or not jwks_uri:
                raise TokenError(f"{issuer} names no jwks_uri in its discovery document")
            keys = client.get(jwks_uri)
            keys.raise_for_status()
            return KeySet.import_key_set(keys.json())
        except (httpx.HTTPError, ValueError) as exc:
            raise TokenError(f"the key set of {issuer} cannot be read: {exc}") from exc
        finally:
            if self.http is None:
                client.close()


@dataclass(slots=True)
class ExternalVerifier:
    """Accept a token a configured external issuer signed.

    :ivar issuers: The configured entries, by name.
    :ivar key_source: Where each issuer's keys come from.
    :ivar leeway_seconds: How far a clock may drift.
    """

    issuers: Mapping[str, ExternalIssuer]
    key_source: KeySource
    leeway_seconds: int = _LEEWAY_SECONDS

    def verify(self, token: str, *, now: dt.datetime | None = None) -> ExternalMatch:
        """Verify one token and name the principal it acts as.

        :param token: The compact JWT.
        :param now: The current time. ``None`` reads the clock.
        :raises TokenError: No entry matches the issuer, the signature fails, the audience
            or the expiry is wrong, or a required claim does not match.
        :returns: The match.
        """
        issuer = unverified_issuer(token)
        if issuer is None:
            raise TokenError("the token carries no readable issuer")
        name, entry = self._entry_for(issuer)
        claims = self._decode(token, entry, now=now or dt.datetime.now(tz=dt.UTC))
        for claim, wanted in entry.required_claims.items():
            if not _claim_matches(claims.get(claim), wanted):
                raise TokenError(f"the token's {claim} claim does not match what {name} requires")
        return ExternalMatch(name=name, user_id=entry.user_id, claims=claims)

    def _entry_for(self, issuer: str) -> tuple[str, ExternalIssuer]:
        """Find the entry that names one issuer.

        :param issuer: The ``iss`` claim.
        :raises TokenError: No entry names it.
        :returns: The entry name and the entry.
        """
        wanted = issuer.rstrip("/")
        for name, entry in self.issuers.items():
            if entry.issuer == wanted:
                return name, entry
        raise TokenError(f"no configured issuer is {issuer}")

    def _decode(self, token: str, entry: ExternalIssuer, *, now: dt.datetime) -> dict[str, Any]:
        """Verify the signature and the registered claims.

        A signature that fails on a cached key set is retried once on a fresh one, because
        an issuer that rotated its keys is the common cause.

        :param token: The compact JWT.
        :param entry: The matching entry.
        :param now: The current time.
        :raises TokenError: The token fails verification.
        :returns: The claims.
        """
        options: dict[str, Any] = {
            "iss": {"essential": True, "value": entry.issuer},
            "exp": {"essential": True},
            "sub": {"essential": True},
        }
        if entry.audience:
            options["aud"] = {"essential": True, "value": entry.audience}
        registry = jwt.JWTClaimsRegistry(
            now=int(now.timestamp()), leeway=self.leeway_seconds, **options
        )
        last: Exception | None = None
        for refresh in (False, True):
            try:
                key_set = self.key_source.keys(entry.issuer, refresh=refresh)
                decoded = jwt.decode(token, key_set, algorithms=list(EXTERNAL_ALGORITHMS))
                registry.validate(decoded.claims)
                return dict(decoded.claims)
            except (JoseError, ValueError, KeyError) as exc:
                last = exc
                if not _is_key_miss(exc):
                    break
        raise TokenError(f"the token is not acceptable: {_reason(last)}")


def _claim_matches(held: Any, wanted: str | list[str]) -> bool:
    """Report whether one token claim satisfies one requirement.

    A string requirement wants that value. A list requirement wants any one of its values. A
    claim that is itself a list, such as ``aud``, matches when the two share a value.

    :param held: The claim value from the token. ``None`` when absent.
    :param wanted: The configured requirement.
    :returns: True on a match.
    """
    if held is None:
        return False
    accepted = {wanted} if isinstance(wanted, str) else set(wanted)
    values = set(held) if isinstance(held, list) else {held}
    return bool(accepted & {str(value) for value in values})


def _is_key_miss(exc: Exception) -> bool:
    """Report whether an error means the key set lacks the signing key.

    joserfc raises :class:`~joserfc.errors.InvalidKeyIdError` when the token names a ``kid``
    the set does not hold, which is what an issuer's key rotation looks like from here.

    :param exc: The raised error.
    :returns: True when a fresh key set may fix it.
    """
    return isinstance(exc, InvalidKeyIdError)


def _reason(exc: Exception | None) -> str:
    """Render a verification error as one short phrase and no token text.

    :param exc: The raised error.
    :returns: The phrase.
    """
    if exc is None:
        return "unknown"
    name = type(exc).__name__.removesuffix("Error")
    words = "".join(f" {char.lower()}" if char.isupper() else char for char in name).strip()
    return words or "invalid"


def _oct_key(key: str) -> OctKey:
    """Build the symmetric key a service token uses.

    :param key: The configured key text.
    :returns: The key.
    """
    return OctKey.import_key(key.encode())
