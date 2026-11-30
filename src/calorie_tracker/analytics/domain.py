"""Analytics domain rules for accepting diary entries into the read model."""

MAX_PLAUSIBLE_DAILY_KCAL = 10_000


class ImplausibleIntakeError(ValueError):
    """The entry would push a day's intake beyond what the read model accepts."""


def ensure_plausible(day_kcal: float, entry_kcal: float) -> None:
    """Reject an entry when the resulting daily total exceeds the plausibility cap."""
    total = day_kcal + entry_kcal
    if total > MAX_PLAUSIBLE_DAILY_KCAL:
        raise ImplausibleIntakeError(
            f"daily intake {total:.0f} kcal exceeds {MAX_PLAUSIBLE_DAILY_KCAL} kcal"
        )
