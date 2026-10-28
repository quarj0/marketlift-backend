"""Proposed African-market starting prices, never currency conversions.

Amounts are major currency units and are NOT live FX quotes. Keep market
activation, payment-provider approval and plan benefits separate from prices.
Existing admin-managed rows are authoritative unless an operator explicitly
requests overwriting prices using the management command.
"""

AFRICAN_MARKET_PRICES = {
    "GH": {
        "currency": "GHS",
        "plans": {
            "basic": ("60.00", "600.00"),
            "pro": ("150.00", "1500.00"),
            "business": ("350.00", "3500.00"),
        },
        "promotions": {
            "featured": "30.00",
            "top_search": "25.00",
            "urgent": "15.00",
            "homepage": "45.00",
        },
    },
    "NG": {
        "currency": "NGN",
        "plans": {
            "basic": ("9000.00", "90000.00"),
            "pro": ("18000.00", "180000.00"),
            "business": ("42000.00", "420000.00"),
        },
        "promotions": {
            "featured": "3500.00",
            "top_search": "2500.00",
            "urgent": "1800.00",
            "homepage": "5000.00",
        },
    },
    "KE": {
        "currency": "KES",
        "plans": {
            "basic": ("750.00", "7500.00"),
            "pro": ("1800.00", "18000.00"),
            "business": ("4200.00", "42000.00"),
        },
        "promotions": {
            "featured": "320.00",
            "top_search": "220.00",
            "urgent": "140.00",
            "homepage": "480.00",
        },
    },
    "ZA": {
        "currency": "ZAR",
        "plans": {
            "basic": ("100.00", "1000.00"),
            "pro": ("220.00", "2200.00"),
            "business": ("500.00", "5000.00"),
        },
        "promotions": {
            "featured": "40.00",
            "top_search": "30.00",
            "urgent": "18.00",
            "homepage": "60.00",
        },
    },
    "CI": {
        "currency": "XOF",
        "plans": {
            "basic": ("4000.00", "40000.00"),
            "pro": ("9000.00", "90000.00"),
            "business": ("20000.00", "200000.00"),
        },
        "promotions": {
            "featured": "1600.00",
            "top_search": "1200.00",
            "urgent": "700.00",
            "homepage": "2500.00",
        },
    },
}
