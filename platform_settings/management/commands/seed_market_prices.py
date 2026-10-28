"""Preview or apply country-specific Marketlift plan and promotion prices."""

from django.core.management.base import BaseCommand
from django.db import transaction

from platform_settings.market_price_catalog import (
    MARKET_PRICE_CATALOG,
    seed_missing_market_prices,
)
from platform_settings.models import (
    Market,
    PromotionProductMarketPrice,
    SellerPlanMarketPrice,
)
from promotions.models import PromotionProduct
from subscriptions.models import SellerPlan


class Command(BaseCommand):
    help = (
        "Preview or fill missing prices for Ghana, Nigeria, Kenya, "
        "South Africa and Côte d'Ivoire. Never overrides existing prices."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--market",
            action="append",
            choices=sorted(MARKET_PRICE_CATALOG),
            dest="markets",
            help="Limit to one market; repeat for multiple countries.",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Insert missing rows. Without this flag, preview only.",
        )

    def handle(self, *args, **options):
        apply = bool(options["apply"])
        with transaction.atomic():
            result = seed_missing_market_prices(
                Market=Market,
                SellerPlan=SellerPlan,
                PromotionProduct=PromotionProduct,
                SellerPlanMarketPrice=SellerPlanMarketPrice,
                PromotionProductMarketPrice=PromotionProductMarketPrice,
                market_codes=options["markets"],
                dry_run=not apply,
            )
        mode = "Inserted" if apply else "Would insert"
        for code, counts in result.items():
            self.stdout.write(
                f"{code}: {mode} {counts['plans']} plan prices, "
                f"{counts['promotions']} promotion prices; "
                f"preserved {counts['existing']} existing rows; "
                f"{counts['catalog_missing']} missing market/catalog entries"
            )
        if any(counts["catalog_missing"] for counts in result.values()):
            self.stdout.write(self.style.WARNING(
                "Some plan/product definitions or market rows are missing. "
                "Run seed_marketplace_domain first, then seed_market_prices --apply."
            ))
        if not apply:
            self.stdout.write(
                "Preview only. Use --apply to create missing rows. "
                "No market is enabled by this command."
            )
