"""Async REST client for the CalorieTrack API, reached through the API gateway.

The function-calling assistant, the MCP server and the A2A agents all use this
one client, so each exposes exactly the same REST operations.

Since LR5 every endpoint needs a Keycloak access token. The AI layer is a
confidential client (``calorietrack-agents``) and gets its token with the OAuth 2.0
Client Credentials grant; ``ClientCredentials`` fetches, caches and renews it.
"""

import os
import time
from collections.abc import Generator
from datetime import date
from typing import Any

import httpx

DEFAULT_GATEWAY = os.environ.get("CALORIETRACK_GATEWAY", "http://localhost:8088")
MEAL_TYPES = ("BREAKFAST", "LUNCH", "DINNER", "SNACK")


class ApiError(Exception):
    """A CalorieTrack endpoint answered with an error status."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"HTTP {status}: {detail}")
        self.status = status
        self.detail = detail


class ClientCredentials(httpx.Auth):
    """OAuth 2.0 Client Credentials grant as an httpx auth flow.

    The token is cached until shortly before it expires; a 401 from the API
    forces one renewal and a retry.
    """

    requires_response_body = True

    def __init__(self, token_url: str, client_id: str, client_secret: str) -> None:
        self._token_url = token_url
        self._client_id = client_id
        self._client_secret = client_secret
        self._token: str | None = None
        self._expires_at = 0.0

    def _token_request(self) -> httpx.Request:
        return httpx.Request(
            "POST",
            self._token_url,
            data={
                "grant_type": "client_credentials",
                "client_id": self._client_id,
                "client_secret": self._client_secret,
            },
        )

    def _store(self, response: httpx.Response) -> None:
        if response.status_code != httpx.codes.OK:
            raise ApiError(response.status_code, f"token endpoint: {response.text}")
        body = response.json()
        self._token = body["access_token"]
        self._expires_at = time.monotonic() + float(body.get("expires_in", 60)) - 30

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response]:
        if self._token is None or time.monotonic() >= self._expires_at:
            self._store((yield self._token_request()))
        request.headers["Authorization"] = f"Bearer {self._token}"
        response = yield request
        if response.status_code == httpx.codes.UNAUTHORIZED:
            self._store((yield self._token_request()))
            request.headers["Authorization"] = f"Bearer {self._token}"
            yield request


def auth_from_env() -> httpx.Auth | None:
    """Client Credentials from ``OIDC_TOKEN_URL``/``OIDC_CLIENT_ID``/``OIDC_CLIENT_SECRET``."""
    env = os.environ
    token_url = env.get("OIDC_TOKEN_URL")
    client_id = env.get("OIDC_CLIENT_ID")
    if token_url and client_id:
        return ClientCredentials(token_url, client_id, env.get("OIDC_CLIENT_SECRET", ""))
    return None


class CalorieTrackApi:
    def __init__(
        self,
        base_url: str = DEFAULT_GATEWAY,
        timeout: float = 10.0,
        auth: httpx.Auth | None = None,
    ) -> None:
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"), timeout=timeout, auth=auth or auth_from_env()
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _call(self, method: str, path: str, **kwargs: Any) -> Any:  # noqa: ANN401
        resp = await self._http.request(method, path, **kwargs)
        if resp.status_code >= httpx.codes.BAD_REQUEST:
            try:
                detail = resp.json().get("detail", resp.text)
            except ValueError:
                detail = resp.text
            raise ApiError(resp.status_code, str(detail))
        return resp.json() if resp.content else None

    async def search_products(self, query: str) -> list[dict]:
        return await self._call("GET", "/api/catalog/products", params={"q": query})

    async def get_product(self, product_id: str) -> dict:
        return await self._call("GET", f"/api/catalog/products/{product_id}")

    async def create_product(
        self, name: str, kcal: float, protein: float, fat: float, carbs: float
    ) -> dict:
        body = {
            "name": name,
            "per_100g": {"kcal": kcal, "protein": protein, "fat": fat, "carbs": carbs},
        }
        return await self._call("POST", "/api/catalog/products", json=body)

    async def get_diary(self, user_id: str, day: date) -> dict:
        return await self._call("GET", f"/api/diary/diary/{user_id}/{day.isoformat()}")

    async def add_entry(
        self, user_id: str, day: date, product_id: str, meal_type: str, grams: float
    ) -> dict:
        body = {"product_id": product_id, "meal_type": meal_type, "grams": grams}
        return await self._call(
            "POST", f"/api/diary/diary/{user_id}/{day.isoformat()}/entries", json=body
        )

    async def remove_entry(self, entry_id: str) -> None:
        await self._call("DELETE", f"/api/diary/diary/entries/{entry_id}")

    async def get_saga(self, saga_id: str) -> dict:
        return await self._call("GET", f"/api/diary/diary/sagas/{saga_id}")

    async def get_target(self, user_id: str) -> dict:
        return await self._call("GET", f"/api/goals/goals/{user_id}/target")

    async def set_goal(self, user_id: str, goal: dict) -> dict:
        return await self._call("PUT", f"/api/goals/goals/{user_id}", json=goal)

    async def get_stats(self, user_id: str, days: int = 7, until: date | None = None) -> dict:
        params: dict[str, Any] = {"days": days}
        if until:
            params["until"] = until.isoformat()
        return await self._call("GET", f"/api/analytics/stats/{user_id}", params=params)
