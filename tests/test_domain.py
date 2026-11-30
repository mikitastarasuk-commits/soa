import pytest

from calorie_tracker.analytics.domain import ImplausibleIntakeError, ensure_plausible
from calorie_tracker.catalog.domain import is_valid_barcode
from calorie_tracker.diary.domain import (
    FoodSnapshot,
    NutritionFacts,
    SagaStatus,
    calculate_nutrition,
    saga_can_finish,
    should_report_limit_exceeded,
    total,
)
from calorie_tracker.goals.domain import (
    BodyMetrics,
    GoalType,
    Sex,
    bmr,
    calculate_daily_target,
)

MALE = BodyMetrics(Sex.MALE, age=25, height_cm=180, weight_kg=80)


def test_bmr_mifflin_st_jeor() -> None:
    assert bmr(MALE) == 1805


def test_maintain_target_is_tdee() -> None:
    target = calculate_daily_target(MALE, 1.55, GoalType.MAINTAIN)
    assert target.kcal == round(1805 * 1.55)
    assert target.protein_g == 144


def test_lose_target_subtracts_deficit() -> None:
    maintain = calculate_daily_target(MALE, 1.55, GoalType.MAINTAIN)
    lose = calculate_daily_target(MALE, 1.55, GoalType.LOSE, 0.5)
    assert maintain.kcal - lose.kcal == 550


def test_target_never_below_safe_minimum() -> None:
    tiny = BodyMetrics(Sex.FEMALE, age=60, height_cm=150, weight_kg=40)
    assert calculate_daily_target(tiny, 1.2, GoalType.LOSE, 1.0).kcal == 1200


def test_nutrition_scaled_by_portion() -> None:
    banana = FoodSnapshot("p1", "Банан", NutritionFacts(89, 1.1, 0.3, 22.8))
    assert calculate_nutrition(banana, 150) == NutritionFacts(133.5, 1.7, 0.4, 34.2)


def test_portion_must_be_positive() -> None:
    banana = FoodSnapshot("p1", "Банан", NutritionFacts(89, 1.1, 0.3, 22.8))
    with pytest.raises(ValueError, match="positive"):
        calculate_nutrition(banana, 0)


def test_totals_are_sum_of_entries() -> None:
    assert total([NutritionFacts(100, 1, 2, 3), NutritionFacts(50.5, 1, 1, 1)]) == NutritionFacts(
        150.5, 2, 3, 4
    )


@pytest.mark.parametrize(
    ("reported", "kcal", "limit", "expected"),
    [
        (False, 2100, 2000, True),
        (True, 2500, 2000, False),
        (False, 1900, 2000, False),
        (False, 5000, None, False),
    ],
)
def test_daily_limit_exceeded_reported_once(
    reported: bool, kcal: float, limit: int | None, expected: bool
) -> None:
    assert should_report_limit_exceeded(reported, kcal, limit) is expected


@pytest.mark.parametrize(
    ("code", "valid"),
    [("4820000000014", False), ("5000112637922", True), ("036000291452", True), ("12ab", False)],
)
def test_barcode_checksum(code: str, valid: bool) -> None:
    assert is_valid_barcode(code) is valid


@pytest.mark.parametrize(
    ("status", "expected"),
    [(SagaStatus.PENDING, True), (SagaStatus.COMPLETED, False), (SagaStatus.ABORTED, False)],
)
def test_only_pending_saga_can_finish(status: SagaStatus, expected: bool) -> None:
    assert saga_can_finish(status) is expected


def test_plausible_intake_is_accepted() -> None:
    ensure_plausible(9000, 1000)


def test_implausible_intake_is_rejected() -> None:
    with pytest.raises(ImplausibleIntakeError, match="exceeds"):
        ensure_plausible(9000, 1092)
