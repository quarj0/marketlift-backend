"""Preview or apply country-specific Marketlift plan and promotion prices."""

import json
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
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
        parser.add_argument(
            "--bootstrap-catalog",
            action="store_true",
            help=(
                "With --apply, create any *missing* standard plan and promotion "
                "definitions first. Never overwrite existing plan benefits."
            ),
        )

    def handle(self, *args, **options):
        apply = bool(options["apply"])
        if options["bootstrap_catalog"] and not apply:
            raise CommandError("--bootstrap-catalog requires --apply.")
        with transaction.atomic():
            if options["bootstrap_catalog"]:
                self._bootstrap_missing_definitions()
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

    @staticmethod
    def _bootstrap_missing_definitions():
        """Load only absent canonical definitions without resetting admin edits."""
        base = Path(settings.BASE_DIR)
        plans = json.loads((base / "subscriptions/data/plans.json").read_text())
        products = json.loads((base / "promotions/data/products.json").read_text())
        for index, item in enumerate(plans):
            SellerPlan.objects.get_or_create(
                code=item["code"],
                defaults={
                    "name": item["name"],
                    "monthly_price": Decimal(item["monthly_price"]),
                    "yearly_price": Decimal(item["yearly_price"]),
                    "listing_limit": item["listing_limit"],
                    "promotion_credits": item["promotion_credits"],
                    "features": item["features"],
                    "visibility_weight": Decimal(item["visibility_weight"]),
                    "recommended": item.get("recommended", False),
                    "active": True,
                    "sort_order": index,
                },
            )
        for index, item in enumerate(products):
            PromotionProduct.objects.get_or_create(
                code=item["code"],
                defaults={
                    "name": item["name"],
                    "description": item["description"],
                    "duration_days": item["duration_days"],
                    "price": Decimal(item["price"]),
                    "active": True,
                    "sort_order": index,
                },
            )
