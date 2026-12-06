"""JWT bearer authentication and OAuth 2.0 scope authorization for the services.

Keycloak issues the tokens: people sign in with the Authorization Code grant and
PKCE (client ``calorietrack-web``), the AI agents use the Client Credentials grant
(client ``calorietrack-agents``). Every service verifies a token on its own (Zero
Trust: being inside the docker network grants nothing): the RS256 signature
against the realm JWKS, the issuer, the ``calorietrack-api`` audience and the expiry.
An endpoint then checks three levels of authorization:

1. the OAuth scope of the resource (``diary:write``, ``catalog:read``, ...);
2. a realm role where one is required (``catalog-admin`` to change the catalog);
3. ownership: a user reaches only their own data, unless the caller holds the
   ``trusted-service`` role (the AI agents acting for a user).
"""

import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Any, Protocol

import httpx
import jwt
from fastapi import HTTPException, Request, Security, status
from fastapi.security import OAuth2AuthorizationCodeBearer, SecurityScopes

from calorie_tracker.shared.observability import AUTH_DENIED

DEFAULT_ISSUER = "http://localhost:8180/realms/calorietrack"
DEFAULT_AUDIENCE = "calorietrack-api"
TRUSTED_SERVICE_ROLE = "trusted-service"
CATALOG_ADMIN_ROLE = "catalog-admin"
CLOCK_SKEW_SECONDS = 30

SCOPES = {
    "catalog:read": "Read the product catalog",
    "catalog:write": "Create and change catalog products",
    "diary:read": "Read the food diary",
    "diary:write": "Add and remove diary entries",
    "goals:read": "Read goals and the daily target",
    "goals:write": "Set goals and record weight",
    "analytics:read": "Read intake statistics",
}

_public_issuer = os.environ.get("OIDC_ISSUER", DEFAULT_ISSUER).rstrip("/")
oauth2_scheme = OAuth2AuthorizationCodeBearer(
    authorizationUrl=f"{_public_issuer}/protocol/openid-connect/auth",
    tokenUrl=f"{_public_issuer}/protocol/openid-connect/token",
    scopes=SCOPES,
    auto_error=False,
)


@dataclass(frozen=True, slots=True)
class Principal:
    """The caller behind a verified access token."""

    subject: str
    username: str
    client_id: str
    scopes: frozenset[str]
    roles: frozenset[str]
    token: str

    @property
    def is_trusted_service(self) -> bool:
        return TRUSTED_SERVICE_ROLE in self.roles

    def authorization_header(self) -> dict[str, str]:
        """Header that relays this token to the next service in a call chain."""
        return {"Authorization": f"Bearer {self.token}"}


class AuthError(Exception):
    """The token is missing or fails verification (HTTP 401)."""


class KeySource(Protocol):
    async def key_for(self, kid: str) -> jwt.PyJWK: ...


class JwksCache:
    """Signing keys of the realm, fetched from the JWKS endpoint and cached.

    An unknown ``kid`` triggers a refresh, so a key rotation in Keycloak is picked
    up without a restart; refreshes are throttled so forged ``kid`` values cannot
    flood the authorization server.
    """

    def __init__(
        self,
        url: str,
        http: httpx.AsyncClient,
        ttl_seconds: float = 300,
        min_refresh_seconds: float = 10,
    ) -> None:
        self._url = url
        self._http = http
        self._ttl = ttl_seconds
        self._min_refresh = min_refresh_seconds
        self._keys: dict[str, jwt.PyJWK] = {}
        self._fetched_at = float("-inf")

    async def _refresh(self) -> None:
        resp = await self._http.get(self._url, timeout=5)
        resp.raise_for_status()
        jwk_set = jwt.PyJWKSet.from_dict(resp.json())
        self._keys = {key.key_id: key for key in jwk_set.keys if key.key_id}
        self._fetched_at = time.monotonic()

    async def key_for(self, kid: str) -> jwt.PyJWK:
        age = time.monotonic() - self._fetched_at
        if age > self._ttl or (kid not in self._keys and age > self._min_refresh):
            try:
                await self._refresh()
            except (httpx.HTTPError, jwt.PyJWKSetError) as exc:
                if not self._keys:
                    raise AuthError(f"signing keys unavailable: {exc}") from exc
        if kid not in self._keys:
            raise AuthError(f"unknown signing key {kid!r}")
        return self._keys[kid]


class TokenVerifier:
    """Checks an access token and turns it into a ``Principal``."""

    def __init__(self, issuer: str, audience: str, keys: KeySource) -> None:
        self._issuer = issuer
        self._audience = audience
        self._keys = keys

    async def verify(self, token: str) -> Principal:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise AuthError(f"malformed token: {exc}") from exc
        kid = header.get("kid")
        if not kid:
            raise AuthError("token has no key id")
        key = await self._keys.key_for(kid)
        try:
            claims = jwt.decode(
                token,
                key=key,
                algorithms=["RS256"],
                audience=self._audience,
                issuer=self._issuer,
                leeway=CLOCK_SKEW_SECONDS,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as exc:
            raise AuthError(str(exc)) from exc
        return _principal(claims, token)


def _principal(claims: dict[str, Any], token: str) -> Principal:
    realm_access = claims.get("realm_access") or {}
    return Principal(
        subject=claims["sub"],
        username=claims.get("preferred_username", claims["sub"]),
        client_id=claims.get("azp", ""),
        scopes=frozenset(str(claims.get("scope", "")).split()),
        roles=frozenset(realm_access.get("roles", [])),
        token=token,
    )


def _unauthorized(detail: str) -> HTTPException:
    AUTH_DENIED.labels("invalid_token").inc()
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        detail,
        headers={"WWW-Authenticate": f'Bearer error="invalid_token", error_description="{detail}"'},
    )


def _forbidden(detail: str, scopes: list[str] | None = None) -> HTTPException:
    AUTH_DENIED.labels("insufficient_scope" if scopes else "forbidden").inc()
    challenge = 'Bearer error="insufficient_scope"'
    if scopes:
        challenge += f', scope="{" ".join(scopes)}"'
    return HTTPException(status.HTTP_403_FORBIDDEN, detail, headers={"WWW-Authenticate": challenge})


async def authenticate(
    request: Request,
    security_scopes: SecurityScopes,
    token: Annotated[str | None, Security(oauth2_scheme)],
) -> Principal:
    """FastAPI dependency: a verified caller holding every scope the endpoint requires."""
    verifier: TokenVerifier | None = getattr(request.app.state, "verifier", None)
    if verifier is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "authentication is not configured")
    if not token:
        AUTH_DENIED.labels("missing_token").inc()
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "bearer token required",
            headers={"WWW-Authenticate": 'Bearer realm="calorietrack"'},
        )
    try:
        principal = await verifier.verify(token)
    except AuthError as exc:
        raise _unauthorized(str(exc)) from exc
    missing = sorted(set(security_scopes.scopes) - principal.scopes)
    if missing:
        raise _forbidden(f"missing scope: {' '.join(missing)}", security_scopes.scopes)
    return principal


def require_role(role: str) -> Callable[[Principal], Awaitable[Principal]]:
    """Dependency factory for endpoints that also need a realm role."""

    async def check(principal: Annotated[Principal, Security(authenticate)]) -> Principal:
        if role not in principal.roles:
            raise _forbidden(f"role {role!r} required")
        return principal

    return check


def ensure_owner(principal: Principal, user_id: str) -> None:
    """A user may only touch their own data; trusted services may act for anyone."""
    if principal.subject != user_id and not principal.is_trusted_service:
        raise _forbidden("access to another user's data is denied")
