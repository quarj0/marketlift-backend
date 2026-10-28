"""Suggested launch pricing for additional Marketlift markets.

These are intentionally *business defaults*, not automatic FX conversions.
Only absent country-specific price rows are created; admin edits win.
Brazil is never in this catalog and existing markets are never enabled here.
Amounts are major currency units, not Paystack subunits.
"""

from decimal import Decimal

# All yearly prices equal ten months (two months free vs monthly billing).
MARKET_PRICE_CATALOG = {
    "GH": {
        "currency": "GHS",
        "plans": {
            "free": ("0.00", "0.00"),
            "basic": ("49.00", "490.00"),
            "pro": ("119.00", "1190.00"),
            "business": ("249.00", "2490.00"),
        },
        "promotions": {
            "featured": "25.00",
            "top_search": "20.00",
            "urgent": "12.00",
            "homepage": "39.00",
        },
    },
    "NG": {
        "currency": "NGN",
        "plans": {
            "free": ("0.00", "0.00"),
            "basic": ("6000.00", "60000.00"),
            "pro": ("14000.00", "140000.00"),
            "business": ("30000.00", "300000.00"),
        },
        "promotions": {
            "featured": "3000.00",
            "top_search": "2500.00",
            "urgent": "1500.00",
            "homepage": "4500.00",
        },
    },
    "KE": {
        "currency": "KES",
        "plans": {
            "free": ("0.00", "0.00"),
            "basic": ("600.00", "6000.00"),
            "pro": ("1400.00", "14000.00"),
            "business": ("3000.00", "30000.00"),
        },
        "promotions": {
            "featured": "250.00",
            "top_search": "200.00",
            "urgent": "120.00",
            "homepage": "400.00",
        },
    },
    "ZA": {
        "currency": "ZAR",
        "plans": {
            "free": ("0.00", "0.00"),
            "basic": ("99.00", "990.00"),
            "pro": ("219.00", "2190.00"),
            "business": ("449.00", "4490.00"),
        },
        "promotions": {
            "featured": "39.00",
            "top_search": "29.00",
            "urgent": "19.00",
            "homepage": "59.00",
        },
    },
    "CI": {
        "currency": "XOF",
        "plans": {
            "free": ("0.00", "0.00"),
            "basic": ("2900.00", "29000.00"),
            "pro": ("6500.00", "65000.00"),
            "business": ("14000.00", "140000.00"),
        },
        "promotions": {
            "featured": "1500.00",
            "top_search": "1000.00",
            "urgent": "650.00",
            "homepage": "2200.00",
        },
    },
}


def seed_missing_market_prices(
    *,
    Market,
    SellerPlan,
    PromotionProduct,
    SellerPlanMarketPrice,
    PromotionProductMarketPrice,
    using="default",
    market_codes=None,
    dry_run=False,
):
    """Backfill only missing catalog prices using historical or live ORM models.

    The caller controls database alias and whether writes are permitted. Never
    overwrite prices, including deliberately inactive rows; never change market
    activation, feature limits, plan definitions, or payment configuration.
    """
    codes = (
        tuple(MARKET_PRICE_CATALOG)
        if market_codes is None
        else tuple(dict.fromkeys(str(code).upper() for code in market_codes))
    )
    invalid = set(codes) - set(MARKET_PRICE_CATALOG)
    if invalid:
        raise ValueError(f"Unsupported pricing markets: {', '.join(sorted(invalid))}")
    result = {}
    for code in codes:
        catalog = MARKET_PRICE_CATALOG[code]
        market = Market.objects.using(using).filter(code=code).first()
        counts = {"plans": 0, "promotions": 0, "existing": 0, "catalog_missing": 0}
        result[code] = counts
        if market is None or market.currency != catalog["currency"]:
            counts["catalog_missing"] += 1
            continue
        for plan in SellerPlan.objects.using(using).filter(
            code__in=tuple(catalog["plans"])
        ):
            monthly, yearly = catalog["plans"][plan.code]
            existing = SellerPlanMarketPrice.objects.using(using).filter(
                market_id=market.pk, plan_id=plan.pk
            ).exists()
            if existing:
                counts["existing"] += 1
            elif dry_run:
                counts["plans"] += 1
            else:
                _, created = SellerPlanMarketPrice.objects.using(using).get_or_create(
                    market_id=market.pk,
                    plan_id=plan.pk,
                    defaults={
                        "monthly_price": Decimal(monthly),
                        "yearly_price": Decimal(yearly),
                        "active": bool(plan.active),
                    },
                )
                counts["plans" if created else "existing"] += 1
        for product in PromotionProduct.objects.using(using).filter(
            code__in=tuple(catalog["promotions"])
        ):
            existing = PromotionProductMarketPrice.objects.using(using).filter(
                market_id=market.pk, product_id=product.pk
            ).exists()
            if existing:
                counts["existing"] += 1
            elif dry_run:
                counts["promotions"] += 1
            else:
                _, created = PromotionProductMarketPrice.objects.using(using).get_or_create(
                    market_id=market.pk,
                    product_id=product.pk,
                    defaults={
                        "price": Decimal(catalog["promotions"][product.code]),
                        "active": bool(product.active),
                    },
                )
                counts["promotions" if created else "existing"] += 1
        counts["catalog_missing"] += (
            len(catalog["plans"])
            - SellerPlan.objects.using(using).filter(code__in=tuple(catalog["plans"])).count()
            + len(catalog["promotions"])
            - PromotionProduct.objects.using(using).filter(
                code__in=tuple(catalog["promotions"])
            ).count()
        )
    return result
