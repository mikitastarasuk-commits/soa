"""JWT verification, scope/role/ownership checks, CORS and the Client Credentials flow."""

import json
import time
from typing import Annotated, Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Security
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm

from calorie_tracker.ai.api import ClientCredentials
from calorie_tracker.shared.auth import (
    AuthError,
    JwksCache,
    Principal,
    TokenVerifier,
    authenticate,
    ensure_owner,
    require_role,
)
from calorie_tracker.shared.service import install_cors

ISSUER = "http://localhost:8180/realms/calorietrack"
AUDIENCE = "calorietrack-api"
KID = "test-key"

private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
foreign_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def public_jwks() -> dict[str, Any]:
    jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    return {"keys": [{**jwk, "kid": KID, "use": "sig", "alg": "RS256"}]}


class StaticKeys:
    async def key_for(self, kid: str) -> jwt.PyJWK:
        keys = {k.key_id: k for k in jwt.PyJWKSet.from_dict(public_jwks()).keys}
        if kid not in keys:
            raise AuthError(f"unknown signing key {kid!r}")
        return keys[kid]


def mint(
    *,
    sub: str = "alice-id",
    scope: str = "openid diary:read",
    roles: tuple[str, ...] = ("user",),
    key: rsa.RSAPrivateKey = private_key,
    kid: str = KID,
    **overrides: Any,  # noqa: ANN401
) -> str:
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": sub,
        "azp": "calorietrack-web",
        "preferred_username": "alice",
        "scope": scope,
        "realm_access": {"roles": list(roles)},
        "iat": now,
        "exp": now + 300,
        **overrides,
    }
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})


verifier = TokenVerifier(ISSUER, AUDIENCE, StaticKeys())
DiaryReader = Annotated[Principal, Security(authenticate, scopes=["diary:read"])]
CatalogAdmin = Annotated[
    Principal, Security(require_role("catalog-admin"), scopes=["catalog:write"])
]


@pytest.mark.anyio
async def test_valid_token_becomes_principal() -> None:
    principal = await verifier.verify(mint(roles=("user", "trusted-service")))
    assert principal.subject == "alice-id"
    assert principal.username == "alice"
    assert principal.client_id == "calorietrack-web"
    assert principal.scopes == {"openid", "diary:read"}
    assert principal.is_trusted_service


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("token", "reason"),
    [
        (mint(aud="someone-else"), "audience"),
        (mint(iss="http://evil/realms/calorietrack"), "issuer"),
        (mint(exp=int(time.time()) - 120), "expired"),
        (mint(key=foreign_key), "signature"),
        (mint(kid="rotated-away"), "unknown signing key"),
        ("not-a-jwt", "malformed"),
    ],
)
async def test_bad_tokens_are_rejected(token: str, reason: str) -> None:
    with pytest.raises(AuthError, match=f"(?i){reason}"):
        await verifier.verify(token)


@pytest.mark.anyio
async def test_hs256_token_signed_with_public_key_is_rejected() -> None:
    public_pem = public_jwks()["keys"][0]["n"]
    forged = jwt.encode(
        {"iss": ISSUER, "aud": AUDIENCE, "sub": "x", "iat": 0, "exp": 2**31},
        public_pem,
        algorithm="HS256",
        headers={"kid": KID},
    )
    with pytest.raises(AuthError):
        await verifier.verify(forged)


@pytest.mark.anyio
async def test_jwks_cache_fetches_once_and_refreshes_on_unknown_kid() -> None:
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=public_jwks())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        cache = JwksCache("http://kc/certs", http, min_refresh_seconds=0)
        await cache.key_for(KID)
        await cache.key_for(KID)
        assert calls == 1
        with pytest.raises(AuthError):
            await cache.key_for("other")
        assert calls == 2


def protected_app() -> FastAPI:
    app = FastAPI()
    app.state.verifier = verifier

    @app.get("/diary/{user_id}")
    async def diary(user_id: str, principal: DiaryReader) -> dict[str, str]:
        ensure_owner(principal, user_id)
        return {"user": user_id}

    @app.post("/products")
    async def products(principal: CatalogAdmin) -> dict[str, str]:
        return {"by": principal.username}

    install_cors(app, ["https://cad.kpi.ua"])
    return app


client = TestClient(protected_app())


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_missing_token_is_401_with_challenge() -> None:
    resp = client.get("/diary/alice-id")
    assert resp.status_code == 401
    assert resp.headers["WWW-Authenticate"].startswith("Bearer")


def test_invalid_token_is_401() -> None:
    resp = client.get("/diary/alice-id", headers=bearer(mint(key=foreign_key)))
    assert resp.status_code == 401
    assert 'error="invalid_token"' in resp.headers["WWW-Authenticate"]


def test_owner_with_scope_is_allowed() -> None:
    assert client.get("/diary/alice-id", headers=bearer(mint())).status_code == 200


def test_missing_scope_is_403_insufficient_scope() -> None:
    resp = client.get("/diary/alice-id", headers=bearer(mint(scope="openid goals:read")))
    assert resp.status_code == 403
    assert 'error="insufficient_scope"' in resp.headers["WWW-Authenticate"]
    assert 'scope="diary:read"' in resp.headers["WWW-Authenticate"]


def test_other_users_data_is_403() -> None:
    assert client.get("/diary/bob-id", headers=bearer(mint())).status_code == 403


def test_trusted_service_may_act_for_any_user() -> None:
    token = mint(roles=("trusted-service",))
    assert client.get("/diary/bob-id", headers=bearer(token)).status_code == 200


def test_scope_without_role_is_403() -> None:
    token = mint(scope="catalog:write")
    assert client.post("/products", headers=bearer(token)).status_code == 403


def test_scope_and_role_is_allowed() -> None:
    token = mint(scope="catalog:write", roles=("catalog-admin",))
    assert client.post("/products", headers=bearer(token)).json() == {"by": "alice"}


def test_cors_preflight_allows_department_site() -> None:
    resp = client.options(
        "/diary/alice-id",
        headers={
            "Origin": "https://cad.kpi.ua",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert resp.status_code == 200
    assert resp.headers["Access-Control-Allow-Origin"] == "https://cad.kpi.ua"
    assert "authorization" in resp.headers["Access-Control-Allow-Headers"].lower()


def test_cors_rejects_other_origins() -> None:
    resp = client.options(
        "/diary/alice-id",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
    )
    assert resp.status_code == 400
    assert "Access-Control-Allow-Origin" not in resp.headers


def test_cors_headers_on_error_responses() -> None:
    resp = client.get("/diary/alice-id", headers={"Origin": "https://cad.kpi.ua"})
    assert resp.status_code == 401
    assert resp.headers["Access-Control-Allow-Origin"] == "https://cad.kpi.ua"


@pytest.mark.anyio
async def test_client_credentials_fetches_caches_and_renews_token() -> None:
    issued: list[str] = []
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            assert b"grant_type=client_credentials" in request.content
            issued.append(f"t{len(issued) + 1}")
            return httpx.Response(200, json={"access_token": issued[-1], "expires_in": 300})
        seen.append(request.headers["Authorization"])
        if seen[-1] == "Bearer t1" and len(seen) > 1:
            return httpx.Response(401)
        return httpx.Response(200, json=[])

    auth = ClientCredentials("http://kc/token", "calorietrack-agents", "secret")
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(base_url="http://gw", transport=transport, auth=auth) as http:
        await http.get("/api/catalog/products")
        await http.get("/api/catalog/products")
    assert issued == ["t1", "t2"]
    assert seen == ["Bearer t1", "Bearer t1", "Bearer t2"]
