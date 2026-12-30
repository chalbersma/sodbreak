"""Tests for :mod:`sodbreak.auth.identity`.

The provider is driven through an ``httpx.MockTransport``, so no test reaches the network.
A generated RSA key signs the id token, and a static key source hands the public half to
the provider.
"""

from __future__ import annotations

import datetime as dt
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from joserfc import jwt
from joserfc.jwk import KeySet, RSAKey

from sodbreak.auth.identity import Claims, IdentityError, OidcProvider
from sodbreak.auth.tokens import StaticKeySource

ISSUER = "https://login.example.com"
CLIENT_ID = "sodbreak"
REDIRECT = "https://sodbreak.example.com/auth/callback"


@pytest.fixture(scope="module")
def rsa() -> RSAKey:
    return RSAKey.generate_key(2048, parameters={"kid": "login"})


def id_token(key: RSAKey, **claims: object) -> str:
    now = dt.datetime.now(tz=dt.UTC)
    payload: dict[str, object] = {
        "iss": ISSUER,
        "sub": "sub-1",
        "aud": CLIENT_ID,
        "exp": int((now + dt.timedelta(minutes=5)).timestamp()),
        "iat": int(now.timestamp()),
        "nonce": "n1",
        "email": "You@Example.com",
        "name": "You",
    }
    payload.update(claims)
    return jwt.encode({"alg": "RS256", "kid": key.kid}, payload, key)


class Provider:
    """One fake issuer behind a mock transport, recording what it was asked."""

    def __init__(self, key: RSAKey, *, token_body: dict[str, object] | None = None) -> None:
        """Wire the mock transport and the public half of the signing key.

        :param key: The key that signs the id token.
        :param token_body: What the token endpoint answers. ``None`` answers a good id token.
        """
        self.key = key
        self.token_body = token_body if token_body is not None else {"id_token": id_token(key)}
        self.token_requests: list[httpx.Request] = []
        self.discovery_calls = 0
        transport = httpx.MockTransport(self.handle)
        self.provider = OidcProvider(
            issuer=ISSUER,
            client_id=CLIENT_ID,
            client_secret="not-a-real-client-secret",
            http=httpx.Client(transport=transport),
            key_source=StaticKeySource(
                {ISSUER: KeySet.import_key_set(KeySet([key]).as_dict(private=False))}
            ),
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("openid-configuration"):
            self.discovery_calls += 1
            return httpx.Response(
                200,
                json={
                    "authorization_endpoint": f"{ISSUER}/authorize",
                    "token_endpoint": f"{ISSUER}/token",
                    "jwks_uri": f"{ISSUER}/jwks",
                },
            )
        if request.url.path.endswith("/token"):
            self.token_requests.append(request)
            return httpx.Response(200, json=self.token_body)
        return httpx.Response(404)


class TestAuthorizeUrl:
    def test_the_url_carries_every_parameter(self, rsa: RSAKey) -> None:
        fake = Provider(rsa)
        url = fake.provider.authorize_url(state="s1", nonce="n1", redirect_uri=REDIRECT)
        parsed = urlparse(url)
        assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == f"{ISSUER}/authorize"
        query = parse_qs(parsed.query)
        assert query["response_type"] == ["code"]
        assert query["client_id"] == [CLIENT_ID]
        assert query["redirect_uri"] == [REDIRECT]
        assert query["state"] == ["s1"]
        assert query["nonce"] == ["n1"]
        assert query["scope"] == ["openid email profile"]

    def test_discovery_is_read_once(self, rsa: RSAKey) -> None:
        fake = Provider(rsa)
        fake.provider.authorize_url(state="s1", nonce="n1", redirect_uri=REDIRECT)
        fake.provider.authorize_url(state="s2", nonce="n2", redirect_uri=REDIRECT)
        assert fake.discovery_calls == 1

    def test_an_unreachable_provider_is_an_identity_error(self) -> None:
        def handle(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503)

        provider = OidcProvider(
            issuer=ISSUER,
            client_id=CLIENT_ID,
            http=httpx.Client(transport=httpx.MockTransport(handle)),
        )
        with pytest.raises(IdentityError, match="discovery"):
            provider.authorize_url(state="s", nonce="n", redirect_uri=REDIRECT)


class TestExchange:
    def test_the_code_becomes_verified_claims(self, rsa: RSAKey) -> None:
        fake = Provider(rsa)
        claims = fake.provider.exchange(code="c1", redirect_uri=REDIRECT, nonce="n1")
        assert isinstance(claims, Claims)
        assert claims.subject == "sub-1"
        assert claims.email == "you@example.com"
        assert claims.name == "You"
        assert claims.raw["nonce"] == "n1"

    def test_the_token_request_carries_the_code_and_the_client(self, rsa: RSAKey) -> None:
        fake = Provider(rsa)
        fake.provider.exchange(code="c1", redirect_uri=REDIRECT, nonce="n1")
        request = fake.token_requests[0]
        body = parse_qs(request.content.decode())
        assert body["grant_type"] == ["authorization_code"]
        assert body["code"] == ["c1"]
        assert body["redirect_uri"] == [REDIRECT]
        assert request.headers["Authorization"].startswith("Basic ")

    def test_a_nonce_that_differs_is_refused(self, rsa: RSAKey) -> None:
        fake = Provider(rsa)
        with pytest.raises(IdentityError, match="login attempt"):
            fake.provider.exchange(code="c1", redirect_uri=REDIRECT, nonce="other")

    def test_an_id_token_for_another_client_is_refused(self, rsa: RSAKey) -> None:
        fake = Provider(rsa, token_body={"id_token": id_token(rsa, aud="someone-else")})
        with pytest.raises(IdentityError, match="verification"):
            fake.provider.exchange(code="c1", redirect_uri=REDIRECT, nonce="n1")

    def test_an_id_token_from_another_issuer_is_refused(self, rsa: RSAKey) -> None:
        fake = Provider(rsa, token_body={"id_token": id_token(rsa, iss="https://evil.example.com")})
        with pytest.raises(IdentityError, match="verification"):
            fake.provider.exchange(code="c1", redirect_uri=REDIRECT, nonce="n1")

    def test_an_id_token_signed_by_an_unknown_key_is_refused(self, rsa: RSAKey) -> None:
        other = RSAKey.generate_key(2048, parameters={"kid": "other"})
        fake = Provider(rsa, token_body={"id_token": id_token(other)})
        with pytest.raises(IdentityError):
            fake.provider.exchange(code="c1", redirect_uri=REDIRECT, nonce="n1")

    def test_an_expired_id_token_is_refused(self, rsa: RSAKey) -> None:
        stale = int((dt.datetime.now(tz=dt.UTC) - dt.timedelta(hours=1)).timestamp())
        fake = Provider(rsa, token_body={"id_token": id_token(rsa, exp=stale)})
        with pytest.raises(IdentityError, match="verification"):
            fake.provider.exchange(code="c1", redirect_uri=REDIRECT, nonce="n1")

    def test_a_response_with_no_id_token_is_refused(self, rsa: RSAKey) -> None:
        fake = Provider(rsa, token_body={"access_token": "x"})
        with pytest.raises(IdentityError, match="no id token"):
            fake.provider.exchange(code="c1", redirect_uri=REDIRECT, nonce="n1")

    def test_a_refused_exchange_is_an_identity_error(self, rsa: RSAKey) -> None:
        def handle(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("openid-configuration"):
                return httpx.Response(200, json={"token_endpoint": f"{ISSUER}/token"})
            return httpx.Response(400, json={"error": "invalid_grant"})

        provider = OidcProvider(
            issuer=ISSUER,
            client_id=CLIENT_ID,
            http=httpx.Client(transport=httpx.MockTransport(handle)),
        )
        with pytest.raises(IdentityError, match="refused the code exchange"):
            provider.exchange(code="c1", redirect_uri=REDIRECT, nonce="n1")

    def test_missing_optional_claims_read_as_empty(self, rsa: RSAKey) -> None:
        fake = Provider(rsa, token_body={"id_token": id_token(rsa, email=None, name=None)})
        claims = fake.provider.exchange(code="c1", redirect_uri=REDIRECT, nonce="n1")
        assert claims.email == ""
        assert claims.name == ""
