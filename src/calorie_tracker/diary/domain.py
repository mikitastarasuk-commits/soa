"""Food Diary (core): value objects and the nutrition calculator."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Self


class MealType(StrEnum):
    BREAKFAST = "BREAKFAST"
    LUNCH = "LUNCH"
    DINNER = "DINNER"
    SNACK = "SNACK"


@dataclass(frozen=True, slots=True)
class NutritionFacts:
    kcal: float = 0.0
    protein: float = 0.0
    fat: float = 0.0
    carbs: float = 0.0

    def __add__(self, other: Self) -> Self:
        return type(self)(
            self.kcal + other.kcal,
            self.protein + other.protein,
            self.fat + other.fat,
            self.carbs + other.carbs,
        )

    def scale(self, factor: float) -> Self:
        return type(self)(
            self.kcal * factor, self.protein * factor, self.fat * factor, self.carbs * factor
        )

    def rounded(self) -> Self:
        return type(self)(
            round(self.kcal, 1), round(self.protein, 1), round(self.fat, 1), round(self.carbs, 1)
        )


@dataclass(frozen=True, slots=True)
class FoodSnapshot:
    """Immutable copy of a Catalog product taken when the entry is added."""

    product_id: str
    name: str
    per_100g: NutritionFacts


def calculate_nutrition(snapshot: FoodSnapshot, grams: float) -> NutritionFacts:
    if grams <= 0:
        raise ValueError("portion must be positive")
    return snapshot.per_100g.scale(grams / 100).rounded()


def total(items: list[NutritionFacts]) -> NutritionFacts:
    result = NutritionFacts()
    for item in items:
        result += item
    return result.rounded()


def should_report_limit_exceeded(
    already_reported: bool, total_kcal: float, limit_kcal: float | None
) -> bool:
    """Report ``DailyLimitExceeded`` once per day, when the total first exceeds the limit."""
    return not already_reported and limit_kcal is not None and total_kcal > limit_kcal
