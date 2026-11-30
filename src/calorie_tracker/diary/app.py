"""diary-service (core): the food diary.

Sync: Diary -> Catalog ``GET /products/{id}`` via Consul with round-robin,
a 2 s timeout, retries and a circuit breaker; falls back to the local
FoodSnapshot cache when Catalog is unavailable.
Async: publishes FoodEntryAdded / FoodEntryRemoved / DailyLimitExceeded
(via the outbox) and consumes DailyTargetRecalculated to update CalorieLimit.
"""

from datetime import date, datetime
from typing import Self
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import Date, String, func, select
from sqlalchemy.dialects.postgresql import Insert, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from calorie_tracker.diary.domain import (
    FoodSnapshot,
    MealType,
    NutritionFacts,
    calculate_nutrition,
    should_report_limit_exceeded,
)
from calorie_tracker.shared.db import Base, utcnow
from calorie_tracker.shared.discovery import ServiceUnavailableError
from calorie_tracker.shared.events import Event, RoutingKey
from calorie_tracker.shared.messaging import Subscription
from calorie_tracker.shared.outbox import add_event
from calorie_tracker.shared.service import (
    Ctx,
    DbSession,
    ServiceContext,
    ServiceDefinition,
    create_app,
)

HTTP_NOT_FOUND = 404


class DailyDiary(Base):
    """Aggregate root: one diary per (user_id, date)."""

    __tablename__ = "daily_diaries"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    diary_date: Mapped[date] = mapped_column(Date, primary_key=True)
    limit_exceeded_reported: Mapped[bool] = mapped_column(default=False)


class DiaryEntry(Base):
    __tablename__ = "diary_entries"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    diary_date: Mapped[date] = mapped_column(Date, index=True)
    meal_type: Mapped[str] = mapped_column(String(10))
    product_id: Mapped[UUID]
    product_name: Mapped[str] = mapped_column(String(200))
    grams: Mapped[float]
    kcal: Mapped[float]
    protein: Mapped[float]
    fat: Mapped[float]
    carbs: Mapped[float]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    @property
    def nutrition(self) -> NutritionFacts:
        return NutritionFacts(self.kcal, self.protein, self.fat, self.carbs)


class CalorieLimit(Base):
    """Local copy of DailyTarget.kcal, kept up to date by goals-service events."""

    __tablename__ = "calorie_limits"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kcal: Mapped[int]
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class CachedSnapshot(Base):
    __tablename__ = "food_snapshot_cache"

    product_id: Mapped[UUID] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    kcal: Mapped[float]
    protein: Mapped[float]
    fat: Mapped[float]
    carbs: Mapped[float]
    cached_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class EntryIn(BaseModel):
    product_id: UUID
    meal_type: MealType
    grams: float = Field(gt=0, le=5000)


class Nutrition(BaseModel):
    kcal: float
    protein: float
    fat: float
    carbs: float

    @classmethod
    def of(cls, n: NutritionFacts) -> Self:
        return cls(kcal=n.kcal, protein=n.protein, fat=n.fat, carbs=n.carbs)


class EntryOut(BaseModel):
    id: UUID
    meal_type: str
    product_id: UUID
    product_name: str
    grams: float
    nutrition: Nutrition


class EntryAddedOut(BaseModel):
    entry: EntryOut
    day_totals: Nutrition
    limit_kcal: int | None
    limit_exceeded: bool
    trace: list[str]


class DiaryOut(BaseModel):
    user_id: str
    date: date
    entries: list[EntryOut]
    totals: Nutrition
    limit_kcal: int | None
    remaining_kcal: float | None
    served_by: str


def _entry_out(e: DiaryEntry) -> EntryOut:
    return EntryOut(
        id=e.id,
        meal_type=e.meal_type,
        product_id=e.product_id,
        product_name=e.product_name,
        grams=e.grams,
        nutrition=Nutrition.of(e.nutrition),
    )


async def fetch_snapshot(ctx: ServiceContext, product_id: UUID) -> tuple[FoodSnapshot, str]:
    """Fetch a FoodSnapshot from catalog-service, falling back to the local cache."""
    try:
        resp = await ctx.client("catalog").request("GET", f"/products/{product_id}")
    except ServiceUnavailableError as exc:
        async with ctx.session() as session:
            cached = await session.get(CachedSnapshot, product_id)
        if cached is None:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, f"catalog unavailable: {exc}"
            ) from exc
        snapshot = FoodSnapshot(
            str(cached.product_id),
            cached.name,
            NutritionFacts(cached.kcal, cached.protein, cached.fat, cached.carbs),
        )
        return snapshot, f"fallback: local FoodSnapshot cache ({exc})"

    if resp.status_code == HTTP_NOT_FOUND:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "product not found in catalog")
    resp.raise_for_status()
    data = resp.json()
    per100 = data["per_100g"]
    snapshot = FoodSnapshot(
        data["id"],
        data["name"],
        NutritionFacts(per100["kcal"], per100["protein"], per100["fat"], per100["carbs"]),
    )
    return snapshot, f"HTTP/1.1 GET {resp.request.url} -> catalog {data['served_by']}"


async def _day_totals(session: AsyncSession, user_id: str, day: date) -> NutritionFacts:
    row = (
        await session.execute(
            select(
                func.coalesce(func.sum(DiaryEntry.kcal), 0),
                func.coalesce(func.sum(DiaryEntry.protein), 0),
                func.coalesce(func.sum(DiaryEntry.fat), 0),
                func.coalesce(func.sum(DiaryEntry.carbs), 0),
            ).where(DiaryEntry.user_id == user_id, DiaryEntry.diary_date == day)
        )
    ).one()
    return NutritionFacts(*(float(v) for v in row)).rounded()


async def _limit(session: AsyncSession, user_id: str) -> int | None:
    row = await session.get(CalorieLimit, user_id)
    return row.kcal if row else None


def _cache_upsert(snapshot: FoodSnapshot) -> Insert:
    n = snapshot.per_100g
    values = {
        "name": snapshot.name,
        "kcal": n.kcal,
        "protein": n.protein,
        "fat": n.fat,
        "carbs": n.carbs,
    }
    stmt = insert(CachedSnapshot).values(product_id=UUID(snapshot.product_id), **values)
    return stmt.on_conflict_do_update(
        index_elements=[CachedSnapshot.product_id], set_={**values, "cached_at": utcnow()}
    )


router = APIRouter(prefix="/diary", tags=["diary"])


@router.get("/{user_id}/{day}")
async def get_diary(user_id: str, day: date, ctx: Ctx, session: DbSession) -> DiaryOut:
    entries = (
        await session.scalars(
            select(DiaryEntry)
            .where(DiaryEntry.user_id == user_id, DiaryEntry.diary_date == day)
            .order_by(DiaryEntry.created_at)
        )
    ).all()
    totals = await _day_totals(session, user_id, day)
    limit = await _limit(session, user_id)
    return DiaryOut(
        user_id=user_id,
        date=day,
        entries=[_entry_out(e) for e in entries],
        totals=Nutrition.of(totals),
        limit_kcal=limit,
        remaining_kcal=None if limit is None else round(limit - totals.kcal, 1),
        served_by=ctx.producer,
    )


@router.post("/{user_id}/{day}/entries", status_code=status.HTTP_201_CREATED)
async def add_entry(
    user_id: str, day: date, body: EntryIn, ctx: Ctx, session: DbSession
) -> EntryAddedOut:
    trace = [f"gateway -> diary {ctx.producer}"]
    snapshot, how = await fetch_snapshot(ctx, body.product_id)
    trace.append(how)

    async with session.begin():
        await session.execute(
            insert(DailyDiary).values(user_id=user_id, diary_date=day).on_conflict_do_nothing()
        )
        diary = await session.get(DailyDiary, (user_id, day), with_for_update=True)
        assert diary is not None  # noqa: S101
        before = await _day_totals(session, user_id, day)
        nutrition = calculate_nutrition(snapshot, body.grams)
        entry = DiaryEntry(
            id=uuid4(),
            user_id=user_id,
            diary_date=day,
            meal_type=body.meal_type,
            product_id=UUID(snapshot.product_id),
            product_name=snapshot.name,
            grams=body.grams,
            kcal=nutrition.kcal,
            protein=nutrition.protein,
            fat=nutrition.fat,
            carbs=nutrition.carbs,
        )
        session.add(entry)
        await session.execute(_cache_upsert(snapshot))
        after = (before + nutrition).rounded()
        limit = await _limit(session, user_id)

        add_event(
            session,
            Event(
                event_type="FoodEntryAdded",
                routing_key=RoutingKey.FOOD_ENTRY_ADDED,
                producer=ctx.producer,
                payload={
                    "entry_id": str(entry.id),
                    "user_id": user_id,
                    "date": day.isoformat(),
                    "meal_type": body.meal_type,
                    "product_id": snapshot.product_id,
                    "product_name": snapshot.name,
                    "grams": body.grams,
                    "kcal": nutrition.kcal,
                    "protein": nutrition.protein,
                    "fat": nutrition.fat,
                    "carbs": nutrition.carbs,
                },
            ),
        )
        trace.append("outbox: FoodEntryAdded (same DB transaction)")
        if should_report_limit_exceeded(diary.limit_exceeded_reported, after.kcal, limit):
            diary.limit_exceeded_reported = True
            add_event(
                session,
                Event(
                    event_type="DailyLimitExceeded",
                    routing_key=RoutingKey.DAILY_LIMIT_EXCEEDED,
                    producer=ctx.producer,
                    payload={
                        "user_id": user_id,
                        "date": day.isoformat(),
                        "total_kcal": after.kcal,
                        "limit_kcal": limit,
                    },
                ),
            )
            trace.append("outbox: DailyLimitExceeded")

    return EntryAddedOut(
        entry=_entry_out(entry),
        day_totals=Nutrition.of(after),
        limit_kcal=limit,
        limit_exceeded=limit is not None and after.kcal > limit,
        trace=trace,
    )


@router.delete("/entries/{entry_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_entry(entry_id: UUID, ctx: Ctx, session: DbSession) -> Response:
    async with session.begin():
        entry = await session.get(DiaryEntry, entry_id, with_for_update=True)
        if entry is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "entry not found")
        await session.delete(entry)
        add_event(
            session,
            Event(
                event_type="FoodEntryRemoved",
                routing_key=RoutingKey.FOOD_ENTRY_REMOVED,
                producer=ctx.producer,
                payload={
                    "entry_id": str(entry.id),
                    "user_id": entry.user_id,
                    "date": entry.diary_date.isoformat(),
                    "kcal": entry.kcal,
                    "protein": entry.protein,
                    "fat": entry.fat,
                    "carbs": entry.carbs,
                },
            ),
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def subscriptions(ctx: ServiceContext) -> list[Subscription]:
    async def on_target_recalculated(event: Event) -> None:
        p = event.payload
        async with ctx.session() as session, session.begin():
            await session.execute(
                insert(CalorieLimit)
                .values(user_id=p["user_id"], kcal=p["kcal"])
                .on_conflict_do_update(
                    index_elements=[CalorieLimit.user_id],
                    set_={"kcal": p["kcal"], "updated_at": utcnow()},
                )
            )

    return [
        Subscription(
            queue="diary.goal-events",
            routing_keys=(RoutingKey.DAILY_TARGET_RECALCULATED,),
            handler=on_target_recalculated,
        )
    ]


app = create_app(
    ServiceDefinition(
        title="diary-service",
        routers=[router],
        models=[DailyDiary, DiaryEntry, CalorieLimit, CachedSnapshot],
        uses_outbox=True,
        subscriptions=subscriptions,
    )
)
