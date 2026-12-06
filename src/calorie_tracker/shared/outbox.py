"""Transactional Outbox.

An event is written to the ``outbox`` table in the same transaction as the aggregate
change, so data can never be saved while its event is lost. A background relay picks
unpublished rows (``FOR UPDATE SKIP LOCKED``, safe across replicas) and publishes them
to RabbitMQ. Delivery is at-least-once, so consumers are idempotent.

The event carries the W3C trace context of the transaction that produced it, so the
relay's publish span and the consumer's span join the original request's trace. The
relay also reports the outbox backlog (pending rows, age of the oldest one).
"""

import asyncio
import json
import logging
import time
from datetime import datetime
from uuid import UUID

from aio_pika.exceptions import AMQPError
from opentelemetry.trace import SpanKind
from sqlalchemy import Text, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from calorie_tracker.shared.db import Base, utcnow
from calorie_tracker.shared.events import Event
from calorie_tracker.shared.messaging import Broker
from calorie_tracker.shared.observability import (
    EVENTS_PUBLISHED,
    OUTBOX_OLDEST_AGE,
    OUTBOX_PENDING,
    inject_context,
    message_span,
)

log = logging.getLogger(__name__)

BATCH_SIZE = 50
IDLE_DELAY = 0.5
BACKLOG_INTERVAL = 5.0


class OutboxMessage(Base):
    __tablename__ = "outbox"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    event_id: Mapped[UUID] = mapped_column(unique=True)
    event_type: Mapped[str]
    routing_key: Mapped[str]
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    published_at: Mapped[datetime | None] = mapped_column(default=None, index=True)


def add_event(session: AsyncSession, event: Event) -> None:
    if not event.trace_context:
        event.trace_context = inject_context()
    session.add(
        OutboxMessage(
            event_id=event.event_id,
            event_type=event.event_type,
            routing_key=event.routing_key,
            body=event.model_dump_json(),
        )
    )


async def _publish_batch(sessionmaker: async_sessionmaker[AsyncSession], broker: Broker) -> int:
    async with sessionmaker() as session, session.begin():
        rows = (
            await session.scalars(
                select(OutboxMessage)
                .where(OutboxMessage.published_at.is_(None))
                .order_by(OutboxMessage.id)
                .limit(BATCH_SIZE)
                .with_for_update(skip_locked=True)
            )
        ).all()
        for row in rows:
            carrier = json.loads(row.body).get("trace_context") or {}
            with message_span(
                f"publish {row.event_type}",
                carrier,
                SpanKind.PRODUCER,
                {"messaging.system": "rabbitmq", "messaging.destination.name": row.routing_key},
            ):
                await broker.publish(row.routing_key, row.body, str(row.event_id), row.event_type)
            row.published_at = utcnow()
            EVENTS_PUBLISHED.labels(row.event_type).inc()
        return len(rows)


async def _report_backlog(sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    async with sessionmaker() as session:
        pending, oldest = (
            await session.execute(
                select(func.count(), func.min(OutboxMessage.created_at)).where(
                    OutboxMessage.published_at.is_(None)
                )
            )
        ).one()
    OUTBOX_PENDING.set(pending)
    OUTBOX_OLDEST_AGE.set((utcnow() - oldest).total_seconds() if oldest else 0)


async def run_outbox_relay(sessionmaker: async_sessionmaker[AsyncSession], broker: Broker) -> None:
    log.info("outbox relay started")
    reported_at = 0.0
    while True:
        try:
            if time.monotonic() - reported_at > BACKLOG_INTERVAL:
                await _report_backlog(sessionmaker)
                reported_at = time.monotonic()
            published = await _publish_batch(sessionmaker, broker)
        except (AMQPError, SQLAlchemyError, ConnectionError, RuntimeError) as exc:
            log.warning("outbox relay error, will retry: %s", exc)
            published = 0
        if published == 0:
            await asyncio.sleep(IDLE_DELAY)
