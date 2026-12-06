"""AddFoodEntry saga, orchestrated by diary-service.

Steps:

1. Diary reserves the entry as PENDING, records the saga with a deadline and
   publishes ``FoodEntryAdded`` through the outbox (one local transaction).
2. Analytics applies the entry to its read model and replies with
   ``EntryRecorded`` through its own outbox, or raises, which dead-letters the
   message.
3. Diary completes the saga on ``EntryRecorded`` (entry becomes CONFIRMED and
   the daily limit is checked) or compensates when the dead-lettered message
   arrives or the deadline passes: the entry becomes CANCELLED and
   ``FoodEntryCancelled`` tells analytics to undo the entry if it was applied late.

Every transition is appended to the saga log, and only a PENDING saga may finish,
so late or duplicate replies cannot flip a decided saga.
"""

import asyncio
import logging
import os
from datetime import date, timedelta
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from calorie_tracker.diary.domain import (
    EntryStatus,
    NutritionFacts,
    SagaStatus,
    SagaStep,
    saga_can_finish,
    should_report_limit_exceeded,
)
from calorie_tracker.diary.models import CalorieLimit, DailyDiary, DiaryEntry, Saga, SagaLogEntry
from calorie_tracker.shared.db import utcnow
from calorie_tracker.shared.events import Event, RoutingKey
from calorie_tracker.shared.observability import KCAL_CONFIRMED, SAGA_DURATION, SAGAS
from calorie_tracker.shared.outbox import add_event
from calorie_tracker.shared.service import ServiceContext

log = logging.getLogger(__name__)

SAGA_TYPE = "AddFoodEntry"
SAGA_TIMEOUT = timedelta(seconds=float(os.environ.get("SAGA_TIMEOUT_SECONDS", "15")))
WATCH_INTERVAL = 1.0


def record(
    session: AsyncSession,
    ctx: ServiceContext,
    saga_id: UUID,
    step: SagaStep,
    detail: str | None = None,
) -> None:
    session.add(SagaLogEntry(saga_id=saga_id, step=step, detail=detail, actor=ctx.producer))
    log.info("saga %s: %s%s", saga_id, step, f" ({detail})" if detail else "")


async def confirmed_totals(session: AsyncSession, user_id: str, day: date) -> NutritionFacts:
    row = (
        await session.execute(
            select(
                func.coalesce(func.sum(DiaryEntry.kcal), 0),
                func.coalesce(func.sum(DiaryEntry.protein), 0),
                func.coalesce(func.sum(DiaryEntry.fat), 0),
                func.coalesce(func.sum(DiaryEntry.carbs), 0),
            ).where(
                DiaryEntry.user_id == user_id,
                DiaryEntry.diary_date == day,
                DiaryEntry.status == EntryStatus.CONFIRMED,
            )
        )
    ).one()
    return NutritionFacts(*(float(v) for v in row)).rounded()


def start(session: AsyncSession, ctx: ServiceContext, entry: DiaryEntry) -> Saga:
    saga = Saga(
        id=uuid4(), saga_type=SAGA_TYPE, entry_id=entry.id, deadline=utcnow() + SAGA_TIMEOUT
    )
    session.add(saga)
    record(session, ctx, saga.id, SagaStep.STARTED, f"timeout {SAGA_TIMEOUT.total_seconds():.0f}s")
    record(session, ctx, saga.id, SagaStep.ENTRY_RESERVED, f"entry {entry.id} is PENDING")
    add_event(
        session,
        Event(
            event_type="FoodEntryAdded",
            routing_key=RoutingKey.FOOD_ENTRY_ADDED,
            producer=ctx.producer,
            payload={**entry.payload(), "saga_id": str(saga.id)},
        ),
    )
    record(session, ctx, saga.id, SagaStep.STATS_REQUESTED, "FoodEntryAdded -> outbox")
    return saga


async def _locked_saga(session: AsyncSession, entry_id: UUID) -> Saga | None:
    return await session.scalar(select(Saga).where(Saga.entry_id == entry_id).with_for_update())


async def _check_limit(session: AsyncSession, ctx: ServiceContext, entry: DiaryEntry) -> None:
    await session.execute(
        insert(DailyDiary)
        .values(user_id=entry.user_id, diary_date=entry.diary_date)
        .on_conflict_do_nothing()
    )
    diary = await session.get(DailyDiary, (entry.user_id, entry.diary_date), with_for_update=True)
    limit_row = await session.get(CalorieLimit, entry.user_id)
    limit = limit_row.kcal if limit_row else None
    totals = await confirmed_totals(session, entry.user_id, entry.diary_date)
    if diary and should_report_limit_exceeded(diary.limit_exceeded_reported, totals.kcal, limit):
        diary.limit_exceeded_reported = True
        add_event(
            session,
            Event(
                event_type="DailyLimitExceeded",
                routing_key=RoutingKey.DAILY_LIMIT_EXCEEDED,
                producer=ctx.producer,
                payload={
                    "user_id": entry.user_id,
                    "date": entry.diary_date.isoformat(),
                    "total_kcal": totals.kcal,
                    "limit_kcal": limit,
                },
            ),
        )


async def complete(session: AsyncSession, ctx: ServiceContext, event: Event) -> None:
    saga = await _locked_saga(session, UUID(event.payload["entry_id"]))
    if saga is None:
        return
    if not saga_can_finish(SagaStatus(saga.status)):
        record(
            session, ctx, saga.id, SagaStep.LATE_REPLY_IGNORED, f"EntryRecorded after {saga.status}"
        )
        return
    entry = await session.get(DiaryEntry, saga.entry_id, with_for_update=True)
    if entry is None:
        return
    record(session, ctx, saga.id, SagaStep.STATS_RECORDED, f"by {event.producer}")
    entry.status = EntryStatus.CONFIRMED
    await session.flush()
    record(session, ctx, saga.id, SagaStep.ENTRY_CONFIRMED)
    await _check_limit(session, ctx, entry)
    saga.status = SagaStatus.COMPLETED
    record(session, ctx, saga.id, SagaStep.COMPLETED)
    _finished(saga, "completed")
    KCAL_CONFIRMED.inc(entry.kcal)


def _finished(saga: Saga, outcome: str) -> None:
    SAGAS.labels(outcome).inc()
    SAGA_DURATION.labels(outcome).observe((utcnow() - saga.created_at).total_seconds())


async def _compensate(
    session: AsyncSession, ctx: ServiceContext, saga: Saga, cause: SagaStep, reason: str
) -> None:
    record(session, ctx, saga.id, cause, reason)
    record(session, ctx, saga.id, SagaStep.COMPENSATION_STARTED)
    entry = await session.get(DiaryEntry, saga.entry_id, with_for_update=True)
    if entry is not None:
        entry.status = EntryStatus.CANCELLED
        add_event(
            session,
            Event(
                event_type="FoodEntryCancelled",
                routing_key=RoutingKey.FOOD_ENTRY_CANCELLED,
                producer=ctx.producer,
                payload={**entry.payload(), "saga_id": str(saga.id), "reason": reason},
            ),
        )
        record(session, ctx, saga.id, SagaStep.ENTRY_CANCELLED, "FoodEntryCancelled -> outbox")
    saga.status = SagaStatus.ABORTED
    saga.reason = reason
    record(session, ctx, saga.id, SagaStep.ABORTED)
    _finished(saga, "aborted")


async def compensate_rejected(session: AsyncSession, ctx: ServiceContext, event: Event) -> None:
    if event.routing_key != RoutingKey.FOOD_ENTRY_ADDED:
        return
    saga = await _locked_saga(session, UUID(event.payload["entry_id"]))
    if saga is None:
        return
    if not saga_can_finish(SagaStatus(saga.status)):
        record(
            session, ctx, saga.id, SagaStep.LATE_REPLY_IGNORED, f"dead letter after {saga.status}"
        )
        return
    await _compensate(
        session, ctx, saga, SagaStep.STATS_REJECTED, "analytics rejected the entry (message in DLQ)"
    )


async def _expire_batch(ctx: ServiceContext) -> int:
    async with ctx.session() as session, session.begin():
        sagas = (
            await session.scalars(
                select(Saga)
                .where(Saga.status == SagaStatus.PENDING, Saga.deadline < utcnow())
                .limit(20)
                .with_for_update(skip_locked=True)
            )
        ).all()
        for saga in sagas:
            await _compensate(
                session,
                ctx,
                saga,
                SagaStep.TIMED_OUT,
                "no reply from analytics before the deadline",
            )
        return len(sagas)


async def run_timeout_watcher(ctx: ServiceContext) -> None:
    log.info("saga timeout watcher started, timeout=%s", SAGA_TIMEOUT)
    while True:
        try:
            await _expire_batch(ctx)
        except SQLAlchemyError as exc:
            log.warning("saga timeout watcher error, will retry: %s", exc)
        await asyncio.sleep(WATCH_INTERVAL)
