"""Client-side load balancing and a circuit breaker (like Ribbon and Hystrix)."""

import time
from collections.abc import Callable, Sequence
from enum import StrEnum


class RoundRobinBalancer[T]:
    """Hand out instances in turn from a list that may change between calls."""

    def __init__(self) -> None:
        self._counter = 0

    def pick(self, instances: Sequence[T]) -> T:
        if not instances:
            raise ValueError("no instances to choose from")
        instance = instances[self._counter % len(instances)]
        self._counter += 1
        return instance


class BreakerState(StrEnum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


class CircuitBreaker:
    """Classic CLOSED -> OPEN -> HALF_OPEN -> CLOSED state machine.

    * CLOSED: requests pass; consecutive failures are counted.
    * OPEN: after ``failure_threshold`` failures in a row requests fail fast
      without touching the broken service.
    * HALF_OPEN: after ``reset_timeout`` seconds one trial request is let through;
      success closes the circuit, failure opens it again.
    """

    def __init__(
        self,
        failure_threshold: int = 3,
        reset_timeout: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._threshold = failure_threshold
        self._reset_timeout = reset_timeout
        self._clock = clock
        self._failures = 0
        self._opened_at = 0.0
        self._state = BreakerState.CLOSED

    @property
    def state(self) -> BreakerState:
        if (
            self._state is BreakerState.OPEN
            and self._clock() - self._opened_at >= self._reset_timeout
        ):
            self._state = BreakerState.HALF_OPEN
        return self._state

    def allow_request(self) -> bool:
        return self.state is not BreakerState.OPEN

    def record_success(self) -> None:
        self._failures = 0
        self._state = BreakerState.CLOSED

    def record_failure(self) -> None:
        self._failures += 1
        if self.state is BreakerState.HALF_OPEN or self._failures >= self._threshold:
            self._state = BreakerState.OPEN
            self._opened_at = self._clock()
