"""Regression coverage for admin-accessible African introductory price presets."""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase, override_settings

from platform_settings.africa_market_price_presets import AFRICA_PLAN_PRICES
from platform_settings.africa_price_service import (
    apply_africa_price_preset,
    price_preset_for_market,
)
from platform_settings.market_catalog import ensure_market_catalog
from platform_settings.models import (
    Market,
    PromotionProductMarketPrice,
    SellerPlanMarketPrice,
)


@override_settings(MARKETLIFT_ENV="development")
class AfricaPricePresetServiceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_marketplace_domain", verbosity=0)
        ensure_market_catalog()

    def test_preview_does_not_write_and_uses_local_currency(self):
        proposal = price_preset_for_market("gh")
        self.assertEqual(proposal["currency"], "GHS")
        self.assertEqual(proposal["plans"]["pro"][0], Decimal("99.00"))
        self.assertFalse(SellerPlanMarketPrice.objects.filter(market__code="GH").exists())

    def test_ghana_apply_is_idempotent_and_preserves_brazil_and_market_switches(self):
        before_brazil = list(SellerPlanMarketPrice.objects.filter(
            market__code="BR"
        ).values_list("plan__code", "monthly_price"))
        initial_market = list(Market.objects.values_list(
            "code", "is_enabled", "is_default", "payment_provider", "identity_provider"
        ))
        first = apply_africa_price_preset(code="GH")
        self.assertEqual(first.created, 8)
        self.assertTrue(first.pricing_ready, first.pricing_issues)
        again = apply_africa_price_preset(code="GH")
        self.assertEqual(again.created, 0)
        self.assertEqual(again.preserved, 8)
        self.assertEqual(
            before_brazil,
            list(SellerPlanMarketPrice.objects.filter(
                market__code="BR"
            ).values_list("plan__code", "monthly_price")),
        )
        self.assertEqual(initial_market, list(Market.objects.values_list(
            "code", "is_enabled", "is_default", "payment_provider", "identity_provider"
        )))
        self.assertFalse(PromotionProductMarketPrice.objects.filter(market__code="NG").exists())

    def test_existing_custom_prices_and_inactive_products_are_preserved(self):
        apply_africa_price_preset(code="GH")
        plan = SellerPlanMarketPrice.objects.get(market__code="GH", plan__code="pro")
        plan.monthly_price = Decimal("135.50")
        plan.active = False
        plan.save()
        second = apply_africa_price_preset(code="GH")
        self.assertEqual(second.updated, 0)
        plan.refresh_from_db()
        self.assertEqual(plan.monthly_price, Decimal("135.50"))
        self.assertFalse(plan.active)
        result = apply_africa_price_preset(code="GH", overwrite=True)
        self.assertEqual(result.updated, 1)
        plan.refresh_from_db()
        self.assertEqual(plan.monthly_price, AFRICA_PLAN_PRICES["GH"]["pro"][0])
        self.assertFalse(plan.active)

    @override_settings(MARKETLIFT_ENV="production")
    def test_never_changes_prices_in_production(self):
        with self.assertRaisesMessage(ValidationError, "non-production"):
            apply_africa_price_preset(code="GH")
        self.assertFalse(SellerPlanMarketPrice.objects.filter(market__code="GH").exists())

    def test_unknown_market_fails_without_mutation(self):
        with self.assertRaises(ValidationError):
            apply_africa_price_preset(code="BR")
        with self.assertRaises(ValidationError):
            price_preset_for_market("ZZ")
