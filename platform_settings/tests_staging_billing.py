from importlib import import_module
from types import SimpleNamespace

from django.apps import apps
from django.test import TestCase, override_settings

from platform_settings.market_catalog import ensure_market_catalog
from platform_settings.models import Market, SellerPlanMarketPrice, PromotionProductMarketPrice
from subscriptions.models import SellerPlan
from promotions.models import PromotionProduct


@override_settings(MARKETLIFT_ENV="staging", MARKETLIFT_PAYMENTS_ENABLED=True, STRIPE_SECRET_KEY="sk_test_example", STRIPE_WEBHOOK_SECRET="whsec_example")
class StagingBillingRepairTests(TestCase):
    def setUp(self):
        ensure_market_catalog()
        self.market = Market.objects.get(code="BR")
        self.market.payment_provider = "disabled"
        self.market.save()
        self.plan = SellerPlan.objects.create(code="repair-pro", name="Pro", monthly_price="89.90", yearly_price="899.00")
        self.product = PromotionProduct.objects.create(code="repair-featured", name="Featured", price="19.90", duration_days=7)

    def repair(self):
        module = import_module("platform_settings.migrations.0007_staging_brazil_billing_catalog")
        module.configure_staging_billing(apps, SimpleNamespace(connection=SimpleNamespace(alias="default")))

    def test_configures_only_sandbox_brazil_and_fills_missing_prices(self):
        self.repair()
        self.repair()
        self.market.refresh_from_db()
        self.assertEqual(self.market.payment_provider, "stripe")
        self.assertEqual(self.market.payment_methods, ["card"])
        self.assertEqual(str(SellerPlanMarketPrice.objects.get(plan=self.plan).monthly_price), "89.90")
        self.assertEqual(str(PromotionProductMarketPrice.objects.get(product=self.product).price), "19.90")
        self.assertFalse(SellerPlanMarketPrice.objects.exclude(market=self.market).exists())

    def test_preserves_custom_and_inactive_price_rows(self):
        row = SellerPlanMarketPrice.objects.create(market=self.market, plan=self.plan, monthly_price=12, yearly_price=120, active=False)
        self.repair()
        row.refresh_from_db()
        self.assertEqual(row.monthly_price, 12)
        self.assertFalse(row.active)

    @override_settings(MARKETLIFT_ENV="production")
    def test_production_is_untouched(self):
        self.repair()
        self.market.refresh_from_db()
        self.assertEqual(self.market.payment_provider, "disabled")
        self.assertFalse(SellerPlanMarketPrice.objects.filter(plan=self.plan).exists())

    @override_settings(STRIPE_SECRET_KEY="sk_live_example")
    def test_live_keys_never_enable_this_rollout(self):
        self.repair()
        self.market.refresh_from_db()
        self.assertEqual(self.market.payment_provider, "disabled")
        self.assertFalse(PromotionProductMarketPrice.objects.filter(product=self.product).exists())

    @override_settings(ALLOWED_HOSTS=["testserver"])
    def test_public_capabilities_report_push_readiness_without_exposing_keys(self):
        from unittest.mock import patch
        from notifications.web_push import WebPushError
        from rest_framework.test import APIClient
        with patch("notifications.web_push.web_push_public_key", return_value="public-key-for-browser"):
            result = APIClient().get("/api/v1/market/")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["webPush"], {"enabled": True})
        self.assertNotIn("public-key-for-browser", result.content.decode())
        with patch("notifications.web_push.web_push_public_key", side_effect=WebPushError("invalid private configuration")):
            result = APIClient().get("/api/v1/market/")
        self.assertEqual(result.json()["webPush"], {"enabled": False})
        self.assertNotIn("invalid private configuration", result.content.decode())
