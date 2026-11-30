"""Nutrition Goals: daily target calculation (TDEE)."""

from dataclasses import dataclass
from enum import StrEnum

KCAL_PER_KG_BODY_FAT = 7700
PROTEIN_G_PER_KG = 1.8
FAT_SHARE = 0.25
KCAL_PER_G_PROTEIN = 4
KCAL_PER_G_CARBS = 4
KCAL_PER_G_FAT = 9
MIN_KCAL = {"MALE": 1500, "FEMALE": 1200}


class Sex(StrEnum):
    MALE = "MALE"
    FEMALE = "FEMALE"


class GoalType(StrEnum):
    LOSE = "LOSE"
    MAINTAIN = "MAINTAIN"
    GAIN = "GAIN"


@dataclass(frozen=True, slots=True)
class BodyMetrics:
    sex: Sex
    age: int
    height_cm: float
    weight_kg: float


@dataclass(frozen=True, slots=True)
class DailyTarget:
    kcal: int
    protein_g: int
    fat_g: int
    carbs_g: int


def bmr(m: BodyMetrics) -> float:
    """Basal metabolic rate by the Mifflin-St Jeor equation."""
    base = 10 * m.weight_kg + 6.25 * m.height_cm - 5 * m.age
    return base + (5 if m.sex is Sex.MALE else -161)


def calculate_daily_target(
    metrics: BodyMetrics,
    activity_level: float,
    goal_type: GoalType,
    rate_kg_per_week: float = 0.0,
) -> DailyTarget:
    tdee = bmr(metrics) * activity_level
    delta = rate_kg_per_week * KCAL_PER_KG_BODY_FAT / 7
    match goal_type:
        case GoalType.LOSE:
            kcal = tdee - delta
        case GoalType.GAIN:
            kcal = tdee + delta
        case GoalType.MAINTAIN:
            kcal = tdee
    kcal = max(kcal, MIN_KCAL[metrics.sex])

    protein = PROTEIN_G_PER_KG * metrics.weight_kg
    fat = kcal * FAT_SHARE / KCAL_PER_G_FAT
    carbs = max(kcal - protein * KCAL_PER_G_PROTEIN - fat * KCAL_PER_G_FAT, 0) / KCAL_PER_G_CARBS
    return DailyTarget(
        kcal=round(kcal), protein_g=round(protein), fat_g=round(fat), carbs_g=round(carbs)
    )
