"""Seed opt-in country prices without altering markets or shared plan benefits."""

from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from platform_settings.african_market_prices import AFRICAN_MARKET_PRICES
from platform_settings.models import (
    Market,
    PromotionProductMarketPrice,
    SellerPlanMarketPrice,
)
from promotions.models import PromotionProduct
from subscriptions.models import SellerPlan


class Command(BaseCommand):
    help = (
        "Preview African seller plan and promotion prices. Use --apply to fill "
        "missing rows; existing admin prices, plan benefits, Brazil and market "
        "enablement are preserved."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--market",
            action="append",
            type=str.upper,
            choices=tuple(AFRICAN_MARKET_PRICES),
            help="Restrict to a country code; repeat for more than one market.",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Write the proposed prices. Without this flag only preview.",
        )
        parser.add_argument(
            "--overwrite",
            action="store_true",
            help=(
                "With --apply, replace existing numeric prices but preserve "
                "their active/inactive state. Requires explicit operator choice."
            ),
        )

    def handle(self, *args, **options):
        if options["overwrite"] and not options["apply"]:
            raise CommandError("--overwrite requires --apply.")
        if options["overwrite"] and not options["market"]:
            raise CommandError("--overwrite requires at least one explicit --market.")

        codes = list(dict.fromkeys(options["market"] or list(AFRICAN_MARKET_PRICES)))
        applying = bool(options["apply"])
        overwrite = bool(options["overwrite"])

        markets = {
            row.code: row
            for row in Market.objects.filter(code__in=codes)
        }
        plans = {
            row.code: row
            for row in SellerPlan.objects.filter(
                code__in={"free", "basic", "pro", "business"}
            )
        }
        products = {
            row.code: row
            for row in PromotionProduct.objects.filter(
                code__in={"featured", "top_search", "urgent", "homepage"}
            )
        }

        counters = {"created": 0, "updated": 0, "preserved": 0, "missing": 0}

        def process_plan(market, plan, monthly, yearly):
            existing = SellerPlanMarketPrice.objects.filter(market=market, plan=plan).first()
            if existing is not None and not overwrite:
                counters["preserved"] += 1
                self.stdout.write(f"  keep plan {plan.code}: admin price unchanged")
                return
            if existing is not None:
                counters["updated"] += 1
                self.stdout.write(
                    f"  {'update' if applying else 'would update'} plan {plan.code}: "
                    f"{monthly}/{yearly} {market.currency} monthly/yearly"
                )
                if applying:
                    existing.monthly_price = Decimal(monthly)
                    existing.yearly_price = Decimal(yearly)
                    existing.save(update_fields=("monthly_price", "yearly_price", "updated_at"))
                return
            counters["created"] += 1
            self.stdout.write(
                f"  {'create' if applying else 'would create'} plan {plan.code}: "
                f"{monthly}/{yearly} {market.currency} monthly/yearly"
            )
            if applying:
                SellerPlanMarketPrice.objects.create(
                    market=market, plan=plan,
                    monthly_price=Decimal(monthly),
                    yearly_price=Decimal(yearly),
                    active=plan.active,
                )

        def process_promotion(market, product, price):
            existing = PromotionProductMarketPrice.objects.filter(
                market=market, product=product
            ).first()
            if existing is not None and not overwrite:
                counters["preserved"] += 1
                self.stdout.write(f"  keep promotion {product.code}: admin price unchanged")
                return
            if existing is not None:
                counters["updated"] += 1
                self.stdout.write(
                    f"  {'update' if applying else 'would update'} promotion "
                    f"{product.code}: {price} {market.currency}"
                )
                if applying:
                    existing.price = Decimal(price)
                    existing.save(update_fields=("price", "updated_at"))
                return
            counters["created"] += 1
            self.stdout.write(
                f"  {'create' if applying else 'would create'} promotion "
                f"{product.code}: {price} {market.currency}"
            )
            if applying:
                PromotionProductMarketPrice.objects.create(
                    market=market, product=product,
                    price=Decimal(price), active=product.active,
                )

        with transaction.atomic():
            for code in codes:
                market = markets.get(code)
                if market is None:
                    raise CommandError(
                        f"Market {code} is missing. Apply the market catalog migrations first."
                    )
                config = AFRICAN_MARKET_PRICES[code]
                if market.currency != config["currency"]:
                    raise CommandError(
                        f"Market {code} currency is {market.currency}; expected "
                        f"{config['currency']}. No prices have been committed."
                    )
                self.stdout.write(
                    f"{market.code} ({market.currency}): "
                    f"{'enabled' if market.is_enabled else 'disabled'}, "
                    "activation unchanged"
                )
                free = plans.get("free")
                if free is not None:
                    process_plan(market, free, "0.00", "0.00")
                else:
                    counters["missing"] += 1
                    self.stderr.write("  missing seller plan free; no plan was created")
                for plan_code, (monthly, yearly) in config["plans"].items():
                    plan = plans.get(plan_code)
                    if plan is None:
                        counters["missing"] += 1
                        self.stderr.write(
                            f"  missing seller plan {plan_code}; no plan was created"
                        )
                        continue
                    process_plan(market, plan, monthly, yearly)
                for product_code, price in config["promotions"].items():
                    product = products.get(product_code)
                    if product is None:
                        counters["missing"] += 1
                        self.stderr.write(
                            f"  missing promotion {product_code}; no product was created"
                        )
                        continue
                    process_promotion(market, product, price)

        self.stdout.write(
            self.style.SUCCESS(
                f"{'Applied' if applying else 'Preview only'}: "
                f"{counters['created']} {'created' if applying else 'would create'}, "
                f"{counters['updated']} {'updated' if applying else 'would update'}, "
                f"{counters['preserved']} preserved, {counters['missing']} missing. "
                "No market enablement or feature entitlements changed."
            )
        )
