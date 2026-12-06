"""diary-service (core): the food diary and orchestrator of the AddFoodEntry saga.

Sync: Diary -> Catalog ``GET /products/{id}`` via Consul with round-robin,
a 2 s timeout, retries and a circuit breaker; falls back to the local
FoodSnapshot cache when Catalog is unavailable.
Async: adding an entry starts a saga (see ``diary.saga``); the service consumes
analytics replies, dead-lettered analytics messages and DailyTargetRecalculated,
each through the transactional inbox.
"""

from datetime import date, datetime
from typing import Annotated, Self
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Response, Security, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import Insert, insert
from sqlalchemy.ext.asyncio import AsyncSession

from calorie_tracker.diary import saga
from calorie_tracker.diary.domain import (
    EntryStatus,
    FoodSnapshot,
    MealType,
    NutritionFacts,
    calculate_nutrition,
)
from calorie_tracker.diary.models import (
    CachedSnapshot,
    CalorieLimit,
    DailyDiary,
    DiaryEntry,
    Saga,
    SagaLogEntry,
)
from calorie_tracker.shared.auth import Principal, authenticate, ensure_owner
from calorie_tracker.shared.db import utcnow
from calorie_tracker.shared.discovery import ServiceUnavailableError
from calorie_tracker.shared.events import DEAD_LETTER_EXCHANGE, Event, RoutingKey
from calorie_tracker.shared.inbox import InboxHandler, consume_once
from calorie_tracker.shared.messaging import EventHandler, Subscription
from calorie_tracker.shared.outbox import add_event
from calorie_tracker.shared.service import (
    Ctx,
    DbSession,
    ServiceContext,
    ServiceDefinition,
    create_app,
)

HTTP_NOT_FOUND = 404
ANALYTICS_QUEUE = "analytics.events"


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
    status: str
    nutrition: Nutrition


class EntryAcceptedOut(BaseModel):
    entry: EntryOut
    saga_id: UUID
    saga_url: str
    trace: list[str]


class DiaryOut(BaseModel):
    user_id: str
    date: date
    entries: list[EntryOut]
    totals: Nutrition
    limit_kcal: int | None
    remaining_kcal: float | None
    served_by: str


class SagaLogOut(BaseModel):
    at: datetime
    step: str
    detail: str | None
    actor: str


class SagaOut(BaseModel):
    id: UUID
    saga_type: str
    entry_id: UUID
    status: str
    reason: str | None
    deadline: datetime
    log: list[SagaLogOut]


def _entry_out(e: DiaryEntry) -> EntryOut:
    return EntryOut(
        id=e.id,
        meal_type=e.meal_type,
        product_id=e.product_id,
        product_name=e.product_name,
        grams=e.grams,
        status=e.status,
        nutrition=Nutrition.of(e.nutrition),
    )


async def fetch_snapshot(
    ctx: ServiceContext, product_id: UUID, principal: Principal
) -> tuple[FoodSnapshot, str]:
    """Fetch a FoodSnapshot from catalog-service, falling back to the local cache.

    The caller's access token is relayed to catalog, which checks ``catalog:read``.
    """
    try:
        resp = await ctx.client("catalog").request(
            "GET", f"/products/{product_id}", headers=principal.authorization_header()
        )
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
    if resp.status_code in {status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN}:
        raise HTTPException(resp.status_code, f"catalog refused: {resp.json().get('detail')}")
    resp.raise_for_status()
    data = resp.json()
    per100 = data["per_100g"]
    snapshot = FoodSnapshot(
        data["id"],
        data["name"],
        NutritionFacts(per100["kcal"], per100["protein"], per100["fat"], per100["carbs"]),
    )
    return snapshot, (
        f"HTTP/1.1 GET {resp.request.url} (Bearer relayed) -> catalog {data['served_by']}"
    )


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


DiaryReader = Annotated[Principal, Security(authenticate, scopes=["diary:read"])]
DiaryWriter = Annotated[Principal, Security(authenticate, scopes=["diary:write"])]

router = APIRouter(prefix="/diary", tags=["diary"])


@router.get("/sagas/{saga_id}")
async def get_saga(saga_id: UUID, session: DbSession, principal: DiaryReader) -> SagaOut:
    found = await session.get(Saga, saga_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "saga not found")
    entry = await session.get(DiaryEntry, found.entry_id)
    if entry is not None:
        ensure_owner(principal, entry.user_id)
    elif not principal.is_trusted_service:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "saga not found")
    entries = (
        await session.scalars(
            select(SagaLogEntry).where(SagaLogEntry.saga_id == saga_id).order_by(SagaLogEntry.id)
        )
    ).all()
    return SagaOut(
        id=found.id,
        saga_type=found.saga_type,
        entry_id=found.entry_id,
        status=found.status,
        reason=found.reason,
        deadline=found.deadline,
        log=[SagaLogOut(at=e.at, step=e.step, detail=e.detail, actor=e.actor) for e in entries],
    )


@router.get("/{user_id}/{day}")
async def get_diary(
    user_id: str, day: date, ctx: Ctx, session: DbSession, principal: DiaryReader
) -> DiaryOut:
    ensure_owner(principal, user_id)
    entries = (
        await session.scalars(
            select(DiaryEntry)
            .where(DiaryEntry.user_id == user_id, DiaryEntry.diary_date == day)
            .order_by(DiaryEntry.created_at)
        )
    ).all()
    totals = await saga.confirmed_totals(session, user_id, day)
    limit_row = await session.get(CalorieLimit, user_id)
    limit = limit_row.kcal if limit_row else None
    return DiaryOut(
        user_id=user_id,
        date=day,
        entries=[_entry_out(e) for e in entries],
        totals=Nutrition.of(totals),
        limit_kcal=limit,
        remaining_kcal=None if limit is None else round(limit - totals.kcal, 1),
        served_by=ctx.producer,
    )


@router.post("/{user_id}/{day}/entries", status_code=status.HTTP_202_ACCEPTED)
async def add_entry(  # noqa: PLR0913, PLR0917
    user_id: str, day: date, body: EntryIn, ctx: Ctx, session: DbSession, principal: DiaryWriter
) -> EntryAcceptedOut:
    ensure_owner(principal, user_id)
    trace = [f"gateway -> diary {ctx.producer} (token of {principal.username})"]
    snapshot, how = await fetch_snapshot(ctx, body.product_id, principal)
    trace.append(how)
    nutrition = calculate_nutrition(snapshot, body.grams)

    async with session.begin():
        await session.execute(
            insert(DailyDiary).values(user_id=user_id, diary_date=day).on_conflict_do_nothing()
        )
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
            status=EntryStatus.PENDING,
        )
        session.add(entry)
        await session.execute(_cache_upsert(snapshot))
        started = saga.start(session, ctx, entry)
        trace.append("saga started: entry PENDING + FoodEntryAdded in outbox (one transaction)")

    return EntryAcceptedOut(
        entry=_entry_out(entry),
        saga_id=started.id,
        saga_url=f"/api/diary/diary/sagas/{started.id}",
        trace=trace,
    )


@router.delete("/entries/{entry_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_entry(
    entry_id: UUID, ctx: Ctx, session: DbSession, principal: DiaryWriter
) -> Response:
    async with session.begin():
        entry = await session.get(DiaryEntry, entry_id, with_for_update=True)
        if entry is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "entry not found")
        ensure_owner(principal, entry.user_id)
        if entry.status != EntryStatus.CONFIRMED:
            raise HTTPException(status.HTTP_409_CONFLICT, f"entry is {entry.status}")
        await session.delete(entry)
        add_event(
            session,
            Event(
                event_type="FoodEntryRemoved",
                routing_key=RoutingKey.FOOD_ENTRY_REMOVED,
                producer=ctx.producer,
                payload=entry.payload(),
            ),
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _update_limit(session: AsyncSession, event: Event) -> None:
    p = event.payload
    await session.execute(
        insert(CalorieLimit)
        .values(user_id=p["user_id"], kcal=p["kcal"])
        .on_conflict_do_update(
            index_elements=[CalorieLimit.user_id],
            set_={"kcal": p["kcal"], "updated_at": utcnow()},
        )
    )


def subscriptions(ctx: ServiceContext) -> list[Subscription]:
    def via_inbox(consumer: str, handler: InboxHandler) -> EventHandler:
        async def handle(event: Event) -> None:
            if ctx.sessionmaker is None:
                raise RuntimeError("diary-service has no database")
            await consume_once(ctx.sessionmaker, consumer, event, handler)

        return handle

    async def on_recorded(session: AsyncSession, event: Event) -> None:
        await saga.complete(session, ctx, event)

    async def on_dead_letter(session: AsyncSession, event: Event) -> None:
        await saga.compensate_rejected(session, ctx, event)

    return [
        Subscription(
            queue="diary.goal-events",
            routing_keys=(RoutingKey.DAILY_TARGET_RECALCULATED,),
            handler=via_inbox("diary.goal-events", _update_limit),
        ),
        Subscription(
            queue="diary.saga-replies",
            routing_keys=(RoutingKey.ENTRY_RECORDED,),
            handler=via_inbox("diary.saga-replies", on_recorded),
        ),
        Subscription(
            queue="diary.saga-failures",
            routing_keys=(ANALYTICS_QUEUE,),
            handler=via_inbox("diary.saga-failures", on_dead_letter),
            source=DEAD_LETTER_EXCHANGE,
        ),
    ]


app = create_app(
    ServiceDefinition(
        title="diary-service",
        routers=[router],
        models=[DailyDiary, DiaryEntry, CalorieLimit, CachedSnapshot, Saga, SagaLogEntry],
        uses_outbox=True,
        uses_inbox=True,
        subscriptions=subscriptions,
        workers=[saga.run_timeout_watcher],
    )
)
