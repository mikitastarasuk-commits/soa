#!/usr/bin/env python3
"""Steady authenticated traffic through the gateway for the observability demo.

Each tick picks a weighted operation (catalog search, diary read, entry add, goal
read, stats) for one of several users. A Client Credentials token of the AI agents
client is used, so the traffic passes the LR5 checks.

Usage::

    uv run python scripts/load.py --rps 8 --duration 600
"""

import argparse
import asyncio
import random
import sys
import time
import uuid
from datetime import date

import httpx

GATEWAY = "http://localhost:8088"
KEYCLOAK_ENDPOINT = "http://localhost:8180/realms/calorietrack/protocol/openid-connect/token"
SEED_NAMESPACE = uuid.UUID("6f1c1d5e-1a3b-4d2a-9a51-1b6a0f6c2c10")
PRODUCTS = ["Вівсянка", "Банан", "Куряче філе", "Гречка", "Рис білий", "Яйце куряче"]
QUERIES = ["а", "о", "ку", "гре", "ба", "ри"]
USERS = [f"load-user-{n}" for n in range(1, 6)]
rng = random.SystemRandom()
GOAL = {
    "sex": "MALE",
    "age": 30,
    "height_cm": 178,
    "weight_kg": 76,
    "activity_level": 1.4,
    "goal_type": "MAINTAIN",
    "rate_kg_per_week": 0,
}


async def token(http: httpx.AsyncClient) -> str:
    resp = await http.post(
        KEYCLOAK_ENDPOINT,
        data={
            "grant_type": "client_credentials",
            "client_id": "calorietrack-agents",
            "client_secret": "agents-secret",
        },
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def operation(user: str) -> tuple[str, str, dict | None]:
    today = date.today().isoformat()  # noqa: DTZ011
    product = str(uuid.uuid5(SEED_NAMESPACE, rng.choice(PRODUCTS)))
    choices = [
        (35, ("GET", f"/api/catalog/products?q={rng.choice(QUERIES)}", None)),
        (20, ("GET", f"/api/diary/diary/{user}/{today}", None)),
        (
            15,
            (
                "POST",
                f"/api/diary/diary/{user}/{today}/entries",
                {"product_id": product, "meal_type": "SNACK", "grams": rng.randint(30, 200)},
            ),
        ),
        (15, ("GET", f"/api/goals/goals/{user}/target", None)),
        (15, ("GET", f"/api/analytics/stats/{user}?days=7", None)),
    ]
    weights = [w for w, _ in choices]
    return rng.choices([op for _, op in choices], weights)[0]


async def main() -> None:
    parser = argparse.ArgumentParser(description="CalorieTrack load generator")
    parser.add_argument("--rps", type=float, default=8)
    parser.add_argument("--duration", type=float, default=300)
    args = parser.parse_args()

    async with httpx.AsyncClient(base_url=GATEWAY, timeout=15) as http:
        access = await token(http)
        refreshed = time.monotonic()
        headers = {"Authorization": f"Bearer {access}"}
        for user in USERS:
            await http.put(f"/api/goals/goals/{user}", json=GOAL, headers=headers)

        stats: dict[int, int] = {}

        async def fire(method: str, path: str, body: dict | None) -> None:
            try:
                resp = await http.request(method, path, json=body, headers=headers)
                stats[resp.status_code] = stats.get(resp.status_code, 0) + 1
            except httpx.HTTPError:
                stats[0] = stats.get(0, 0) + 1

        started = time.monotonic()
        tasks: set[asyncio.Task[None]] = set()
        while time.monotonic() - started < args.duration:
            if time.monotonic() - refreshed > 600:  # noqa: PLR2004
                headers["Authorization"] = f"Bearer {await token(http)}"
                refreshed = time.monotonic()
            task = asyncio.create_task(fire(*operation(rng.choice(USERS))))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
            await asyncio.sleep(1 / args.rps)
        await asyncio.gather(*tasks)
        sys.stdout.write(f"status counts: {dict(sorted(stats.items()))}\n")


if __name__ == "__main__":
    asyncio.run(main())
