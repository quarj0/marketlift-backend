"""Real PostgreSQL races at the seller publication boundary."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, BrokenBarrierError
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection, connections
from django.test import Client, TransactionTestCase, override_settings

from accounts.models import User
from categories.models import Category
from listings.models import Listing
from listings.services import enforce_listing_limit
from marketlift.location.contracts import LocationCandidate
from marketlift.location.tokens import encode_location_token
from sellers.models import SellerProfile
from subscriptions.models import SellerPlan, SellerSubscription
from subscriptions.services import cancel_subscription


@override_settings(
    ALLOWED_HOSTS=["testserver"],
    MARKETLIFT_IDENTITY_VERIFICATION_ENABLED=False,
)
class ListingQuotaConcurrencyTests(TransactionTestCase):
    def setUp(self):
        call_command("seed_marketplace_domain", verbosity=0)
        self.user = User.objects.create_user(
            email="quota-race@example.invalid", full_name="Quota race seller",
        )
        self.seller = SellerProfile.objects.create(user=self.user, country_code="BR")
        self.category = Category.objects.create(
            slug="quota-race-service", name="Quota race services",
            parent=Category.objects.get(slug="services"), pricing_mode="optional",
            condition_enabled=False, condition_required=False,
        )
        self.location = encode_location_token(
            LocationCandidate(
                latitude=-23.55, longitude=-46.63, label="São Paulo",
                country_code="BR", state="São Paulo", state_code="SP",
                city="São Paulo", district="Centro", provider="test",
            )
        )

    def seed_active(self, code):
        plan = SellerPlan.objects.get(code=code)
        if code != "free":
            SellerSubscription.objects.create(seller=self.seller, plan=plan)
        Listing.objects.bulk_create([
            Listing(
                seller=self.seller, category=self.category,
                title=f"Inventory {i}", slug=f"quota-race-inventory-{i}",
                description="Existing fixture",
                status=Listing.Status.PUBLISHED,
            )
            for i in range(plan.listing_limit - 1)
        ])
        return plan.listing_limit

    def paused_listing(self):
        return Listing.objects.create(
            seller=self.seller, category=self.category,
            title="Previously published service", slug="quota-race-paused",
            description="Existing paused listing fixture", country_code="BR",
            status=Listing.Status.PAUSED,
        )

    def active_count(self):
        return self.seller.listings.filter(
            status=Listing.Status.PUBLISHED, seller_deleted_at__isnull=True,
        ).count()

    def post(self, title):
        return {
            "query": """
                mutation Post($input: ListingInput!) {
                    createAndPublishListing(input: $input) { id status }
                }
            """,
            "variables": {"input": {
                "categoryId": self.category.slug, "title": title,
                "description": "Concurrent service publication fixture",
                "countryCode": "BR", "locationToken": self.location,
                "price": 50, "imageUploadIds": [],
            }},
        }

    def resume(self, listing):
        return {
            "query": "mutation Resume($id:ID!){publishListing(listingId:$id){id status}}",
            "variables": {"id": str(listing.pk)},
        }

    def concurrently(self, *operations):
        start = Barrier(len(operations))

        def task(operation):
            connections.close_all()
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET statement_timeout = '12s'")
                    cursor.execute("SET lock_timeout = '10s'")
                if callable(operation):
                    start.wait(timeout=10)
                    operation()
                    return None
                client = Client(enforce_csrf_checks=True)
                client.force_login(User.objects.get(pk=self.user.pk))
                csrf = client.get("/api/v1/auth/csrf/").json()["csrfToken"]
                start.wait(timeout=10)
                response = client.post(
                    "/graphql/", operation, content_type="application/json",
                    HTTP_X_CSRFTOKEN=csrf,
                )
                if response.status_code != 200:
                    raise AssertionError(f"Unexpected HTTP {response.status_code}")
                return response.json()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(operations)) as pool:
            futures = [pool.submit(task, operation) for operation in operations]
            return [future.result(timeout=25) for future in futures]

    def at_contested_boundary(self, *operations):
        # Force both transactions to finish quota validation before either
        # commits whenever the code lacks a per-seller lock. With correct locking,
        # only one reaches this rendezvous and the other sees the updated count.
        checked = Barrier(2)

        def synchronized_check(*args, **kwargs):
            plan = enforce_listing_limit(*args, **kwargs)
            try:
                checked.wait(timeout=1.5)
            except BrokenBarrierError:
                pass
            return plan

        with patch("listings.services.enforce_listing_limit", synchronized_check):
            return self.concurrently(*operations)

    def assert_one_success(self, responses, limit):
        accepted = [response for response in responses if not response.get("errors")]
        denied = [response for response in responses if response.get("errors")]
        self.assertEqual(len(accepted), 1, responses)
        self.assertEqual(len(denied), 1, responses)
        self.assertIn(f"allows {limit} active listings", str(denied[0]))
        self.assertEqual(self.active_count(), limit)
        self.assertFalse(self.seller.listings.filter(status=Listing.Status.DRAFT).exists())

    def test_free_concurrent_create_and_reactivate_share_final_slot(self):
        limit = self.seed_active("free")
        paused = self.paused_listing()
        responses = self.at_contested_boundary(
            self.post("Concurrent create"), self.resume(paused),
        )
        self.assert_one_success(responses, limit)

    def test_paid_concurrent_creates_share_final_slot_without_lock_cycle(self):
        limit = self.seed_active("basic")
        responses = self.at_contested_boundary(
            self.post("Concurrent create one"), self.post("Concurrent create two"),
        )
        self.assert_one_success(responses, limit)

    def test_same_listing_concurrent_reactivation_is_idempotent(self):
        limit = self.seed_active("free")
        paused = self.paused_listing()
        responses = self.at_contested_boundary(self.resume(paused), self.resume(paused))
        for response in responses:
            self.assertNotIn("errors", response, response)
            self.assertEqual(
                response["data"]["publishListing"],
                {"id": str(paused.pk), "status": "published"},
            )
        self.assertEqual(self.active_count(), limit)

    def test_publication_and_paid_cancellation_share_ordered_seller_lock(self):
        limit = self.seed_active("basic")

        def cancel():
            seller = SellerProfile.objects.get(pk=self.seller.pk)
            cancel_subscription(seller=seller, at_period_end=False)

        response, _ = self.concurrently(self.post("Publication during cancellation"), cancel)
        if response.get("errors"):
            self.assertIn("Free plan allows 15 active listings", str(response))
            self.assertEqual(self.active_count(), limit - 1)
        else:
            self.assertEqual(self.active_count(), limit)
        self.assertEqual(
            SellerSubscription.objects.get(seller=self.seller).status,
            SellerSubscription.Status.CANCELLED,
        )
        self.assertFalse(self.seller.listings.filter(status=Listing.Status.DRAFT).exists())
