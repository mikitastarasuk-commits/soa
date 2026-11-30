"""Async REST client for the CalorieTrack API, reached through the API gateway.

The function-calling assistant, the MCP server and the A2A agents all use this
one client, so each exposes exactly the same REST operations.
"""

import os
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


class CalorieTrackApi:
    def __init__(self, base_url: str = DEFAULT_GATEWAY, timeout: float = 10.0) -> None:
        self._http = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout)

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
