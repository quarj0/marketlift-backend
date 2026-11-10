"""Saved state for listing hearts should use lightweight server-filtered IDs."""
import json
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from categories.models import Category
from listings.models import Listing, SavedListing
from sellers.models import SellerProfile


class SavedListingIdsTests(TestCase):
    def test_only_public_non_owned_saved_listing_ids_are_exposed(self):
        User = get_user_model()
        buyer = User.objects.create_user(
            email="saved-ids-buyer@example.com", password="testpass123"
        )
        owner = User.objects.create_user(
            email="saved-ids-seller@example.com", password="testpass123"
        )
        seller = SellerProfile.objects.create(user=owner, display_name="Seller")
        buyer_seller = SellerProfile.objects.create(user=buyer, display_name="Buyer")
        category = Category.objects.create(slug="saved-id-test", name="Tests")
        other = Listing.objects.create(
            seller=seller, category=category, title="Public item",
            description="Test", price=Decimal("50.00"), state="SP",
            state_code="SP", city="Sao Paulo", status=Listing.Status.PUBLISHED,
        )
        owned = Listing.objects.create(
            seller=buyer_seller, category=category, title="Own item",
            description="Test", price=Decimal("40.00"), state="SP",
            state_code="SP", city="Sao Paulo", status=Listing.Status.PUBLISHED,
        )
        SavedListing.objects.create(user=buyer, listing=other)
        SavedListing.objects.create(user=buyer, listing=owned)
        self.client.force_login(buyer)
        response = self.client.post(
            "/graphql/",
            json.dumps({"query": "query { mySavedListingIds }"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("errors", response.json())
        self.assertEqual(response.json()["data"]["mySavedListingIds"], [str(other.pk)])
