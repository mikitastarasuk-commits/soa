"""Integration events (Published Language) and RabbitMQ routing keys."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

EXCHANGE = "calorietrack.events"
DEAD_LETTER_EXCHANGE = "calorietrack.dlx"


class RoutingKey:
    PRODUCT_CREATED = "catalog.product.created"
    PRODUCT_UPDATED = "catalog.product.updated"
    GOAL_SET = "goals.goal.set"
    DAILY_TARGET_RECALCULATED = "goals.daily_target.recalculated"
    WEIGHT_RECORDED = "goals.weight.recorded"
    FOOD_ENTRY_ADDED = "diary.food_entry.added"
    FOOD_ENTRY_REMOVED = "diary.food_entry.removed"
    DAILY_LIMIT_EXCEEDED = "diary.daily_limit.exceeded"
    FOOD_ENTRY_CANCELLED = "diary.food_entry.cancelled"
    ENTRY_RECORDED = "analytics.entry.recorded"


class Event(BaseModel):
    event_id: UUID = Field(default_factory=uuid4)
    event_type: str
    routing_key: str
    occurred_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    producer: str
    payload: dict[str, Any]
    trace_context: dict[str, str] = Field(default_factory=dict)
