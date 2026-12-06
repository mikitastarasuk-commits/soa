"""analytics-service: a CQRS read model and a participant of the AddFoodEntry saga.

It is filled entirely from RabbitMQ events (FoodEntryAdded/Removed/Cancelled,
WeightRecorded), each consumed once through the transactional inbox. Applying a
FoodEntryAdded replies with EntryRecorded through the outbox; an implausible entry
raises, the message is dead-lettered and diary-service compensates. Every entry id is
claimed once in ``applied_entries``: a cancellation undoes what was applied, and a
cancellation that overtakes its FoodEntryAdded leaves a tombstone that blocks it.
"""

from datetime import date, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Security
from pydantic import BaseModel
from sqlalchemy import Date, String, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from calorie_tracker.analytics.domain import ensure_plausible
from calorie_tracker.shared.auth import Principal, authenticate, ensure_owner
from calorie_tracker.shared.db import Base
from calorie_tracker.shared.events import Event, RoutingKey
from calorie_tracker.shared.inbox import consume_once
from calorie_tracker.shared.messaging import Subscription
from calorie_tracker.shared.outbox import add_event
from calorie_tracker.shared.service import (
    Ctx,
    DbSession,
    ServiceContext,
    ServiceDefinition,
    create_app,
)

NUTRIENTS = ("kcal", "protein", "fat", "carbs")


class DailyStats(Base):
    __tablename__ = "daily_stats"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    kcal: Mapped[float] = mapped_column(default=0)
    protein: Mapped[float] = mapped_column(default=0)
    fat: Mapped[float] = mapped_column(default=0)
    carbs: Mapped[float] = mapped_column(default=0)
    entries: Mapped[int] = mapped_column(default=0)


class AppliedEntry(Base):
    """A diary entry seen by analytics; ``revoked`` rows are tombstones of undone entries."""

    __tablename__ = "applied_entries"

    entry_id: Mapped[UUID] = mapped_column(primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64))
    day: Mapped[date] = mapped_column(Date)
    kcal: Mapped[float]
    protein: Mapped[float]
    fat: Mapped[float]
    carbs: Mapped[float]
    revoked: Mapped[bool] = mapped_column(default=False)


class WeightPoint(Base):
    __tablename__ = "weight_history"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    weight_kg: Mapped[float]
    recorded_at: Mapped[datetime]


async def _shift_stats(
    session: AsyncSession, user_id: str, day: date, delta: dict[str, float], count: int
) -> None:
    stmt = insert(DailyStats).values(user_id=user_id, day=day, entries=count, **delta)
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[DailyStats.user_id, DailyStats.day],
            set_={
                **{k: getattr(DailyStats, k) + v for k, v in delta.items()},
                "entries": DailyStats.entries + count,
            },
        )
    )


async def _claim(session: AsyncSession, event: Event, *, revoked: bool) -> bool:
    p = event.payload
    claimed = await session.scalar(
        insert(AppliedEntry)
        .values(
            entry_id=UUID(p["entry_id"]),
            user_id=p["user_id"],
            day=date.fromisoformat(p["date"]),
            revoked=revoked,
            **{k: float(p[k]) for k in NUTRIENTS},
        )
        .on_conflict_do_nothing()
        .returning(AppliedEntry.entry_id)
    )
    return claimed is not None


async def _apply(session: AsyncSession, ctx: ServiceContext, event: Event) -> None:
    p = event.payload
    day = date.fromisoformat(p["date"])
    if not await _claim(session, event, revoked=False):
        return
    stats = await session.get(DailyStats, (p["user_id"], day), with_for_update=True)
    day_kcal = stats.kcal if stats else 0.0
    ensure_plausible(day_kcal, float(p["kcal"]))
    delta = {k: float(p[k]) for k in NUTRIENTS}
    await _shift_stats(session, p["user_id"], day, delta, +1)
    add_event(
        session,
        Event(
            event_type="EntryRecorded",
            routing_key=RoutingKey.ENTRY_RECORDED,
            producer=ctx.producer,
            payload={
                "entry_id": p["entry_id"],
                "saga_id": p.get("saga_id"),
                "user_id": p["user_id"],
                "date": p["date"],
                "day_total_kcal": round(day_kcal + delta["kcal"], 1),
            },
        ),
    )


async def _unapply(session: AsyncSession, event: Event) -> None:
    if await _claim(session, event, revoked=True):
        return
    applied = await session.get(AppliedEntry, UUID(event.payload["entry_id"]), with_for_update=True)
    if applied is None or applied.revoked:
        return
    delta = {k: -getattr(applied, k) for k in NUTRIENTS}
    await _shift_stats(session, applied.user_id, applied.day, delta, -1)
    applied.revoked = True


def subscriptions(ctx: ServiceContext) -> list[Subscription]:
    async def process(session: AsyncSession, event: Event) -> None:
        match event.routing_key:
            case RoutingKey.FOOD_ENTRY_ADDED:
                await _apply(session, ctx, event)
            case RoutingKey.FOOD_ENTRY_REMOVED | RoutingKey.FOOD_ENTRY_CANCELLED:
                await _unapply(session, event)
            case RoutingKey.WEIGHT_RECORDED:
                session.add(
                    WeightPoint(
                        user_id=event.payload["user_id"],
                        weight_kg=event.payload["weight_kg"],
                        recorded_at=event.occurred_at,
                    )
                )

    async def handle(event: Event) -> None:
        if ctx.sessionmaker is None:
            raise RuntimeError("analytics-service has no database")
        await consume_once(ctx.sessionmaker, "analytics.events", event, process)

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


AnalyticsReader = Annotated[Principal, Security(authenticate, scopes=["analytics:read"])]

router = APIRouter(prefix="/stats", tags=["stats"])


@router.get("/{user_id}")
async def stats(  # noqa: PLR0913, PLR0917
    user_id: str,
    ctx: Ctx,
    session: DbSession,
    principal: AnalyticsReader,
    until: date | None = None,
    days: int = Query(default=7, ge=1, le=366),
) -> StatsOut:
    ensure_owner(principal, user_id)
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
        models=[DailyStats, AppliedEntry, WeightPoint],
        uses_outbox=True,
        uses_inbox=True,
        subscriptions=subscriptions,
    )
)
