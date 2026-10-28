"""Illustrative introductory Marketlift pricing by country, in local major units.

These amounts are business proposals, not exchange-rate conversions or
provider-approved tariffs. Existing admin pricing always wins unless an
administrator explicitly requests replacement in the seeding command.

No Brazil prices are included. The plan features, limits, credits and
promotion durations remain on their existing SellerPlan/PromotionProduct rows.
"""
from __future__ import annotations

from decimal import Decimal

# Monthly, annual. Annual amounts are ten months of the monthly tariff.
AFRICA_PLAN_PRICES: dict[str, dict[str, tuple[Decimal, Decimal]]] = {
    "GH": {
        "free": (Decimal("0.00"), Decimal("0.00")),
        "basic": (Decimal("39.00"), Decimal("390.00")),
        "pro": (Decimal("99.00"), Decimal("990.00")),
        "business": (Decimal("249.00"), Decimal("2490.00")),
    },
    "NG": {
        "free": (Decimal("0.00"), Decimal("0.00")),
        "basic": (Decimal("5500.00"), Decimal("55000.00")),
        "pro": (Decimal("13500.00"), Decimal("135000.00")),
        "business": (Decimal("33000.00"), Decimal("330000.00")),
    },
    "KE": {
        "free": (Decimal("0.00"), Decimal("0.00")),
        "basic": (Decimal("699.00"), Decimal("6990.00")),
        "pro": (Decimal("1599.00"), Decimal("15990.00")),
        "business": (Decimal("3999.00"), Decimal("39990.00")),
    },
    "ZA": {
        "free": (Decimal("0.00"), Decimal("0.00")),
        "basic": (Decimal("99.00"), Decimal("990.00")),
        "pro": (Decimal("249.00"), Decimal("2490.00")),
        "business": (Decimal("599.00"), Decimal("5990.00")),
    },
    "CI": {
        "free": (Decimal("0.00"), Decimal("0.00")),
        "basic": (Decimal("3500.00"), Decimal("35000.00")),
        "pro": (Decimal("8500.00"), Decimal("85000.00")),
        "business": (Decimal("21000.00"), Decimal("210000.00")),
    },
}

# Fixed-price single-use promotional products, in each local major currency unit.
AFRICA_PROMOTION_PRICES: dict[str, dict[str, Decimal]] = {
    "GH": {
        "featured": Decimal("19.00"),
        "top_search": Decimal("14.00"),
        "urgent": Decimal("9.00"),
        "homepage": Decimal("29.00"),
    },
    "NG": {
        "featured": Decimal("2500.00"),
        "top_search": Decimal("1800.00"),
        "urgent": Decimal("1000.00"),
        "homepage": Decimal("4000.00"),
    },
    "KE": {
        "featured": Decimal("350.00"),
        "top_search": Decimal("250.00"),
        "urgent": Decimal("150.00"),
        "homepage": Decimal("650.00"),
    },
    "ZA": {
        "featured": Decimal("49.00"),
        "top_search": Decimal("35.00"),
        "urgent": Decimal("20.00"),
        "homepage": Decimal("79.00"),
    },
    "CI": {
        "featured": Decimal("1800.00"),
        "top_search": Decimal("1300.00"),
        "urgent": Decimal("650.00"),
        "homepage": Decimal("3000.00"),
    },
}

assert AFRICA_PLAN_PRICES.keys() == AFRICA_PROMOTION_PRICES.keys()
