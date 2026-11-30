"""Service discovery via Consul and calls between services.

Self-registration:
  on startup every instance calls ``PUT /v1/agent/service/register`` with its
  name, unique ID, container IP, port and an HTTP health check. Consul polls
  ``/health`` every 5 s; an instance that stops answering drops out of the
  ``passing`` set. On shutdown the instance deregisters itself.

Client-side discovery:
  ``ServiceClient`` asks Consul for ``/v1/health/service/<name>?passing=true``,
  caches the list for ``cache_ttl`` seconds and picks instances round-robin.
  Requests have a timeout, retries on another instance and a circuit breaker.
"""

import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

from calorie_tracker.shared.config import Settings
from calorie_tracker.shared.resilience import CircuitBreaker, RoundRobinBalancer

log = logging.getLogger(__name__)

HTTP_SERVER_ERROR = 500


@dataclass(frozen=True, slots=True)
class ServiceInstance:
    id: str
    address: str
    port: int

    @property
    def base_url(self) -> str:
        return f"http://{self.address}:{self.port}"


class ConsulClient:
    def __init__(self, base_url: str, http: httpx.AsyncClient) -> None:
        self._base_url = base_url.rstrip("/")
        self._http = http

    async def register(self, settings: Settings, tags: list[str]) -> None:
        url = f"http://{settings.advertise_address}:{settings.service_port}/health"
        payload = {
            "ID": settings.consul_service_id,
            "Name": settings.service_name,
            "Address": settings.advertise_address,
            "Port": settings.service_port,
            "Tags": tags,
            "Meta": {"instance": settings.instance_id},
            "Check": {
                "HTTP": url,
                "Interval": "5s",
                "Timeout": "2s",
                "DeregisterCriticalServiceAfter": "1m",
            },
        }
        resp = await self._http.put(f"{self._base_url}/v1/agent/service/register", json=payload)
        resp.raise_for_status()
        log.info(
            "registered in Consul as %s (%s:%s)",
            settings.consul_service_id,
            settings.advertise_address,
            settings.service_port,
        )

    async def deregister(self, service_id: str) -> None:
        resp = await self._http.put(f"{self._base_url}/v1/agent/service/deregister/{service_id}")
        resp.raise_for_status()
        log.info("deregistered %s from Consul", service_id)

    async def healthy_instances(self, service_name: str) -> list[ServiceInstance]:
        resp = await self._http.get(
            f"{self._base_url}/v1/health/service/{service_name}",
            params={"passing": "true"},
        )
        resp.raise_for_status()
        return [
            ServiceInstance(
                id=entry["Service"]["ID"],
                address=entry["Service"]["Address"],
                port=entry["Service"]["Port"],
            )
            for entry in resp.json()
        ]


class ServiceUnavailableError(Exception):
    """Target service is unavailable: no instances, retries exhausted or breaker open."""


class ServiceClient:
    """HTTP client for another service, addressed by its logical Consul name."""

    def __init__(  # noqa: PLR0913
        self,
        service_name: str,
        consul: ConsulClient,
        http: httpx.AsyncClient,
        *,
        timeout: float = 2.0,
        retries: int = 2,
        cache_ttl: float = 3.0,
        breaker: CircuitBreaker | None = None,
    ) -> None:
        self.service_name = service_name
        self.breaker = breaker or CircuitBreaker()
        self._consul = consul
        self._http = http
        self._timeout = timeout
        self._retries = retries
        self._cache_ttl = cache_ttl
        self._balancer: RoundRobinBalancer[ServiceInstance] = RoundRobinBalancer()
        self._cached: list[ServiceInstance] = []
        self._cached_at = float("-inf")

    async def _instances(self) -> list[ServiceInstance]:
        if time.monotonic() - self._cached_at > self._cache_ttl:
            try:
                self._cached = await self._consul.healthy_instances(self.service_name)
                self._cached_at = time.monotonic()
            except httpx.HTTPError as exc:
                log.warning("Consul lookup for %s failed: %s", self.service_name, exc)
        return self._cached

    def invalidate(self) -> None:
        self._cached_at = float("-inf")

    async def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:  # noqa: ANN401
        if not self.breaker.allow_request():
            raise ServiceUnavailableError(f"circuit breaker for {self.service_name} is OPEN")
        instances = await self._instances()
        if not instances:
            self.breaker.record_failure()
            raise ServiceUnavailableError(f"no healthy instances of {self.service_name}")

        last_error = ""
        for attempt in range(self._retries + 1):
            instance = self._balancer.pick(instances)
            try:
                resp = await self._http.request(
                    method, instance.base_url + path, timeout=self._timeout, **kwargs
                )
            except httpx.TransportError as exc:
                last_error = f"{instance.id}: {exc!r}"
                log.warning("attempt %d to %s failed: %s", attempt + 1, instance.id, exc)
                self.invalidate()
                continue
            if resp.status_code >= HTTP_SERVER_ERROR:
                last_error = f"{instance.id}: HTTP {resp.status_code}"
                continue
            self.breaker.record_success()
            return resp

        self.breaker.record_failure()
        raise ServiceUnavailableError(
            f"{self.service_name} failed after {self._retries + 1} attempts ({last_error}); "
            f"breaker={self.breaker.state}"
        )
