"""Tests for :mod:`sodbreak.auth.tokens`.

A minted token proves one user and nothing else, so the tests cover the four ways one fails:
expired, forged, foreign issuer, and malformed. An external token proves what a configured
issuer said, so the tests cover a wrong audience, a missing required claim, an unknown
issuer, a key rotation, and a list valued claim.
"""

from __future__ import annotations

import datetime as dt
import json

import httpx
import pytest
from joserfc import jwt
from joserfc.jwk import KeySet, RSAKey

from sodbreak.auth.tokens import (
    DiscoveryKeySource,
    ExternalVerifier,
    StaticKeySource,
    TokenError,
    mint_token,
    read_token,
    unverified_issuer,
)
from sodbreak.config import ExternalIssuer

NOW = dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.UTC)
KEY = "not-a-real-signing-key-but-long-enough"
ISSUER = "https://token.actions.githubusercontent.com"


@pytest.fixture(scope="module")
def rsa() -> RSAKey:
    return RSAKey.generate_key(2048, parameters={"kid": "k1"})


@pytest.fixture(scope="module")
def other_rsa() -> RSAKey:
    return RSAKey.generate_key(2048, parameters={"kid": "k2"})


def public(*keys: RSAKey) -> KeySet:
    return KeySet.import_key_set(KeySet(list(keys)).as_dict(private=False))


def external(key: RSAKey, **claims: object) -> str:
    payload = {
        "iss": ISSUER,
        "sub": "repo:acme/widgets:ref:refs/heads/main",
        "aud": "sodbreak",
        "exp": int((NOW + dt.timedelta(minutes=5)).timestamp()),
        "iat": int(NOW.timestamp()),
        "repository": "acme/widgets",
        "ref": "refs/heads/main",
    }
    payload.update(claims)
    return jwt.encode({"alg": "RS256", "kid": key.kid}, payload, key)


def entry(**overrides: object) -> ExternalIssuer:
    values: dict[str, object] = {
        "issuer": ISSUER,
        "audience": "sodbreak",
        "required_claims": {"repository": "acme/widgets"},
        "user_id": "svc:github-ci",
    }
    values.update(overrides)
    return ExternalIssuer(**values)  # type: ignore[arg-type]


class TestMintedTokens:
    def test_a_minted_token_reads_back(self) -> None:
        token = mint_token(
            key=KEY,
            user_id="a@b.c",
            jti="j1",
            issued_at=NOW,
            expires_at=NOW + dt.timedelta(days=1),
        )
        claims = read_token(token, key=KEY, now=NOW)
        assert claims.user_id == "a@b.c"
        assert claims.jti == "j1"
        assert claims.expires_at == NOW + dt.timedelta(days=1)

    def test_an_expired_token_is_refused(self) -> None:
        token = mint_token(
            key=KEY,
            user_id="a@b.c",
            jti="j1",
            issued_at=NOW,
            expires_at=NOW + dt.timedelta(hours=1),
        )
        with pytest.raises(TokenError, match="expired"):
            read_token(token, key=KEY, now=NOW + dt.timedelta(hours=2))

    def test_a_token_signed_with_another_key_is_refused(self) -> None:
        token = mint_token(
            key="another-key-that-is-also-long-enough",
            user_id="a@b.c",
            jti="j1",
            issued_at=NOW,
            expires_at=NOW + dt.timedelta(days=1),
        )
        with pytest.raises(TokenError, match="signature"):
            read_token(token, key=KEY, now=NOW)

    def test_a_token_from_another_issuer_is_refused(self, rsa: RSAKey) -> None:
        with pytest.raises(TokenError):
            read_token(external(rsa), key=KEY, now=NOW)

    @pytest.mark.parametrize("junk", ["", "abc", "a.b", "a.b.c.d", "not a token"])
    def test_junk_is_refused_without_a_trace(self, junk: str) -> None:
        with pytest.raises(TokenError) as caught:
            read_token(junk, key=KEY, now=NOW)
        assert junk not in str(caught.value) or junk == ""

    def test_the_issuer_claim_reads_without_verification(self, rsa: RSAKey) -> None:
        assert unverified_issuer(external(rsa)) == ISSUER
        assert unverified_issuer("not.a.jwt") is None
        assert unverified_issuer("two.parts") is None


class TestExternalVerifier:
    def verifier(self, *keys: RSAKey, **overrides: object) -> ExternalVerifier:
        return ExternalVerifier(
            issuers={"github": entry(**overrides)},
            key_source=StaticKeySource({ISSUER: public(*keys)}),
        )

    def test_a_matching_token_names_the_principal(self, rsa: RSAKey) -> None:
        match = self.verifier(rsa).verify(external(rsa), now=NOW)
        assert match.name == "github"
        assert match.user_id == "svc:github-ci"
        assert match.claims["repository"] == "acme/widgets"

    def test_an_unknown_issuer_is_refused(self, rsa: RSAKey) -> None:
        with pytest.raises(TokenError, match="no configured issuer"):
            self.verifier(rsa).verify(external(rsa, iss="https://other.example.com"), now=NOW)

    def test_a_wrong_audience_is_refused(self, rsa: RSAKey) -> None:
        with pytest.raises(TokenError, match="not acceptable"):
            self.verifier(rsa).verify(external(rsa, aud="someone-else"), now=NOW)

    def test_an_empty_audience_accepts_any(self, rsa: RSAKey) -> None:
        match = self.verifier(rsa, audience="").verify(external(rsa, aud="anything"), now=NOW)
        assert match.user_id == "svc:github-ci"

    def test_a_missing_required_claim_is_refused(self, rsa: RSAKey) -> None:
        with pytest.raises(TokenError, match="repository claim"):
            self.verifier(rsa).verify(external(rsa, repository="acme/other"), now=NOW)

    def test_a_required_claim_may_list_several_values(self, rsa: RSAKey) -> None:
        verifier = self.verifier(
            rsa, required_claims={"ref": ["refs/heads/main", "refs/heads/next"]}
        )
        assert verifier.verify(external(rsa, ref="refs/heads/next"), now=NOW).name == "github"
        with pytest.raises(TokenError, match="ref claim"):
            verifier.verify(external(rsa, ref="refs/heads/feature"), now=NOW)

    def test_a_list_valued_claim_matches_on_any_shared_value(self, rsa: RSAKey) -> None:
        verifier = self.verifier(rsa, required_claims={"aud": "sodbreak"})
        token = external(rsa, aud=["sodbreak", "other"])
        assert verifier.verify(token, now=NOW).name == "github"

    def test_an_expired_token_is_refused(self, rsa: RSAKey) -> None:
        with pytest.raises(TokenError, match="expired"):
            self.verifier(rsa).verify(external(rsa), now=NOW + dt.timedelta(hours=1))

    def test_a_token_signed_by_an_unknown_key_is_refused(
        self, rsa: RSAKey, other_rsa: RSAKey
    ) -> None:
        with pytest.raises(TokenError, match="key id"):
            self.verifier(rsa).verify(external(other_rsa), now=NOW)

    def test_a_shared_secret_token_cannot_pose_as_an_external_one(self, rsa: RSAKey) -> None:
        """HS256 stays out of the allowed set, so a public key is never read as a secret."""
        minted = mint_token(
            key=KEY, user_id="a@b.c", jti="j", issued_at=NOW, expires_at=NOW + dt.timedelta(days=1)
        )
        with pytest.raises(TokenError):
            self.verifier(rsa).verify(minted, now=NOW)

    def test_a_missing_key_set_is_refused(self, rsa: RSAKey) -> None:
        verifier = ExternalVerifier(issuers={"github": entry()}, key_source=StaticKeySource())
        with pytest.raises(TokenError, match="no key set"):
            verifier.verify(external(rsa), now=NOW)


class TestDiscoveryKeySource:
    def transport(self, key_set: KeySet, calls: list[str]) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            if request.url.path.endswith("openid-configuration"):
                return httpx.Response(200, json={"jwks_uri": f"{ISSUER}/jwks"})
            if request.url.path.endswith("jwks"):
                return httpx.Response(200, json=key_set.as_dict(private=False))
            return httpx.Response(404)

        return httpx.MockTransport(handle)

    def test_discovery_then_the_key_set(self, rsa: RSAKey) -> None:
        calls: list[str] = []
        client = httpx.Client(transport=self.transport(public(rsa), calls))
        source = DiscoveryKeySource(http=client)
        found = source.keys(ISSUER)
        assert [key.kid for key in found.keys] == ["k1"]
        assert calls == [f"{ISSUER}/.well-known/openid-configuration", f"{ISSUER}/jwks"]

    def test_the_second_read_is_cached(self, rsa: RSAKey) -> None:
        calls: list[str] = []
        client = httpx.Client(transport=self.transport(public(rsa), calls))
        source = DiscoveryKeySource(http=client)
        source.keys(ISSUER)
        source.keys(ISSUER)
        assert len(calls) == 2

    def test_a_refresh_fetches_again(self, rsa: RSAKey) -> None:
        calls: list[str] = []
        client = httpx.Client(transport=self.transport(public(rsa), calls))
        source = DiscoveryKeySource(http=client)
        source.keys(ISSUER)
        source.keys(ISSUER, refresh=True)
        assert len(calls) == 4

    def test_a_stale_cache_fetches_again(self, rsa: RSAKey) -> None:
        calls: list[str] = []
        client = httpx.Client(transport=self.transport(public(rsa), calls))
        clock = [0.0]
        source = DiscoveryKeySource(http=client, cache_seconds=10, now=lambda: clock[0])
        source.keys(ISSUER)
        clock[0] = 11.0
        source.keys(ISSUER)
        assert len(calls) == 4

    def test_a_rotated_key_is_found_on_the_second_try(self, rsa: RSAKey, other_rsa: RSAKey) -> None:
        """The verifier retries once with a fresh key set when the key id is unknown."""
        served = [public(rsa), public(rsa, other_rsa)]
        calls: list[str] = []

        def handle(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            if request.url.path.endswith("openid-configuration"):
                return httpx.Response(200, json={"jwks_uri": f"{ISSUER}/jwks"})
            current = served[0] if len([c for c in calls if c.endswith("jwks")]) <= 1 else served[1]
            return httpx.Response(200, json=current.as_dict(private=False))

        client = httpx.Client(transport=httpx.MockTransport(handle))
        verifier = ExternalVerifier(
            issuers={"github": entry()}, key_source=DiscoveryKeySource(http=client)
        )
        assert verifier.verify(external(other_rsa), now=NOW).name == "github"
        assert calls.count("/jwks") == 2

    def test_a_discovery_document_with_no_jwks_uri_is_refused(self) -> None:
        def handle(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"issuer": ISSUER})

        source = DiscoveryKeySource(http=httpx.Client(transport=httpx.MockTransport(handle)))
        with pytest.raises(TokenError, match="jwks_uri"):
            source.keys(ISSUER)

    def test_an_unreachable_issuer_is_refused(self) -> None:
        def handle(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503)

        source = DiscoveryKeySource(http=httpx.Client(transport=httpx.MockTransport(handle)))
        with pytest.raises(TokenError, match="cannot be read"):
            source.keys(ISSUER)

    def test_a_key_set_that_is_not_json_is_refused(self) -> None:
        def handle(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("openid-configuration"):
                return httpx.Response(200, json={"jwks_uri": f"{ISSUER}/jwks"})
            return httpx.Response(200, content=b"not json")

        source = DiscoveryKeySource(http=httpx.Client(transport=httpx.MockTransport(handle)))
        with pytest.raises(TokenError):
            source.keys(ISSUER)


class TestExternalIssuerSettings:
    def test_the_issuer_must_be_https(self) -> None:
        with pytest.raises(ValueError, match="https"):
            entry(issuer="http://insecure.example.com")

    def test_a_trailing_slash_is_dropped(self) -> None:
        assert entry(issuer=f"{ISSUER}/").issuer == ISSUER

    def test_the_principal_is_normalized(self) -> None:
        assert entry(user_id="SVC:GitHub-CI").user_id == "svc:github-ci"

    def test_the_entry_round_trips_through_json(self) -> None:
        item = entry()
        assert ExternalIssuer.model_validate(json.loads(item.model_dump_json())) == item
