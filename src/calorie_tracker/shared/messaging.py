"""Asynchronous communication over RabbitMQ (topic exchange).

* Producers publish persistent messages with publisher confirms to the durable
  topic exchange ``calorietrack.events``.
* Each consumer service owns a durable queue bound to the routing keys it needs.
  Several instances of one consumer share the queue and RabbitMQ hands messages
  out in turn (competing consumers).
* A message that fails processing is rejected without requeue and is routed by the
  ``calorietrack.dlx`` exchange to ``<queue>.dlq`` and to any other queue bound to
  that dead-letter key, such as a saga orchestrator waiting for failures.
* Each consumed message continues the producer's trace (consumer span) and its
  replication lag (now minus ``occurred_at``) goes to Prometheus.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime

import aio_pika
from aio_pika.abc import (
    AbstractChannel,
    AbstractExchange,
    AbstractIncomingMessage,
    AbstractRobustConnection,
)
from aio_pika.exceptions import AMQPConnectionError
from opentelemetry.trace import SpanKind, StatusCode

from calorie_tracker.shared.events import DEAD_LETTER_EXCHANGE, EXCHANGE, Event
from calorie_tracker.shared.observability import EVENT_LAG, EVENTS_CONSUMED, message_span

log = logging.getLogger(__name__)

type EventHandler = Callable[[Event], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class Subscription:
    queue: str
    routing_keys: tuple[str, ...]
    handler: EventHandler
    source: str = EXCHANGE


def _exchange_type(name: str) -> aio_pika.ExchangeType:
    return (
        aio_pika.ExchangeType.DIRECT
        if name == DEAD_LETTER_EXCHANGE
        else aio_pika.ExchangeType.TOPIC
    )


def _death_reason(message: AbstractIncomingMessage) -> str | None:
    deaths = message.headers.get("x-death")
    if not isinstance(deaths, list) or not deaths:
        return None
    first = deaths[0]
    return f"{first.get('reason')} from {first.get('queue')}" if isinstance(first, dict) else None


class Broker:
    def __init__(self, url: str, instance: str) -> None:
        self._url = url
        self._instance = instance
        self._connection: AbstractRobustConnection | None = None
        self._channel: AbstractChannel | None = None
        self._exchange: AbstractExchange | None = None

    async def connect(self, attempts: int = 30) -> None:
        for attempt in range(1, attempts + 1):
            try:
                self._connection = await aio_pika.connect_robust(self._url)
                break
            except (AMQPConnectionError, OSError) as exc:
                log.warning("RabbitMQ not ready (%d/%d): %s", attempt, attempts, exc)
                await asyncio.sleep(2)
        else:
            raise RuntimeError("could not connect to RabbitMQ")
        self._channel = await self._connection.channel(publisher_confirms=True)
        self._exchange = await self._channel.declare_exchange(
            EXCHANGE, aio_pika.ExchangeType.TOPIC, durable=True
        )
        await self._channel.declare_exchange(
            DEAD_LETTER_EXCHANGE, aio_pika.ExchangeType.DIRECT, durable=True
        )
        log.info("connected to RabbitMQ, exchange=%s", EXCHANGE)

    async def publish(self, routing_key: str, body: str, event_id: str, event_type: str) -> None:
        if self._exchange is None:
            raise RuntimeError("broker is not connected")
        message = aio_pika.Message(
            body=body.encode(),
            content_type="application/json",
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            message_id=event_id,
            type=event_type,
            app_id=self._instance,
        )
        await self._exchange.publish(message, routing_key=routing_key)
        log.info("published %s [%s] id=%s", event_type, routing_key, event_id)

    async def subscribe(self, sub: Subscription, prefetch: int = 10) -> None:
        if self._connection is None:
            raise RuntimeError("broker is not connected")
        channel = await self._connection.channel()
        await channel.set_qos(prefetch_count=prefetch)
        exchange = await channel.declare_exchange(
            sub.source, _exchange_type(sub.source), durable=True
        )
        dlx = await channel.declare_exchange(
            DEAD_LETTER_EXCHANGE, aio_pika.ExchangeType.DIRECT, durable=True
        )
        dlq = await channel.declare_queue(f"{sub.queue}.dlq", durable=True)
        await dlq.bind(dlx, routing_key=sub.queue)
        queue = await channel.declare_queue(
            sub.queue,
            durable=True,
            arguments={
                "x-dead-letter-exchange": DEAD_LETTER_EXCHANGE,
                "x-dead-letter-routing-key": sub.queue,
            },
        )
        for key in sub.routing_keys:
            await queue.bind(exchange, routing_key=key)

        async def on_message(message: AbstractIncomingMessage) -> None:
            async with message.process(requeue=False):
                event = Event.model_validate_json(message.body)
                lag = (datetime.now(UTC) - event.occurred_at).total_seconds()
                attributes = {
                    "messaging.system": "rabbitmq",
                    "messaging.destination.name": sub.queue,
                    "messaging.message.id": str(event.event_id),
                    "calorietrack.producer": event.producer,
                }
                with message_span(
                    f"consume {event.event_type}",
                    event.trace_context,
                    SpanKind.CONSUMER,
                    attributes,
                ) as span:
                    log.info(
                        "consumed %s from %s (producer=%s, id=%s, lag=%.3fs%s)",
                        event.event_type,
                        sub.queue,
                        event.producer,
                        event.event_id,
                        lag,
                        f", dead-lettered: {reason}" if (reason := _death_reason(message)) else "",
                    )
                    EVENT_LAG.labels(sub.queue, event.event_type).observe(max(lag, 0))
                    try:
                        await sub.handler(event)
                    except Exception as exc:
                        span.record_exception(exc)
                        span.set_status(StatusCode.ERROR, str(exc))
                        EVENTS_CONSUMED.labels(sub.queue, event.event_type, "failed").inc()
                        raise
                    EVENTS_CONSUMED.labels(sub.queue, event.event_type, "ok").inc()

        await queue.consume(on_message)
        log.info("consuming queue %s bound to %s", sub.queue, ", ".join(sub.routing_keys))

    async def close(self) -> None:
        if self._connection is not None:
            await self._connection.close()
