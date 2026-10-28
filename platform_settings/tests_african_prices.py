"""African launch price seed must be opt-in, idempotent and country-isolated."""

from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from platform_settings.african_market_prices import AFRICAN_MARKET_PRICES
from platform_settings.market_catalog import ensure_market_catalog
from platform_settings.models import (
    Market,
    PromotionProductMarketPrice,
    SellerPlanMarketPrice,
)
from promotions.models import PromotionProduct
from subscriptions.models import SellerPlan


class AfricanMarketPricingCommandTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        ensure_market_catalog()
        for code, limit, credits in (
            ("free", 5, 0),
            ("basic", 25, 0),
            ("pro", 100, 4),
            ("business", 300, 12),
        ):
            SellerPlan.objects.create(
                code=code,
                name=code.title(),
                listing_limit=limit,
                promotion_credits=credits,
                features=[f"original {code} benefit"],
                active=True,
            )
        for code in ("featured", "top_search", "urgent", "homepage"):
            PromotionProduct.objects.create(
                code=code, name=code.title(), duration_days=7,
                price=Decimal("5.00"), active=True,
            )

    def run_seed(self, *args):
        output = StringIO()
        errors = StringIO()
        call_command(
            "seed_african_market_prices", *args,
            stdout=output, stderr=errors,
        )
        return output.getvalue(), errors.getvalue()

    def test_preview_never_mutates_prices_or_market_flags(self):
        before = list(
            Market.objects.order_by("code").values_list(
                "code", "is_enabled", "is_default", "payment_provider",
            )
        )
        preview, _ = self.run_seed()
        self.assertIn("Preview only", preview)
        self.assertIn("would create plan pro", preview)
        self.assertEqual(SellerPlanMarketPrice.objects.count(), 0)
        self.assertEqual(PromotionProductMarketPrice.objects.count(), 0)
        self.assertEqual(
            before,
            list(
                Market.objects.order_by("code").values_list(
                    "code", "is_enabled", "is_default", "payment_provider",
                )
            ),
        )

    def test_apply_all_countries_once_and_keep_plan_entitlements(self):
        before = list(
            Market.objects.order_by("code").values_list(
                "code", "is_enabled", "is_default",
            )
        )
        output, errors = self.run_seed("--apply")
        self.assertIn("Applied", output)
        self.assertEqual(errors, "")
        self.assertEqual(SellerPlanMarketPrice.objects.count(), 20)
        self.assertEqual(PromotionProductMarketPrice.objects.count(), 20)
        self.assertFalse(SellerPlanMarketPrice.objects.filter(market__code="BR").exists())
        self.assertFalse(PromotionProductMarketPrice.objects.filter(market__code="BR").exists())
        self.assertEqual(
            before,
            list(Market.objects.order_by("code").values_list(
                "code", "is_enabled", "is_default",
            )),
        )
        for code, config in AFRICAN_MARKET_PRICES.items():
            market = Market.objects.get(code=code)
            for plan_code, (monthly, yearly) in config["plans"].items():
                row = SellerPlanMarketPrice.objects.get(
                    market=market, plan__code=plan_code,
                )
                self.assertEqual(row.monthly_price, Decimal(monthly))
                self.assertEqual(row.yearly_price, Decimal(yearly))
                self.assertEqual(row.yearly_price, row.monthly_price * 10)
            for promo_code, price in config["promotions"].items():
                row = PromotionProductMarketPrice.objects.get(
                    market=market, product__code=promo_code,
                )
                self.assertEqual(row.price, Decimal(price))
        self.assertEqual(
            SellerPlan.objects.get(code="pro").features,
            ["original pro benefit"],
        )
        next_output, _ = self.run_seed("--apply")
        self.assertIn("40 preserved", next_output)
        self.assertEqual(SellerPlanMarketPrice.objects.count(), 20)
        self.assertEqual(PromotionProductMarketPrice.objects.count(), 20)

    def test_existing_custom_inactive_price_is_not_activated_or_replaced(self):
        market = Market.objects.get(code="GH")
        pro = SellerPlan.objects.get(code="pro")
        original = SellerPlanMarketPrice.objects.create(
            market=market, plan=pro,
            monthly_price=Decimal("999.00"),
            yearly_price=Decimal("9990.00"),
            active=False,
        )
        self.run_seed("--apply", "--market", "GH")
        original.refresh_from_db()
        self.assertEqual(original.monthly_price, Decimal("999.00"))
        self.assertEqual(original.yearly_price, Decimal("9990.00"))
        self.assertFalse(original.active)
        self.run_seed("--apply", "--overwrite", "--market", "GH")
        original.refresh_from_db()
        self.assertEqual(original.monthly_price, Decimal("150.00"))
        self.assertEqual(original.yearly_price, Decimal("1500.00"))
        self.assertFalse(original.active)

    def test_overwrite_cannot_run_accidentally_for_all_markets(self):
        with self.assertRaises(CommandError):
            self.run_seed("--overwrite")
        with self.assertRaises(CommandError):
            self.run_seed("--apply", "--overwrite")

    def test_wrong_market_currency_rolls_back_prior_country(self):
        ci = Market.objects.get(code="CI")
        ci.currency = "EUR"
        ci.save(update_fields=("currency", "updated_at"))
        with self.assertRaises(CommandError):
            self.run_seed("--apply", "--market", "GH", "--market", "CI")
        self.assertFalse(SellerPlanMarketPrice.objects.filter(market__code="GH").exists())
        self.assertFalse(PromotionProductMarketPrice.objects.filter(market__code="GH").exists())
