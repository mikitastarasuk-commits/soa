"""Database per service: each service owns its PostgreSQL database and user."""

import asyncio
import logging
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import DateTime, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

log = logging.getLogger(__name__)

SCHEMA_LOCK_ID = 7_000_001


class Base(DeclarativeBase):
    type_annotation_map = {datetime: DateTime(timezone=True)}  # noqa: RUF012


def utcnow() -> datetime:
    return datetime.now(UTC)


def make_engine(url: str) -> AsyncEngine:
    return create_async_engine(url, pool_size=5, pool_pre_ping=True)


def make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def create_schema(
    engine: AsyncEngine, models: Sequence[type[Base]], attempts: int = 30
) -> None:
    """Create the service tables.

    Replicas start concurrently, so DDL runs under a PostgreSQL advisory lock;
    otherwise ``CREATE TABLE`` statements collide.
    """
    for attempt in range(1, attempts + 1):
        try:
            async with engine.begin() as conn:
                await conn.execute(
                    text("SELECT pg_advisory_xact_lock(:id)"), {"id": SCHEMA_LOCK_ID}
                )
                await conn.run_sync(
                    Base.metadata.create_all,
                    tables=[Base.metadata.tables[m.__tablename__] for m in models],
                )
        except (OperationalError, OSError) as exc:
            log.warning("database not ready (%d/%d): %s", attempt, attempts, exc)
            await asyncio.sleep(2)
        else:
            return
    raise RuntimeError("could not initialise database schema")
