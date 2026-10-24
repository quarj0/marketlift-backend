from datetime import timedelta
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from accounts.models import User
from audit.models import AuditEvent
from categories.models import Category, CategoryField
from listings.models import Listing, ListingAttribute
from listings.services import update_listing
from payments.commerce_models import ListingCommerceSettings
from promotions.models import ListingPromotion, PromotionProduct
from sellers.models import SellerProfile


class CategoryCorrectionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="category@example.com", password="testpass123", full_name="Seller")
        self.seller = SellerProfile.objects.create(user=self.user, country_code="BR")
        self.other = Category.objects.create(slug="other-correction", name="Other", condition_enabled=False, minimum_images=0)
        self.flash = Category.objects.create(slug="flash-correction", name="Flash Drives", condition_enabled=False, minimum_images=0)
        CategoryField.objects.create(category=self.flash, key="capacity", label="Capacity", field_type="number", required=True)
        self.listing = Listing.objects.create(seller=self.seller, category=self.other, title="Flash drive", description="A flash drive", price=28, country_code="BR", state="São Paulo", state_code="SP", city="São Paulo", status="published")
        self.checkout = ListingCommerceSettings.objects.create(listing=self.listing, checkout_enabled=True)

    def update(self, **kwargs):
        return update_listing(listing=self.listing, category=kwargs.pop("category", self.flash), title="Flash drive", description="A flash drive", price=28, state="São Paulo", state_code="SP", city="São Paulo", country_code="BR", attributes=kwargs.pop("attributes", {"capacity": 32}), **kwargs)

    def test_published_category_correction_preserves_identity_promotion_and_publication(self):
        product = PromotionProduct.objects.create(code="top_search", name="Top of Search", price=15, duration_days=3)
        promotion = ListingPromotion.objects.create(listing=self.listing, product=product, ends_at=timezone.now() + timedelta(days=3))
        old_slug = self.listing.slug
        self.update()
        self.listing.refresh_from_db()
        self.checkout.refresh_from_db()
        promotion.refresh_from_db()
        self.assertEqual(self.listing.category, self.flash)
        self.assertEqual(self.listing.slug, old_slug)
        self.assertEqual(self.listing.status, "published")
        self.assertFalse(self.checkout.checkout_enabled)
        self.assertIsNone(promotion.cancelled_at)
        audit = AuditEvent.objects.get(action="listing.category_changed")
        self.assertEqual(audit.metadata["previous_category"], self.other.slug)
        self.assertEqual(audit.metadata["category"], self.flash.slug)

    def test_invalid_new_category_details_do_not_change_category_or_checkout(self):
        with self.assertRaises(ValidationError):
            self.update(attributes={})
        self.listing.refresh_from_db()
        self.checkout.refresh_from_db()
        self.assertEqual(self.listing.category, self.other)
        self.assertTrue(self.checkout.checkout_enabled)
        self.assertFalse(AuditEvent.objects.filter(action="listing.category_changed").exists())

    def test_published_correction_enforces_new_photo_minimum_atomically(self):
        self.flash.minimum_images = 2
        self.flash.save()
        with self.assertRaises(ValidationError):
            self.update()
        self.listing.refresh_from_db()
        self.checkout.refresh_from_db()
        self.assertEqual(self.listing.category, self.other)
        self.assertTrue(self.checkout.checkout_enabled)
        self.assertFalse(ListingAttribute.objects.filter(listing=self.listing).exists())

    def test_same_category_edit_keeps_checkout_preference(self):
        self.update(category=self.other, attributes={})
        self.checkout.refresh_from_db()
        self.assertTrue(self.checkout.checkout_enabled)
        self.assertFalse(AuditEvent.objects.filter(action="listing.category_changed").exists())

    def test_uncategorized_draft_can_be_corrected(self):
        self.listing.category = None
        self.listing.status = "draft"
        self.listing.save()
        self.update()
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.category, self.flash)
        self.assertEqual(self.listing.status, "draft")
        self.assertEqual(AuditEvent.objects.get(action="listing.category_changed").metadata["previous_category"], "")
