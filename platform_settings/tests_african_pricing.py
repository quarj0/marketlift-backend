"""Non-destructive price catalog tests. No payment provider calls."""
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from platform_settings.market_catalog import ensure_market_catalog
from platform_settings.market_price_catalog import (
    MARKET_PRICE_CATALOG,
    seed_missing_market_prices,
)
from platform_settings.models import Market, SellerPlanMarketPrice, PromotionProductMarketPrice
from subscriptions.models import SellerPlan
from promotions.models import PromotionProduct


class AfricanPriceCatalogTests(TestCase):
    def setUp(self):
        ensure_market_catalog()
        for code, name in (
            ("free", "Free"), ("basic", "Basic"),
            ("pro", "Pro"), ("business", "Business"),
        ):
            SellerPlan.objects.get_or_create(
                code=code,
                defaults={
                    "name": name,
                    "monthly_price": Decimal("10.00") if code != "free" else Decimal("0"),
                    "yearly_price": Decimal("100.00") if code != "free" else Decimal("0"),
                },
            )
        for code in ("featured", "top_search", "urgent", "homepage"):
            PromotionProduct.objects.get_or_create(
                code=code,
                defaults={"name": code, "duration_days": 7, "price": Decimal("8.00")},
            )
        # Keep the test deterministic regardless of future catalog data migrations.
        # TestCase isolates these deletes; they never touch a real deployment.
        SellerPlanMarketPrice.objects.filter(market__code__in=MARKET_PRICE_CATALOG).delete()
        PromotionProductMarketPrice.objects.filter(
            market__code__in=MARKET_PRICE_CATALOG
        ).delete()

    def _seed(self, *, markets=None, dry_run=False):
        return seed_missing_market_prices(
            Market=Market,
            SellerPlan=SellerPlan,
            PromotionProduct=PromotionProduct,
            SellerPlanMarketPrice=SellerPlanMarketPrice,
            PromotionProductMarketPrice=PromotionProductMarketPrice,
            market_codes=markets,
            dry_run=dry_run,
        )

    def test_all_african_prices_seeded_without_enabling_countries(self):
        initial_flags = dict(Market.objects.values_list("code", "is_enabled"))
        brazil_plan_rows = list(
            SellerPlanMarketPrice.objects.filter(market__code="BR")
            .values_list("plan_id", "monthly_price", "yearly_price", "active")
        )
        brazil_promotion_rows = list(
            PromotionProductMarketPrice.objects.filter(market__code="BR")
            .values_list("product_id", "price", "active")
        )
        result = self._seed()
        for code, prices in MARKET_PRICE_CATALOG.items():
            market = Market.objects.get(code=code)
            self.assertEqual(market.currency, prices["currency"])
            self.assertEqual(
                SellerPlanMarketPrice.objects.filter(market=market).count(),
                len(prices["plans"]),
            )
            self.assertEqual(
                PromotionProductMarketPrice.objects.filter(market=market).count(),
                len(prices["promotions"]),
            )
            self.assertEqual(result[code]["plans"], len(prices["plans"]))
            self.assertEqual(result[code]["promotions"], len(prices["promotions"]))
            for plan_code, (monthly, yearly) in prices["plans"].items():
                row = SellerPlanMarketPrice.objects.get(
                    market=market, plan__code=plan_code
                )
                self.assertEqual(row.monthly_price, Decimal(monthly))
                self.assertEqual(row.yearly_price, Decimal(yearly))
            for promotion_code, amount in prices["promotions"].items():
                row = PromotionProductMarketPrice.objects.get(
                    market=market, product__code=promotion_code
                )
                self.assertEqual(row.price, Decimal(amount))
        self.assertEqual(
            initial_flags,
            dict(Market.objects.values_list("code", "is_enabled")),
        )
        self.assertEqual(
            brazil_plan_rows,
            list(
                SellerPlanMarketPrice.objects.filter(market__code="BR")
                .values_list("plan_id", "monthly_price", "yearly_price", "active")
            ),
        )
        self.assertEqual(
            brazil_promotion_rows,
            list(
                PromotionProductMarketPrice.objects.filter(market__code="BR")
                .values_list("product_id", "price", "active")
            ),
        )

    def test_prices_never_override_admin_values_or_disabled_rows(self):
        gh = Market.objects.get(code="GH")
        basic = SellerPlan.objects.get(code="basic")
        row = SellerPlanMarketPrice.objects.create(
            market=gh, plan=basic,
            monthly_price=Decimal("77.12"),
            yearly_price=Decimal("700.00"),
            active=False,
        )
        self._seed(markets=["GH"])
        row.refresh_from_db()
        self.assertEqual(row.monthly_price, Decimal("77.12"))
        self.assertEqual(row.yearly_price, Decimal("700.00"))
        self.assertFalse(row.active)
        again = self._seed(markets=["GH"])
        self.assertEqual(again["GH"]["plans"], 0)
        self.assertEqual(again["GH"]["promotions"], 0)

    def test_preview_does_not_write_prices(self):
        result = self._seed(markets=["GH"], dry_run=True)
        self.assertEqual(result["GH"]["plans"], 4)
        self.assertEqual(result["GH"]["promotions"], 4)
        self.assertFalse(
            SellerPlanMarketPrice.objects.filter(market__code="GH").exists()
        )

    def test_command_defaults_to_preview_then_applies(self):
        output = StringIO()
        call_command("seed_market_prices", "--market", "NG", stdout=output)
        self.assertIn("Preview only", output.getvalue())
        self.assertFalse(
            SellerPlanMarketPrice.objects.filter(market__code="NG").exists()
        )
        call_command("seed_market_prices", "--market", "NG", "--apply", stdout=StringIO())
        self.assertTrue(
            SellerPlanMarketPrice.objects.filter(
                market__code="NG", plan__code="pro"
            ).exists()
        )

    def test_bootstrap_catalog_preserves_admin_plan_features(self):
        basic = SellerPlan.objects.get(code="basic")
        basic.features = ["Admin-customized benefits"]
        basic.save(update_fields=("features", "updated_at"))
        featured = PromotionProduct.objects.get(code="featured")
        featured.description = "Admin-customized promotion"
        featured.save(update_fields=("description", "updated_at"))
        call_command(
            "seed_market_prices", "--market", "GH",
            "--apply", "--bootstrap-catalog", stdout=StringIO(),
        )
        basic.refresh_from_db()
        featured.refresh_from_db()
        self.assertEqual(basic.features, ["Admin-customized benefits"])
        self.assertEqual(featured.description, "Admin-customized promotion")

    def test_yearly_prices_are_ten_months_and_xof_whole_units(self):
        for code, catalog in MARKET_PRICE_CATALOG.items():
            for name, (monthly, yearly) in catalog["plans"].items():
                self.assertEqual(Decimal(yearly), Decimal(monthly) * 10, (code, name))
            if code == "CI":
                for amount in catalog["promotions"].values():
                    self.assertEqual(Decimal(amount) % 1, Decimal("0"))
