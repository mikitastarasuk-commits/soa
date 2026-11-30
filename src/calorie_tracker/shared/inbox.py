"""Transactional Inbox.

Every consumed message is recorded in the ``inbox`` table in the same transaction
as its side effects, keyed by the event id. A redelivered message finds its id
already there and is skipped, which turns at-least-once delivery into
effectively-once processing. When the handler raises, its transaction is rolled
back, the failure is recorded in a separate transaction and the error is re-raised
so the broker dead-letters the message.
"""

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from uuid import UUID

from sqlalchemy import String, Text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from calorie_tracker.shared.db import Base, utcnow
from calorie_tracker.shared.events import Event

log = logging.getLogger(__name__)

type InboxHandler = Callable[[AsyncSession, Event], Awaitable[None]]


class InboxMessage(Base):
    __tablename__ = "inbox"

    event_id: Mapped[UUID] = mapped_column(primary_key=True)
    event_type: Mapped[str] = mapped_column(String(100))
    routing_key: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20))
    error: Mapped[str | None] = mapped_column(Text, default=None)
    consumer: Mapped[str] = mapped_column(String(100))
    received_at: Mapped[datetime] = mapped_column(default=utcnow)


def _row(event: Event, consumer: str, status: str, error: str | None = None) -> dict:
    return {
        "event_id": event.event_id,
        "event_type": event.event_type,
        "routing_key": event.routing_key,
        "body": event.model_dump_json(),
        "status": status,
        "error": error,
        "consumer": consumer,
    }


async def consume_once(
    sessionmaker: async_sessionmaker[AsyncSession],
    consumer: str,
    event: Event,
    handler: InboxHandler,
) -> bool:
    """Run ``handler`` once per event id; return False for a duplicate delivery."""
    try:
        async with sessionmaker() as session, session.begin():
            inserted = await session.scalar(
                insert(InboxMessage)
                .values(_row(event, consumer, "PROCESSED"))
                .on_conflict_do_nothing()
                .returning(InboxMessage.event_id)
            )
            if inserted is None:
                log.info("duplicate %s id=%s skipped", event.event_type, event.event_id)
                return False
            await handler(session, event)
    except Exception as exc:
        async with sessionmaker() as session, session.begin():
            await session.execute(
                insert(InboxMessage)
                .values(_row(event, consumer, "FAILED", f"{type(exc).__name__}: {exc}"))
                .on_conflict_do_nothing()
            )
        raise
    return True
