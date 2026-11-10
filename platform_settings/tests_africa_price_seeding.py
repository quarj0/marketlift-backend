from __future__ import annotations

from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from marketlift.markets.pricing import market_pricing_readiness
from platform_settings.africa_market_price_presets import (
    AFRICA_PLAN_PRICES,
    AFRICA_PROMOTION_PRICES,
)
from platform_settings.market_catalog import ensure_market_catalog
from platform_settings.models import (
    Market,
    PromotionProductMarketPrice,
    SellerPlanMarketPrice,
)
from promotions.models import PromotionProduct
from subscriptions.models import SellerPlan


class AfricaPriceSeedingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_marketplace_domain", verbosity=0)
        ensure_market_catalog()

    def _seed(self, *args):
        out = StringIO()
        call_command("seed_africa_market_prices", *args, stdout=out)
        return out.getvalue()

    def test_preview_is_read_only(self):
        before = {
            code: (
                SellerPlanMarketPrice.objects.filter(market__code=code).count(),
                PromotionProductMarketPrice.objects.filter(market__code=code).count(),
            )
            for code in AFRICA_PLAN_PRICES
        }
        result = self._seed("--country", "GH")
        self.assertIn("Preview only", result)
        self.assertEqual(
            before["GH"],
            (
                SellerPlanMarketPrice.objects.filter(market__code="GH").count(),
                PromotionProductMarketPrice.objects.filter(market__code="GH").count(),
            ),
        )

    def test_apply_seeds_all_five_without_changing_brazil_or_market_activation(self):
        br_plans_before = list(
            SellerPlanMarketPrice.objects.filter(market__code="BR")
            .values_list("plan__code", "monthly_price", "yearly_price", "active")
        )
        br_promos_before = list(
            PromotionProductMarketPrice.objects.filter(market__code="BR")
            .values_list("product__code", "price", "active")
        )
        market_states_before = list(
            Market.objects.order_by("code")
            .values_list("code", "is_enabled", "is_default", "payment_provider", "identity_provider")
        )

        self._seed("--apply")
        for code, presets in AFRICA_PLAN_PRICES.items():
            market = Market.objects.get(code=code)
            for plan_code, (monthly, yearly) in presets.items():
                row = SellerPlanMarketPrice.objects.get(
                    market=market, plan__code=plan_code
                )
                self.assertEqual(row.monthly_price, monthly)
                self.assertEqual(row.yearly_price, yearly)
            for product_code, price in AFRICA_PROMOTION_PRICES[code].items():
                row = PromotionProductMarketPrice.objects.get(
                    market=market, product__code=product_code
                )
                self.assertEqual(row.price, price)
            ready, issues = market_pricing_readiness(market)
            self.assertTrue(ready, issues)
        self.assertEqual(
            br_plans_before,
            list(SellerPlanMarketPrice.objects.filter(market__code="BR")
                 .values_list("plan__code", "monthly_price", "yearly_price", "active")),
        )
        self.assertEqual(
            br_promos_before,
            list(PromotionProductMarketPrice.objects.filter(market__code="BR")
                 .values_list("product__code", "price", "active")),
        )
        self.assertEqual(
            market_states_before,
            list(Market.objects.order_by("code")
                 .values_list("code", "is_enabled", "is_default", "payment_provider", "identity_provider")),
        )

    def test_second_apply_does_not_overwrite_admin_edits_or_inactive_status(self):
        self._seed("--apply", "--country", "GH")
        row = SellerPlanMarketPrice.objects.get(
            market__code="GH", plan__code="pro"
        )
        row.monthly_price = Decimal("135.50")
        row.active = False
        row.save()
        self._seed("--apply", "--country", "GH")
        row.refresh_from_db()
        self.assertEqual(row.monthly_price, Decimal("135.50"))
        self.assertFalse(row.active)

        # Explicit overwrite affects amounts only, not administrator activation.
        self._seed("--apply", "--overwrite", "--country", "GH")
        row.refresh_from_db()
        self.assertEqual(row.monthly_price, AFRICA_PLAN_PRICES["GH"]["pro"][0])
        self.assertFalse(row.active)

    def test_single_market_does_not_touch_other_market(self):
        self._seed("--apply", "--country", "NG")
        self.assertTrue(
            SellerPlanMarketPrice.objects.filter(
                market__code="NG", plan__code="pro"
            ).exists()
        )
        self.assertFalse(
            SellerPlanMarketPrice.objects.filter(
                market__code="KE", plan__code="pro"
            ).exists()
        )

    def test_overwrite_requires_apply(self):
        with self.assertRaises(CommandError):
            self._seed("--overwrite", "--country", "GH")

    def test_overwrite_requires_explicit_market(self):
        with self.assertRaises(CommandError):
            self._seed("--apply", "--overwrite")

    def test_currency_mismatch_fails_before_writing_any_market_prices(self):
        gh = Market.objects.get(code="GH")
        gh.currency = "BRL"
        gh.save(update_fields=("currency", "updated_at"))
        with self.assertRaises(CommandError):
            self._seed("--apply", "--country", "GH", "--country", "NG")
        self.assertFalse(
            SellerPlanMarketPrice.objects.filter(market__code__in=["GH", "NG"]).exists()
        )
        self.assertFalse(
            PromotionProductMarketPrice.objects.filter(market__code__in=["GH", "NG"]).exists()
        )

    @override_settings(MARKETLIFT_ENV="production", IS_PRODUCTION=True)
    def test_apply_refuses_to_write_production_prices(self):
        with self.assertRaisesMessage(CommandError, "non-production"):
            self._seed("--apply", "--country", "GH")
        self.assertFalse(SellerPlanMarketPrice.objects.filter(market__code="GH").exists())
        self.assertFalse(PromotionProductMarketPrice.objects.filter(market__code="GH").exists())

    def test_verify_checks_price_completeness_without_writing(self):
        with self.assertRaisesMessage(CommandError, "verification failed"):
            self._seed("--verify", "--country", "GH")
        self.assertFalse(SellerPlanMarketPrice.objects.filter(market__code="GH").exists())

        self._seed("--apply", "--country", "GH")
        result = self._seed("--verify", "--country", "GH")
        self.assertIn("Verified active seller plan", result)

        # An inactive paid price is not available for subscriptions.
        pro = SellerPlanMarketPrice.objects.get(market__code="GH", plan__code="pro")
        pro.active = False
        pro.save(update_fields=("active", "updated_at"))
        with self.assertRaisesMessage(CommandError, "verification failed"):
            self._seed("--verify", "--country", "GH")

    def test_verify_and_apply_are_mutually_exclusive(self):
        with self.assertRaisesMessage(CommandError, "read-only"):
            self._seed("--verify", "--apply", "--country", "GH")
