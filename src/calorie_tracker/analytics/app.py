"""analytics-service: a CQRS read model with daily stats and weight history.

It is filled entirely from RabbitMQ events (FoodEntryAdded/Removed, WeightRecorded).
The consumer is idempotent: ``event_id`` is stored in ``processed_events`` in the
same transaction as the stats update, so at-least-once redelivery never double-counts.
"""

from datetime import date, datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import BaseModel
from sqlalchemy import Date, String, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from calorie_tracker.shared.db import Base, utcnow
from calorie_tracker.shared.events import Event, RoutingKey
from calorie_tracker.shared.messaging import Subscription
from calorie_tracker.shared.service import (
    Ctx,
    DbSession,
    ServiceContext,
    ServiceDefinition,
    create_app,
)


class DailyStats(Base):
    __tablename__ = "daily_stats"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    kcal: Mapped[float] = mapped_column(default=0)
    protein: Mapped[float] = mapped_column(default=0)
    fat: Mapped[float] = mapped_column(default=0)
    carbs: Mapped[float] = mapped_column(default=0)
    entries: Mapped[int] = mapped_column(default=0)


class WeightPoint(Base):
    __tablename__ = "weight_history"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    weight_kg: Mapped[float]
    recorded_at: Mapped[datetime]


class ProcessedEvent(Base):
    __tablename__ = "processed_events"

    event_id: Mapped[UUID] = mapped_column(primary_key=True)
    processed_at: Mapped[datetime] = mapped_column(default=utcnow)
    processed_by: Mapped[str] = mapped_column(String(100))


async def _first_delivery(session: AsyncSession, event: Event, consumer: str) -> bool:
    result = await session.execute(
        insert(ProcessedEvent)
        .values(event_id=event.event_id, processed_by=consumer)
        .on_conflict_do_nothing()
        .returning(ProcessedEvent.event_id)
    )
    return result.scalar() is not None


async def _apply_entry(session: AsyncSession, event: Event, sign: int) -> None:
    p = event.payload
    delta = {k: sign * float(p[k]) for k in ("kcal", "protein", "fat", "carbs")}
    stmt = insert(DailyStats).values(
        user_id=p["user_id"], day=date.fromisoformat(p["date"]), entries=sign, **delta
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[DailyStats.user_id, DailyStats.day],
            set_={
                **{k: getattr(DailyStats, k) + v for k, v in delta.items()},
                "entries": DailyStats.entries + sign,
            },
        )
    )


def subscriptions(ctx: ServiceContext) -> list[Subscription]:
    async def handle(event: Event) -> None:
        async with ctx.session() as session, session.begin():
            if not await _first_delivery(session, event, ctx.producer):
                return
            match event.routing_key:
                case RoutingKey.FOOD_ENTRY_ADDED:
                    await _apply_entry(session, event, +1)
                case RoutingKey.FOOD_ENTRY_REMOVED:
                    await _apply_entry(session, event, -1)
                case RoutingKey.WEIGHT_RECORDED:
                    session.add(
                        WeightPoint(
                            user_id=event.payload["user_id"],
                            weight_kg=event.payload["weight_kg"],
                            recorded_at=event.occurred_at,
                        )
                    )

    return [
        Subscription(
            queue="analytics.events",
            routing_keys=("diary.food_entry.*", RoutingKey.WEIGHT_RECORDED),
            handler=handle,
        )
    ]


class DayStatsOut(BaseModel):
    day: date
    kcal: float
    protein: float
    fat: float
    carbs: float
    entries: int


class StatsOut(BaseModel):
    user_id: str
    days: list[DayStatsOut]
    avg_kcal: float
    weights: list[tuple[datetime, float]]
    served_by: str


router = APIRouter(prefix="/stats", tags=["stats"])


@router.get("/{user_id}")
async def stats(
    user_id: str,
    ctx: Ctx,
    session: DbSession,
    until: date | None = None,
    days: int = Query(default=7, ge=1, le=366),
) -> StatsOut:
    end = until or date.today()  # noqa: DTZ011
    start = end - timedelta(days=days - 1)
    rows = (
        await session.scalars(
            select(DailyStats)
            .where(DailyStats.user_id == user_id, DailyStats.day.between(start, end))
            .order_by(DailyStats.day)
        )
    ).all()
    weights = (
        await session.scalars(
            select(WeightPoint)
            .where(WeightPoint.user_id == user_id)
            .order_by(WeightPoint.recorded_at)
        )
    ).all()
    out = [
        DayStatsOut(
            day=r.day,
            kcal=round(r.kcal, 1),
            protein=round(r.protein, 1),
            fat=round(r.fat, 1),
            carbs=round(r.carbs, 1),
            entries=r.entries,
        )
        for r in rows
    ]
    return StatsOut(
        user_id=user_id,
        days=out,
        avg_kcal=round(sum(d.kcal for d in out) / len(out), 1) if out else 0.0,
        weights=[(w.recorded_at, w.weight_kg) for w in weights],
        served_by=ctx.producer,
    )


app = create_app(
    ServiceDefinition(
        title="analytics-service",
        routers=[router],
        models=[DailyStats, WeightPoint, ProcessedEvent],
        subscriptions=subscriptions,
    )
)
