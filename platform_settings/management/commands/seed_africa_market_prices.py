"""Preview or seed country-specific subscription and promotion prices.

No market is enabled and no existing admin price is changed unless --overwrite
is explicitly requested. Dry-run is the default to make deployment safe.
"""
from __future__ import annotations

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from marketlift.markets.pricing import market_pricing_readiness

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


class Command(BaseCommand):
    help = (
        "Preview or seed introductory local-currency prices for GH, NG, KE, ZA "
        "and CI. Existing prices, enabled markets and Brazil are preserved."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--country",
            action="append",
            choices=sorted(AFRICA_PLAN_PRICES),
            help="Market code to seed; repeat for multiple markets (default: all African markets).",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Write missing prices. Without this option, print a dry-run only.",
        )
        parser.add_argument(
            "--overwrite",
            action="store_true",
            help="With --apply, intentionally replace existing numeric prices. "
            "Existing active/inactive switches are always preserved.",
        )
        parser.add_argument(
            "--verify",
            action="store_true",
            help="Read-only: fail if any selected market lacks active paid-plan or promotion prices.",
        )

    def handle(self, *args, **options):
        apply_changes = bool(options["apply"])
        overwrite = bool(options["overwrite"])
        verify = bool(options["verify"])
        environment = str(getattr(settings, "MARKETLIFT_ENV", "development")).strip().lower()
        if apply_changes and environment not in {
            "development", "dev", "staging", "test", "testing"
        }:
            raise CommandError(
                "Price writes are restricted to non-production development/staging. "
                "Run this command against the isolated DEV database only."
            )
        if verify and (apply_changes or overwrite):
            raise CommandError("--verify is read-only and cannot be combined with --apply or --overwrite.")
        if overwrite and not apply_changes:
            raise CommandError("--overwrite requires --apply.")
        if overwrite and not options.get("country"):
            raise CommandError(
                "--overwrite requires at least one explicit --country to avoid "
                "replacing every African market price."
            )
        selected = sorted(set(options.get("country") or AFRICA_PLAN_PRICES))
        markets = Market.objects.in_bulk(selected, field_name="code")
        absent = sorted(set(selected) - set(markets))
        if absent:
            raise CommandError(
                f"Missing market catalog rows: {', '.join(absent)}. Run migrations first."
            )
        # Reject wrong-currency catalog rows before any writes: prices are
        # local-currency business decisions, not FX-converted numbers.
        from marketlift.markets.profiles import get_market_profile

        for code in selected:
            expected_currency = get_market_profile(code).currency
            if markets[code].currency != expected_currency:
                raise CommandError(
                    f"Market {code} is configured in {markets[code].currency}; "
                    f"expected {expected_currency}. Fix its market configuration first."
                )
        required_plans = set().union(
            *(AFRICA_PLAN_PRICES[code] for code in selected)
        )
        required_products = set().union(
            *(AFRICA_PROMOTION_PRICES[code] for code in selected)
        )
        plans = {
            row.code: row
            for row in SellerPlan.objects.filter(code__in=required_plans)
        }
        products = {
            row.code: row
            for row in PromotionProduct.objects.filter(code__in=required_products)
        }
        missing_plans = sorted(required_plans - set(plans))
        missing_products = sorted(required_products - set(products))
        if missing_plans or missing_products:
            raise CommandError(
                "Missing seller plans or promotion products. Run "
                "'uv run python manage.py seed_marketplace_domain' first. "
                f"Plans: {', '.join(missing_plans) or 'none'}; "
                f"promotions: {', '.join(missing_products) or 'none'}."
            )

        if verify:
            blockers = []
            for code in selected:
                ready, issues = market_pricing_readiness(markets[code])
                self.stdout.write(
                    f"{'READY' if ready else 'INCOMPLETE'} {code} ({markets[code].currency})"
                )
                for issue in issues:
                    self.stdout.write(f"  - {issue}")
                    blockers.append(f"{code}: {issue}")
            if blockers:
                raise CommandError(
                    f"Market pricing verification failed: {len(blockers)} blocker(s) "
                    "across selected countries."
                )
            self.stdout.write(self.style.SUCCESS(
                f"Verified active seller plan and promotion prices: {', '.join(selected)}."
            ))
            return

        created = updated = untouched = 0
        with transaction.atomic():
            for code in selected:
                market = markets[code]
                currency = market.currency
                for plan_code, (monthly, yearly) in AFRICA_PLAN_PRICES[code].items():
                    plan = plans[plan_code]
                    row = SellerPlanMarketPrice.objects.filter(
                        market=market, plan=plan
                    ).first()
                    label = f"{code}/{plan_code} {currency} {monthly}/month, {yearly}/year"
                    if row is None:
                        if apply_changes:
                            SellerPlanMarketPrice.objects.get_or_create(
                                market=market,
                                plan=plan,
                                defaults={
                                    "monthly_price": monthly,
                                    "yearly_price": yearly,
                                    "active": plan.active,
                                },
                            )
                        created += 1
                        self.stdout.write(f"{'CREATE' if apply_changes else 'WOULD CREATE'} plan {label}")
                    elif overwrite and (row.monthly_price != monthly or row.yearly_price != yearly):
                        row.monthly_price, row.yearly_price = monthly, yearly
                        row.save(update_fields=("monthly_price", "yearly_price", "updated_at"))
                        updated += 1
                        self.stdout.write(f"UPDATE plan {label}")
                    else:
                        untouched += 1
                        self.stdout.write(f"KEEP plan {code}/{plan_code} (existing admin price)")
                for product_code, price in AFRICA_PROMOTION_PRICES[code].items():
                    product = products[product_code]
                    row = PromotionProductMarketPrice.objects.filter(
                        market=market, product=product
                    ).first()
                    label = f"{code}/{product_code} {currency} {price}"
                    if row is None:
                        if apply_changes:
                            PromotionProductMarketPrice.objects.get_or_create(
                                market=market,
                                product=product,
                                defaults={"price": price, "active": product.active},
                            )
                        created += 1
                        self.stdout.write(f"{'CREATE' if apply_changes else 'WOULD CREATE'} promo {label}")
                    elif overwrite and row.price != price:
                        row.price = price
                        row.save(update_fields=("price", "updated_at"))
                        updated += 1
                        self.stdout.write(f"UPDATE promo {label}")
                    else:
                        untouched += 1
                        self.stdout.write(f"KEEP promo {code}/{product_code} (existing admin price)")
        action = "Applied" if apply_changes else "Preview only; no writes"
        self.stdout.write(
            self.style.SUCCESS(
                f"{action}: {created} new, {updated} replaced, "
                f"{untouched} preserved; {', '.join(selected)}. "
                "Market activation and provider configuration unchanged."
            )
        )
