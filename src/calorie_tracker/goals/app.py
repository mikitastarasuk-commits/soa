"""goals-service: user goal, weight records and the daily target."""

from dataclasses import asdict
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException, Security, status
from pydantic import BaseModel, Field
from sqlalchemy import String
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from calorie_tracker.goals.domain import (
    BodyMetrics,
    DailyTarget,
    GoalType,
    Sex,
    calculate_daily_target,
)
from calorie_tracker.shared.auth import Principal, authenticate, ensure_owner
from calorie_tracker.shared.db import Base, utcnow
from calorie_tracker.shared.events import Event, RoutingKey
from calorie_tracker.shared.outbox import add_event
from calorie_tracker.shared.service import (
    Ctx,
    DbSession,
    ServiceContext,
    ServiceDefinition,
    create_app,
)


class NutritionGoal(Base):
    __tablename__ = "nutrition_goals"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    sex: Mapped[str] = mapped_column(String(10))
    age: Mapped[int]
    height_cm: Mapped[float]
    weight_kg: Mapped[float]
    activity_level: Mapped[float]
    goal_type: Mapped[str] = mapped_column(String(10))
    rate_kg_per_week: Mapped[float]
    target_kcal: Mapped[int]
    target_protein_g: Mapped[int]
    target_fat_g: Mapped[int]
    target_carbs_g: Mapped[int]
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)

    def recalculate(self) -> DailyTarget:
        target = calculate_daily_target(
            BodyMetrics(Sex(self.sex), self.age, self.height_cm, self.weight_kg),
            self.activity_level,
            GoalType(self.goal_type),
            self.rate_kg_per_week,
        )
        self.target_kcal = target.kcal
        self.target_protein_g = target.protein_g
        self.target_fat_g = target.fat_g
        self.target_carbs_g = target.carbs_g
        return target


class WeightRecord(Base):
    __tablename__ = "weight_records"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    weight_kg: Mapped[float]
    recorded_at: Mapped[datetime] = mapped_column(default=utcnow)


class GoalIn(BaseModel):
    sex: Sex
    age: int = Field(ge=14, le=100)
    height_cm: float = Field(ge=100, le=250)
    weight_kg: float = Field(ge=30, le=300)
    activity_level: float = Field(ge=1.2, le=1.9)
    goal_type: GoalType
    rate_kg_per_week: float = Field(default=0.5, ge=0, le=1)


class TargetOut(BaseModel):
    user_id: str
    kcal: int
    protein_g: int
    fat_g: int
    carbs_g: int
    served_by: str


class WeightIn(BaseModel):
    weight_kg: float = Field(ge=30, le=300)


def _target_out(goal: NutritionGoal, ctx: ServiceContext) -> TargetOut:
    return TargetOut(
        user_id=goal.user_id,
        kcal=goal.target_kcal,
        protein_g=goal.target_protein_g,
        fat_g=goal.target_fat_g,
        carbs_g=goal.target_carbs_g,
        served_by=ctx.producer,
    )


def _emit_target(session: AsyncSession, ctx: ServiceContext, user_id: str, t: DailyTarget) -> None:
    add_event(
        session,
        Event(
            event_type="DailyTargetRecalculated",
            routing_key=RoutingKey.DAILY_TARGET_RECALCULATED,
            producer=ctx.producer,
            payload={"user_id": user_id, **asdict(t)},
        ),
    )


GoalsReader = Annotated[Principal, Security(authenticate, scopes=["goals:read"])]
GoalsWriter = Annotated[Principal, Security(authenticate, scopes=["goals:write"])]

router = APIRouter(prefix="/goals", tags=["goals"])


@router.put("/{user_id}")
async def set_goal(
    user_id: str, body: GoalIn, ctx: Ctx, session: DbSession, principal: GoalsWriter
) -> TargetOut:
    ensure_owner(principal, user_id)
    async with session.begin():
        goal = await session.get(NutritionGoal, user_id, with_for_update=True)
        if goal is None:
            goal = NutritionGoal(user_id=user_id)
            session.add(goal)
        for key, value in body.model_dump().items():
            setattr(goal, key, value)
        target = goal.recalculate()
        add_event(
            session,
            Event(
                event_type="GoalSet",
                routing_key=RoutingKey.GOAL_SET,
                producer=ctx.producer,
                payload={"user_id": user_id, "goal_type": body.goal_type, "kcal": target.kcal},
            ),
        )
        _emit_target(session, ctx, user_id, target)
    return _target_out(goal, ctx)


@router.get("/{user_id}/target")
async def get_target(
    user_id: str, ctx: Ctx, session: DbSession, principal: GoalsReader
) -> TargetOut:
    ensure_owner(principal, user_id)
    goal = await session.get(NutritionGoal, user_id)
    if goal is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "goal is not set")
    return _target_out(goal, ctx)


@router.post("/{user_id}/weights", status_code=status.HTTP_201_CREATED)
async def record_weight(
    user_id: str, body: WeightIn, ctx: Ctx, session: DbSession, principal: GoalsWriter
) -> TargetOut:
    ensure_owner(principal, user_id)
    async with session.begin():
        goal = await session.get(NutritionGoal, user_id, with_for_update=True)
        if goal is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "goal is not set")
        session.add(WeightRecord(user_id=user_id, weight_kg=body.weight_kg))
        goal.weight_kg = body.weight_kg
        target = goal.recalculate()
        add_event(
            session,
            Event(
                event_type="WeightRecorded",
                routing_key=RoutingKey.WEIGHT_RECORDED,
                producer=ctx.producer,
                payload={"user_id": user_id, "weight_kg": body.weight_kg},
            ),
        )
        _emit_target(session, ctx, user_id, target)
    return _target_out(goal, ctx)


app = create_app(
    ServiceDefinition(
        title="goals-service",
        routers=[router],
        models=[NutritionGoal, WeightRecord],
        uses_outbox=True,
    )
)
