"""Apply reviewed introductory African-market price presets in development.

Neither activation nor product features are changed. Existing prices remain
authoritative unless an administrator explicitly requests numeric overwrite.
"""
from __future__ import annotations

from dataclasses import dataclass

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction

from marketlift.markets.pricing import market_pricing_readiness
from marketlift.markets.profiles import get_market_profile
from platform_settings.africa_market_price_presets import (
    AFRICA_PLAN_PRICES,
    AFRICA_PROMOTION_PRICES,
)
from platform_settings.models import (
    Market,
    PromotionProductMarketPrice,
    SellerPlanMarketPrice,
)
from promotions.models import PromotionProduct
from subscriptions.models import SellerPlan


@dataclass(frozen=True)
class PresetApplication:
    code: str
    currency: str
    created: int
    updated: int
    preserved: int
    pricing_ready: bool
    pricing_issues: list[str]


def price_preset_for_market(code: str) -> dict:
    code = (code or "").strip().upper()
    if code not in AFRICA_PLAN_PRICES:
        raise ValidationError({"marketCode": "This market has no African introductory pricing preset."})
    market = Market.objects.filter(code=code).first()
    if market is None:
        raise ValidationError({"marketCode": "Market catalog has not been initialized."})
    currency = get_market_profile(code).currency
    if market.currency != currency:
        raise ValidationError({"marketCode": "Market currency must match its country profile."})
    return {
        "code": code,
        "currency": currency,
        "plans": AFRICA_PLAN_PRICES[code],
        "promotions": AFRICA_PROMOTION_PRICES[code],
    }


@transaction.atomic
def apply_africa_price_preset(*, code: str, overwrite: bool = False) -> PresetApplication:
    # Staging can use production-strength security defaults (IS_PRODUCTION=True).
    # Restrict by the explicit deployment environment, not those security flags.
    environment = str(getattr(settings, "MARKETLIFT_ENV", "")).strip().lower()
    if environment not in {"development", "dev", "staging", "test", "testing"}:
        raise ValidationError(
            "Introductory preset writes are restricted to a non-production environment."
        )
    preset = price_preset_for_market(code)
    market = Market.objects.select_for_update().get(code=preset["code"])

    codes = set(preset["plans"])
    plans = {row.code: row for row in SellerPlan.objects.filter(code__in=codes)}
    promotion_codes = set(preset["promotions"])
    products = {
        row.code: row
        for row in PromotionProduct.objects.filter(code__in=promotion_codes)
    }
    if codes != plans.keys() or promotion_codes != products.keys():
        raise ValidationError(
            "The global seller-plan or promotion catalog is incomplete. "
            "Create the catalog before applying country-specific prices."
        )

    created = updated = preserved = 0
    for plan_code, (monthly, yearly) in preset["plans"].items():
        plan = plans[plan_code]
        row, was_created = SellerPlanMarketPrice.objects.get_or_create(
            market=market,
            plan=plan,
            defaults={
                "monthly_price": monthly,
                "yearly_price": yearly,
                "active": plan.active,
            },
        )
        if was_created:
            created += 1
        elif overwrite and (row.monthly_price != monthly or row.yearly_price != yearly):
            row.monthly_price, row.yearly_price = monthly, yearly
            row.save(update_fields=("monthly_price", "yearly_price", "updated_at"))
            updated += 1
        else:
            preserved += 1

    for product_code, price in preset["promotions"].items():
        product = products[product_code]
        row, was_created = PromotionProductMarketPrice.objects.get_or_create(
            market=market,
            product=product,
            defaults={"price": price, "active": product.active},
        )
        if was_created:
            created += 1
        elif overwrite and row.price != price:
            row.price = price
            row.save(update_fields=("price", "updated_at"))
            updated += 1
        else:
            preserved += 1

    pricing_ready, issues = market_pricing_readiness(market)
    return PresetApplication(
        code=preset["code"],
        currency=preset["currency"],
        created=created,
        updated=updated,
        preserved=preserved,
        pricing_ready=pricing_ready,
        pricing_issues=issues,
    )
