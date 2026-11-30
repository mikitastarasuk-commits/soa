"""Persistence model of diary-service, including the saga state and saga log."""

from datetime import date, datetime
from uuid import UUID, uuid4

from sqlalchemy import Date, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from calorie_tracker.diary.domain import EntryStatus, NutritionFacts, SagaStatus
from calorie_tracker.shared.db import Base, utcnow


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
    status: Mapped[str] = mapped_column(String(10), default=EntryStatus.PENDING)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    @property
    def nutrition(self) -> NutritionFacts:
        return NutritionFacts(self.kcal, self.protein, self.fat, self.carbs)

    def payload(self) -> dict:
        return {
            "entry_id": str(self.id),
            "user_id": self.user_id,
            "date": self.diary_date.isoformat(),
            "meal_type": self.meal_type,
            "product_id": str(self.product_id),
            "product_name": self.product_name,
            "grams": self.grams,
            "kcal": self.kcal,
            "protein": self.protein,
            "fat": self.fat,
            "carbs": self.carbs,
        }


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


class Saga(Base):
    """State of one AddFoodEntry saga run by diary-service as the orchestrator."""

    __tablename__ = "sagas"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    saga_type: Mapped[str] = mapped_column(String(50))
    entry_id: Mapped[UUID] = mapped_column(unique=True)
    status: Mapped[str] = mapped_column(String(10), default=SagaStatus.PENDING, index=True)
    deadline: Mapped[datetime] = mapped_column(index=True)
    reason: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class SagaLogEntry(Base):
    """One line of the saga log: which step happened, when and by which instance."""

    __tablename__ = "saga_log"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    saga_id: Mapped[UUID] = mapped_column(index=True)
    step: Mapped[str] = mapped_column(String(40))
    detail: Mapped[str | None] = mapped_column(Text, default=None)
    actor: Mapped[str] = mapped_column(String(100))
    at: Mapped[datetime] = mapped_column(default=utcnow)
