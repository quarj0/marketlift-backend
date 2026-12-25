from datetime import timedelta
from decimal import Decimal

from django.core.management import call_command
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase
from django.utils import timezone

from accounts.models import User
from audit.models import AuditEvent
from categories.models import Category
from listings.models import Listing
from listings.services import enforce_listing_limit
from marketlift.markets.service import invalidate_market_cache
from platform_settings.market_catalog import ensure_market_catalog
from platform_settings.models import Market, SellerPlanMarketPrice
from sellers.models import SellerProfile
from subscriptions.models import SellerPlan, SellerSubscription
from subscriptions.services import get_effective_plan


LIMITS = {"free": 15, "basic": 50, "pro": 200, "business": 600}
MONTHLY = {
    "free": Decimal("0.00"),
    "basic": Decimal("39.90"),
    "pro": Decimal("89.90"),
    "business": Decimal("199.90"),
}
YEARLY = {
    "free": Decimal("0.00"),
    "basic": Decimal("399.00"),
    "pro": Decimal("899.00"),
    "business": Decimal("1999.00"),
}


class ListingAllowanceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_marketplace_domain", verbosity=0)
        cls.category = Category.objects.get(slug="phones")

    def make_seller(self, code):
        user = User.objects.create_user(
            email=f"{code}-listing-allowance@example.invalid",
            full_name=f"{code} Seller",
        )
        seller = SellerProfile.objects.create(user=user, country_code="BR")
        if code != "free":
            SellerSubscription.objects.create(
                seller=seller,
                plan=SellerPlan.objects.get(code=code),
                promotion_credits_remaining=1,
            )
        return seller

    def add_listings(self, seller, count, *, prefix, **fields):
        Listing.objects.bulk_create([
            Listing(
                seller=seller,
                category=self.category,
                title=f"{prefix} {number}",
                slug=f"{prefix}-{number}",
                description="Local test listing",
                country_code="BR",
                status=Listing.Status.PUBLISHED,
                **fields,
            )
            for number in range(count)
        ])

    def test_seed_catalog_has_exact_allowances_and_original_prices(self):
        for plan in SellerPlan.objects.all():
            with self.subTest(plan=plan.code):
                self.assertEqual(plan.listing_limit, LIMITS[plan.code])
                self.assertEqual(plan.monthly_price, MONTHLY[plan.code])
                self.assertEqual(plan.yearly_price, YEARLY[plan.code])
                self.assertIn(f"{LIMITS[plan.code]} active listings", plan.features)
        self.assertEqual(SellerPlan.objects.count(), len(LIMITS))

    def test_seed_rerun_preserves_admin_managed_existing_plan(self):
        custom = SellerPlan.objects.get(code="basic")
        custom.listing_limit = 75
        custom.monthly_price = Decimal("42.50")
        custom.features = ["75 active listings", "Custom feature"]
        custom.save()
        call_command("seed_marketplace_domain", verbosity=0)
        custom.refresh_from_db()
        self.assertEqual(custom.listing_limit, 75)
        self.assertEqual(custom.monthly_price, Decimal("42.50"))
        self.assertEqual(custom.features, ["75 active listings", "Custom feature"])

    def test_each_active_plan_has_exact_quota_and_deleted_listing_releases_slot(self):
        for code, limit in LIMITS.items():
            with self.subTest(plan=code):
                seller = self.make_seller(code)
                self.assertEqual(get_effective_plan(seller).listing_limit, limit)
                self.add_listings(seller, limit - 1, prefix=f"{code}-live")
                # This record is retained for audit but does not occupy a slot.
                self.add_listings(
                    seller, 1, prefix=f"{code}-deleted",
                    seller_deleted_at=timezone.now(),
                )
                self.assertEqual(enforce_listing_limit(seller).listing_limit, limit)
                self.add_listings(seller, 1, prefix=f"{code}-last")
                with self.assertRaisesMessage(
                    ValidationError, f"allows {limit} active listings",
                ):
                    enforce_listing_limit(seller)
                seller.listings.filter(slug=f"{code}-last-0").update(
                    seller_deleted_at=timezone.now()
                )
                self.assertEqual(enforce_listing_limit(seller).listing_limit, limit)

    def test_catalog_and_dashboard_expose_authoritative_quota_without_price_changes(self):
        ensure_market_catalog()
        br = Market.objects.get(code="BR")
        gh = Market.objects.get(code="GH")
        gh.is_enabled = True
        gh.save(update_fields=["is_enabled", "updated_at"])
        invalidate_market_cache()
        self.addCleanup(invalidate_market_cache)
        for plan in SellerPlan.objects.exclude(code="free"):
            SellerPlanMarketPrice.objects.create(
                market=br, plan=plan,
                monthly_price=plan.monthly_price, yearly_price=plan.yearly_price,
            )
            SellerPlanMarketPrice.objects.create(
                market=gh, plan=plan,
                monthly_price=Decimal("123.45"), yearly_price=Decimal("1200.00"),
            )
        http = Client()
        query = """query Plans($countryCode:String){
            sellerPlans(countryCode:$countryCode){
                id listingLimit monthlyPrice yearlyPrice features currency countryCode
            }
        }"""
        for country, currency in (("BR", "BRL"), ("GH", "GHS")):
            response = http.post(
                "/graphql/", {"query": query, "variables": {"countryCode": country}},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("errors", response.json(), response.json())
            plans = {row["id"]: row for row in response.json()["data"]["sellerPlans"]}
            self.assertEqual(set(plans), set(LIMITS))
            for code, limit in LIMITS.items():
                row = plans[code]
                self.assertEqual(row["listingLimit"], limit)
                self.assertEqual(row["currency"], currency)
                expected_monthly = (
                    MONTHLY[code] if country == "BR" or code == "free" else Decimal("123.45")
                )
                self.assertEqual(Decimal(str(row["monthlyPrice"])), expected_monthly)
                self.assertIn(f"{limit} active listings", row["features"])

        for code, limit in LIMITS.items():
            seller = self.make_seller(code)
            http.force_login(seller.user)
            response = http.post(
                "/graphql/",
                {"query": "{ mySellerPlan { id listingLimit } mySellingDashboard { plan { used limit } } }"},
                content_type="application/json",
            )
            self.assertNotIn("errors", response.json(), response.json())
            self.assertEqual(
                response.json()["data"]["mySellerPlan"],
                {"id": code, "listingLimit": limit},
            )
            self.assertEqual(
                response.json()["data"]["mySellingDashboard"]["plan"],
                {"used": 0, "limit": limit},
            )

    def test_public_seller_catalog_can_read_all_600_in_stable_scoped_pages(self):
        seller = self.make_seller("business")
        other = self.make_seller("free")
        self.add_listings(seller, 600, prefix="storefront")
        self.add_listings(
            seller, 1, prefix="deleted-storefront", seller_deleted_at=timezone.now(),
        )
        draft = Listing.objects.create(
            seller=seller, category=self.category, title="Private draft",
            slug="draft-storefront", description="Not public", status=Listing.Status.DRAFT,
        )
        self.add_listings(other, 1, prefix="other-storefront")
        # Tie timestamps to prove the ID ordering is deterministic.
        seller.listings.all().update(created_at=timezone.now())
        expected = [
            str(pk) for pk in Listing.objects.public().filter(seller=seller)
            .order_by("-created_at", "-id").values_list("id", flat=True)
        ]
        self.assertEqual(len(expected), 600)
        query = """query Page($sellerId:ID!,$offset:Int!){
            listings(filters:{sellerId:$sellerId,sort:"newest"},limit:100,offset:$offset){id}
        }"""
        observed = []
        for offset in range(0, 701, 100):
            response = self.client.post(
                "/graphql/",
                {"query": query, "variables": {"sellerId": str(seller.pk), "offset": offset}},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("errors", response.json(), response.json())
            rows = response.json()["data"]["listings"]
            self.assertEqual(len(rows), 100 if offset < 600 else 0)
            observed.extend(row["id"] for row in rows)
        self.assertEqual(observed, expected)
        self.assertNotIn(str(draft.id), observed)


class ListingAllowanceMigrationTests(TransactionTestCase):
    def test_old_purchases_gain_slots_without_reset_or_destructive_rollback(self):
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
        old = ("subscriptions", "0004_sellerplan_stripe_product_id_and_more")
        new = ("subscriptions", "0005_raise_listing_allowances")
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        MigrationExecutor(connection).migrate([old])

        entries = [
            ("free", 5, 15, "5 active listings"),
            ("basic", 25, 50, "25 active listings"),
            ("pro", 100, 200, "100 active listings"),
            ("business", 300, 600, "300+ active listings"),
            ("private-custom", 780, 780, "780 active listings"),
        ]
        saved = {}
        for code, old_limit, new_limit, label in entries:
            plan = SellerPlan.objects.create(
                code=code,
                name=f"Admin label {code}",
                listing_limit=old_limit,
                monthly_price=Decimal("12.34"),
                yearly_price=Decimal("123.40"),
                stripe_product_id=f"existing-{code}",
                features=[label, "Custom benefits"],
                promotion_credits=7,
                visibility_weight=Decimal("1.42"),
                recommended=True,
                active=(code != "private-custom"),
                sort_order=9,
            )
            saved[code] = (plan.pk, new_limit)
        ensure_market_catalog()
        market = Market.objects.get(code="BR")
        br_price = SellerPlanMarketPrice.objects.create(
            plan_id=saved["pro"][0], market=market,
            monthly_price=Decimal("132.00"), yearly_price=Decimal("1320.00"),
        )
        user = User.objects.create_user(email="migration-seller@example.invalid")
        seller = SellerProfile.objects.create(user=user, country_code="BR")
        now = timezone.now()
        subscription = SellerSubscription.objects.create(
            seller=seller, plan_id=saved["pro"][0],
            current_period_start=now - timedelta(days=1),
            current_period_end=now + timedelta(days=29),
            promotion_credits_remaining=3,
            promotion_credits_next_at=now + timedelta(days=29),
            provider_subscription_id="existing-provider-subscription",
        )
        category = Category.objects.create(slug="migration-test", name="Migration fixture")
        listing = Listing.objects.create(
            seller=seller, category=category, title="Existing published listing",
            slug="migration-existing-listing", description="Existing listing",
            status=Listing.Status.PUBLISHED,
        )
        listing_before = Listing.objects.values().get(pk=listing.pk)
        subscription_before = SellerSubscription.objects.values().get(pk=subscription.pk)
        price_before = SellerPlanMarketPrice.objects.values().get(pk=br_price.pk)
        plan_before = {row["code"]: row for row in SellerPlan.objects.values()}

        # Exercise the actual migration executor with populated subscription and price rows.
        MigrationExecutor(connection).migrate([new])
        for code, (pk, new_limit) in saved.items():
            new_row = SellerPlan.objects.values().get(pk=pk)
            self.assertEqual(new_row["listing_limit"], new_limit)
            expected = plan_before[code]
            changed = new_limit != expected["listing_limit"]
            if changed:
                self.assertEqual(new_row["features"], [f"{new_limit} active listings", "Custom benefits"])
            else:
                self.assertEqual(new_row["features"], expected["features"])
            for key, value in expected.items():
                if key not in {"listing_limit", "features", "updated_at"}:
                    self.assertEqual(new_row[key], value, (code, key))

        self.assertEqual(
            SellerSubscription.objects.values().get(pk=subscription.pk), subscription_before,
        )
        self.assertEqual(
            SellerPlanMarketPrice.objects.values().get(pk=br_price.pk), price_before,
        )
        self.assertEqual(get_effective_plan(seller).listing_limit, 200)
        self.assertEqual(Listing.objects.values().get(pk=listing.pk), listing_before)
        self.assertEqual(
            AuditEvent.objects.filter(action="seller_plan.listing_allowance_migrated").count(), 4,
        )

        # Rollback does not take purchased capacity away. A nonstandard higher
        # admin grant on a standard code also survives a forward reapplication.
        MigrationExecutor(connection).migrate([old])
        self.assertEqual(SellerPlan.objects.get(code="pro").listing_limit, 200)
        business = SellerPlan.objects.get(code="business")
        business.listing_limit = 750
        business.features = ["750 active listings", "Custom benefits"]
        business.save()
        MigrationExecutor(connection).migrate([new])
        business.refresh_from_db()
        self.assertEqual(business.listing_limit, 750)
        self.assertEqual(business.features, ["750 active listings", "Custom benefits"])
        self.assertEqual(
            AuditEvent.objects.filter(action="seller_plan.listing_allowance_migrated").count(), 4,
        )
