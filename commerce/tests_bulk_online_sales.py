"""Atomic seller checkout bulk edits must not mutate other listings."""
import json
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from categories.models import Category
from commerce.policy_models import CategoryCommercePolicy, ListingCommerceSettings
from listings.models import Listing
from sellers.models import SellerProfile


@override_settings(
    MARKETLIFT_COMMERCE_ENABLED=True,
    MARKETLIFT_COMMERCE_PROVIDER="stripe",
    STRIPE_SECRET_KEY="sk_test_stub",
    STRIPE_WEBHOOK_SECRET="whsec_stub",
    STRIPE_CONNECT_WEBHOOK_SECRET="whsec_stub",
)
class BulkOnlineSalesTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(
            email="bulk-seller@example.com",
            password="testpass123",
            full_name="Bulk Seller",
        )
        self.client.force_login(user)
        self.seller = SellerProfile.objects.create(
            user=user, display_name="Shop", country_code="BR",
            verified_at=timezone.now(), payment_verified_at=timezone.now(),
        )
        self.eligible = Category.objects.create(
            slug="bulk-electronics", name="Electronics",
        )
        self.classified = Category.objects.create(
            slug="bulk-vehicles", name="Vehicles",
        )
        CategoryCommercePolicy.objects.create(
            category=self.eligible,
            mode=CategoryCommercePolicy.Mode.OPTIONAL,
            pickup_allowed=True,
            shipping_allowed=True,
        )
        CategoryCommercePolicy.objects.create(
            category=self.classified,
            mode=CategoryCommercePolicy.Mode.DISABLED,
        )
        self.a = self.make_listing("A", self.eligible)
        self.b = self.make_listing("B", self.eligible)
        self.car = self.make_listing("Car", self.classified)

    def make_listing(self, title, category):
        return Listing.objects.create(
            seller=self.seller, category=category, title=title,
            description="Test listing", price=Decimal("50.00"),
            state="SP", state_code="SP", city="Sao Paulo",
            status=Listing.Status.PUBLISHED,
        )

    def update(self, *items):
        result = self.client.post(
            "/graphql/",
            json.dumps({
                "query": """mutation BulkCheckout($items: [ListingCheckoutConfigurationInput!]!) {
                    configureListingsCommerce(configurations: $items)
                }""",
                "variables": {"items": list(items)},
            }),
            content_type="application/json",
        )
        return result.json()

    def config(self, listing, **changes):
        return {
            "listingId": str(listing.pk),
            "checkoutEnabled": True,
            "stockQuantity": 5,
            "shippingEnabled": False,
            "localDeliveryEnabled": False,
            "pickupEnabled": True,
            **changes,
        }

    def test_eligible_listings_save_together(self):
        result = self.update(self.config(self.a), self.config(self.b, stockQuantity=9))
        self.assertNotIn("errors", result)
        self.assertTrue(result["data"]["configureListingsCommerce"])
        self.assertEqual(ListingCommerceSettings.objects.get(listing=self.a).stock_quantity, 5)
        self.assertEqual(ListingCommerceSettings.objects.get(listing=self.b).stock_quantity, 9)

    def test_ineligible_listing_rejects_entire_batch(self):
        result = self.update(self.config(self.a), self.config(self.car))
        self.assertIn("errors", result)
        self.assertFalse(ListingCommerceSettings.objects.filter(listing=self.a).exists())
        self.assertFalse(ListingCommerceSettings.objects.filter(listing=self.car).exists())

    def test_invalid_delivery_selection_rolls_back_first_listing(self):
        result = self.update(
            self.config(self.a),
            self.config(self.b, pickupEnabled=False),
        )
        self.assertIn("errors", result)
        self.assertFalse(ListingCommerceSettings.objects.filter(listing=self.a).exists())
        self.assertFalse(ListingCommerceSettings.objects.filter(listing=self.b).exists())

    def test_duplicate_id_is_rejected_without_partial_changes(self):
        result = self.update(self.config(self.a), self.config(self.a))
        self.assertIn("errors", result)
        self.assertFalse(ListingCommerceSettings.objects.filter(listing=self.a).exists())
