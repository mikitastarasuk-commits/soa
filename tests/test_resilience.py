import httpx
import pytest

from calorie_tracker.shared.discovery import (
    ConsulClient,
    ServiceClient,
    ServiceUnavailableError,
)
from calorie_tracker.shared.resilience import BreakerState, CircuitBreaker, RoundRobinBalancer

pytestmark = pytest.mark.anyio


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_round_robin_cycles_through_instances() -> None:
    balancer: RoundRobinBalancer[str] = RoundRobinBalancer()
    picks = [balancer.pick(["a", "b", "c"]) for _ in range(6)]
    assert picks == ["a", "b", "c", "a", "b", "c"]


def test_breaker_opens_after_threshold_and_recovers() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker(failure_threshold=3, reset_timeout=10, clock=clock)
    for _ in range(3):
        assert breaker.allow_request()
        breaker.record_failure()
    assert breaker.state is BreakerState.OPEN
    assert not breaker.allow_request()

    clock.now = 10
    assert breaker.state is BreakerState.HALF_OPEN
    breaker.record_success()
    assert breaker.state is BreakerState.CLOSED


def test_half_open_failure_reopens_immediately() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker(failure_threshold=3, reset_timeout=10, clock=clock)
    for _ in range(3):
        breaker.record_failure()
    clock.now = 11
    assert breaker.allow_request()
    breaker.record_failure()
    assert breaker.state is BreakerState.OPEN


def _consul_entry(instance_id: str, address: str) -> dict:
    return {"Service": {"ID": instance_id, "Address": address, "Port": 8000}}


def _transport(down: set[str], calls: list[str]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "consul":
            return httpx.Response(
                200, json=[_consul_entry("c-1", "10.0.0.1"), _consul_entry("c-2", "10.0.0.2")]
            )
        calls.append(request.url.host)
        if request.url.host in down:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(200, json={"host": request.url.host})

    return httpx.MockTransport(handler)


async def test_client_balances_between_instances_from_consul() -> None:
    calls: list[str] = []
    async with httpx.AsyncClient(transport=_transport(set(), calls)) as http:
        client = ServiceClient("catalog", ConsulClient("http://consul:8500", http), http)
        for _ in range(4):
            await client.request("GET", "/products")
    assert calls == ["10.0.0.1", "10.0.0.2", "10.0.0.1", "10.0.0.2"]


async def test_client_retries_on_another_instance() -> None:
    calls: list[str] = []
    async with httpx.AsyncClient(transport=_transport({"10.0.0.1"}, calls)) as http:
        client = ServiceClient("catalog", ConsulClient("http://consul:8500", http), http)
        resp = await client.request("GET", "/products")
    assert resp.json() == {"host": "10.0.0.2"}
    assert calls == ["10.0.0.1", "10.0.0.2"]


async def test_client_opens_breaker_when_all_instances_down() -> None:
    calls: list[str] = []
    async with httpx.AsyncClient(transport=_transport({"10.0.0.1", "10.0.0.2"}, calls)) as http:
        breaker = CircuitBreaker(failure_threshold=2)
        client = ServiceClient(
            "catalog", ConsulClient("http://consul:8500", http), http, breaker=breaker
        )
        for _ in range(2):
            with pytest.raises(ServiceUnavailableError):
                await client.request("GET", "/products")
        calls.clear()
        with pytest.raises(ServiceUnavailableError, match="OPEN"):
            await client.request("GET", "/products")
    assert calls == []
