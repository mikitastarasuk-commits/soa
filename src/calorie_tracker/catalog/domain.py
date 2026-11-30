"""Food Catalog domain rules."""

from enum import StrEnum
from uuid import UUID, uuid5

SEED_NAMESPACE = UUID("6f1c1d5e-1a3b-4d2a-9a51-1b6a0f6c2c10")
EAN13_LENGTH = 13
UPCA_LENGTH = 12


class ProductSource(StrEnum):
    SYSTEM = "SYSTEM"
    USER = "USER"
    OPEN_FOOD_FACTS = "OPEN_FOOD_FACTS"


def is_valid_barcode(code: str) -> bool:
    """Validate an EAN-13 / UPC-A barcode, including its check digit."""
    if not code.isdigit() or len(code) not in (EAN13_LENGTH, UPCA_LENGTH):
        return False
    digits = [int(c) for c in code.zfill(EAN13_LENGTH)]
    body, check = digits[:-1], digits[-1]
    total = sum(d * (3 if i % 2 else 1) for i, d in enumerate(body))
    return (10 - total % 10) % 10 == check


def seed_product_id(name: str) -> UUID:
    return uuid5(SEED_NAMESPACE, name)


SEED_PRODUCTS: list[tuple[str, float, float, float, float]] = [
    ("Вівсянка", 352, 12.3, 6.1, 59.5),
    ("Банан", 89, 1.1, 0.3, 22.8),
    ("Куряче філе", 113, 23.6, 1.9, 0.4),
    ("Рис білий", 344, 6.7, 0.7, 78.9),
    ("Яйце куряче", 157, 12.7, 11.5, 0.7),
    ("Грецький йогурт 2%", 66, 9.0, 2.0, 3.6),
    ("Гречка", 313, 12.6, 3.3, 62.1),
    ("Шоколад чорний", 546, 6.2, 35.4, 48.2),
]
