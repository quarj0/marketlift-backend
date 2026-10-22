from django.test import TestCase

from accounts.models import User
from categories.models import Category
from listings.graphql.mutations import _require_other_seller_listing
from listings.models import Listing, SavedListing
from listings.querysets import with_listing_card_data
from marketlift.graphql.errors import DomainGraphQLError
from sellers.models import SellerProfile


class SellerCannotSaveOwnListingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            email="own-listing@example.invalid", password="test-password"
        )
        cls.buyer = User.objects.create_user(
            email="other-buyer@example.invalid", password="test-password"
        )
        cls.seller = SellerProfile.objects.create(user=cls.owner, display_name="Owner")
        cls.category = Category.objects.create(slug="test-owned-phones", name="Test phones")
        cls.listing = Listing.objects.create(
            seller=cls.seller,
            category=cls.category,
            title="Phone for sale",
            description="Seller should not save their own product.",
            state="São Paulo",
            state_code="SP",
            city="São Paulo",
            status=Listing.Status.PUBLISHED,
        )

    def test_seller_is_denied_saving_own_listing(self):
        with self.assertRaises(DomainGraphQLError) as error:
            _require_other_seller_listing(user=self.owner, listing=self.listing)
        self.assertEqual(error.exception.extensions["status"], 403)
        self.assertEqual(error.exception.extensions["code"], "CANNOT_SAVE_OWN_LISTING")

    def test_other_user_is_allowed_to_save_listing(self):
        _require_other_seller_listing(user=self.buyer, listing=self.listing)
        SavedListing.objects.create(user=self.buyer, listing=self.listing)
        self.assertTrue(
            SavedListing.objects.filter(user=self.buyer, listing=self.listing).exists()
        )

    def test_existing_owner_save_does_not_inflate_public_favorite_count(self):
        # Legacy self-saves can exist from before ownership was enforced.
        SavedListing.objects.create(user=self.owner, listing=self.listing)
        SavedListing.objects.create(user=self.buyer, listing=self.listing)
        row = with_listing_card_data(Listing.objects.filter(pk=self.listing.pk)).get()
        self.assertEqual(row.favorite_count, 1)
