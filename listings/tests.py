from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase

from accounts.models import User
from categories.models import Category, CategoryField
from promotions.models import PromotionProduct
from sellers.models import SellerProfile
from subscriptions.models import SellerPlan

from .models import Listing, ListingMedia
from .search import apply_listing_filters
from .services import _listing_max_images, _validate_scalar, create_listing, publish_listing, record_listing_view, update_listing


class MarketplaceDomainTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_marketplace_domain", verbosity=0)
        cls.user = User.objects.create_user(
            email="seller@example.com",
            password="password123",
            full_name="Seller Example",
            state="São Paulo",
            state_code="SP",
            city="São Paulo",
        )
        cls.seller = SellerProfile.objects.create(
            user=cls.user, display_name="Seller Example"
        )
        cls.category = Category.objects.get(slug="phones")

    def test_category_specific_photo_caps(self):
        self.assertEqual(_listing_max_images(self.category), 6)
        self.assertEqual(_listing_max_images(Category.objects.get(slug="vehicles")), 10)
        self.assertEqual(
            _listing_max_images(Category.objects.get(slug="properties")), 7
        )

    def test_listing_view_counts_unique_signed_in_viewer_once(self):
        buyer = User.objects.create_user(
            email="buyer-view@example.com",
            password="password123",
            full_name="Buyer Viewer",
        )
        listing = Listing.objects.create(
            seller=self.seller,
            category=self.category,
            title="Viewed listing",
            description="Listing used for view count tests.",
            state="São Paulo",
            state_code="SP",
            city="São Paulo",
            status=Listing.Status.PUBLISHED,
        )

        self.assertEqual(record_listing_view(listing=listing, user=buyer), 1)
        self.assertEqual(record_listing_view(listing=listing, user=buyer), 1)
        listing.refresh_from_db()
        self.assertEqual(listing.views, 1)

    def test_listing_view_does_not_count_seller_self_view(self):
        listing = Listing.objects.create(
            seller=self.seller,
            category=self.category,
            title="Seller view listing",
            description="Self views should not affect public interest counts.",
            state="São Paulo",
            state_code="SP",
            city="São Paulo",
            status=Listing.Status.PUBLISHED,
        )

        self.assertEqual(record_listing_view(listing=listing, user=self.user), 0)
        listing.refresh_from_db()
        self.assertEqual(listing.views, 0)

    def test_anonymous_listing_view_increments_when_recorded(self):
        listing = Listing.objects.create(
            seller=self.seller,
            category=self.category,
            title="Anonymous viewed listing",
            description="Anonymous view counter test.",
            state="São Paulo",
            state_code="SP",
            city="São Paulo",
            status=Listing.Status.PUBLISHED,
        )

        self.assertEqual(record_listing_view(listing=listing), 1)
        self.assertEqual(record_listing_view(listing=listing), 2)


    def test_category_change_rechecks_retained_photo_cap(self):
        vehicle_category = Category.objects.get(slug="vehicles")
        listing = Listing.objects.create(
            seller=self.seller,
            category=vehicle_category,
            title="Vehicle with many photos",
            description="Vehicle listing used to verify category changes.",
            price=Decimal("10000.00"),
            condition=Listing.Condition.USED,
            state="São Paulo",
            state_code="SP",
            city="São Paulo",
            country_code="BR",
            status=Listing.Status.DRAFT,
        )
        ListingMedia.objects.bulk_create(
            [
                ListingMedia(
                    listing=listing,
                    url=f"https://example.com/car-{index}.jpg",
                    sort_order=index,
                    is_primary=index == 0,
                )
                for index in range(7)
            ]
        )
        payload = self.listing_payload()
        payload.pop("seller")
        payload.pop("image_urls")
        payload["listing"] = listing
        with self.assertRaisesMessage(ValidationError, "at most 6 images"):
            update_listing(**payload)
        listing.refresh_from_db()
        self.assertEqual(listing.category, vehicle_category)

    def listing_payload(self, title="iPhone 15 Pro"):
        return {
            "seller": self.seller,
            "category": self.category,
            "title": title,
            "description": "Well maintained phone with original box.",
            "price": "5790.00",
            "condition": Listing.Condition.LIKE_NEW,
            "state": "São Paulo",
            "state_code": "SP",
            "city": "São Paulo",
            "attributes": {
                "brand": "apple",
                "model": "iPhone 15 Pro",
                "storage_gb": "256",
            },
            "image_urls": [
                f"https://example.com/phone-{index}.jpg" for index in range(5)
            ],
        }

    def test_seed_matches_frontend_domain_counts(self):
        self.assertEqual(Category.objects.count(), 13)
        self.assertEqual(
            sum(category.fields.count() for category in Category.objects.all()), 99
        )
        self.assertEqual(SellerPlan.objects.count(), 4)
        self.assertEqual(PromotionProduct.objects.count(), 4)

    def test_listing_validates_dynamic_required_fields(self):
        payload = self.listing_payload()
        payload["attributes"] = {"brand": "apple"}

        with self.assertRaises(ValidationError):
            create_listing(**payload)

    def test_listing_can_publish_and_category_delete_removes_public_visibility(self):
        listing = create_listing(**self.listing_payload())
        publish_listing(listing)

        self.assertEqual(listing.status, Listing.Status.PUBLISHED)
        self.assertTrue(Listing.objects.public().filter(pk=listing.pk).exists())

        self.category.delete()
        listing.refresh_from_db()

        self.assertIsNone(listing.category_id)
        self.assertEqual(listing.category_slug_snapshot, "phones")
        self.assertFalse(Listing.objects.public().filter(pk=listing.pk).exists())

    def test_legacy_draft_above_photo_cap_cannot_be_published(self):
        listing = create_listing(**self.listing_payload())
        ListingMedia.objects.bulk_create(
            [
                ListingMedia(
                    listing=listing,
                    url=f"https://example.com/legacy-{index}.jpg",
                    sort_order=index + 5,
                )
                for index in range(2)
            ]
        )
        with self.assertRaisesMessage(
            ValidationError, "Use no more than 6 photos before publishing"
        ):
            publish_listing(listing)
        listing.refresh_from_db()
        self.assertEqual(listing.status, Listing.Status.DRAFT)

    def test_free_plan_listing_limit_is_enforced(self):
        for index in range(15):
            listing = create_listing(**self.listing_payload(title=f"Phone {index}"))
            publish_listing(listing)

        overflow = create_listing(**self.listing_payload(title="Phone 16"))
        with self.assertRaisesMessage(ValidationError, "Free plan allows 15 active listings"):
            publish_listing(overflow)

    def test_rejected_listing_is_final_for_seller_editing(self):
        listing = create_listing(**self.listing_payload())
        listing.status = Listing.Status.REJECTED
        listing.save(update_fields=("status", "updated_at"))

        with self.assertRaises(ValidationError):
            update_listing(
                listing=listing,
                category=self.category,
                title="Changed title",
                description=listing.description,
                price=listing.price,
                condition=listing.condition,
                state=listing.state,
                state_code=listing.state_code,
                city=listing.city,
                attributes={
                    "brand": "apple",
                    "model": "iPhone 15 Pro",
                    "storage_gb": "256",
                },
            )

        with self.assertRaises(ValidationError):
            publish_listing(listing)

    def test_listing_rejects_non_brazilian_state_code(self):
        payload = self.listing_payload()
        payload.update(state="Georgia", state_code="GA", city="Accra")
        with self.assertRaises(ValidationError):
            create_listing(**payload)

    def test_listing_rejects_future_year(self):
        year_field = self.category.fields.get(key="storage_gb")
        year_field.key = "year"
        year_field.save(update_fields=("key", "updated_at"))
        payload = self.listing_payload()
        payload["attributes"] = {
            "brand": "apple",
            "model": "iPhone 15 Pro",
            "year": str(date.today().year + 1),
        }

        with self.assertRaises(ValidationError):
            create_listing(**payload)

    def test_vehicle_listing_accepts_next_model_year(self):
        category = Category.objects.create(slug="cars", name="Cars")
        field = CategoryField.objects.create(
            category=category,
            key="year",
            label="Model year",
            field_type=CategoryField.FieldType.SELECT,
            allow_custom_value=True,
        )

        self.assertEqual(
            _validate_scalar(field, str(date.today().year + 1)),
            str(date.today().year + 1),
        )
        with self.assertRaises(ValidationError):
            _validate_scalar(field, str(date.today().year + 2))

    def test_parent_category_filter_includes_descendant_listings(self):
        parent = Category.objects.get(slug="electronics")
        self.category.parent = parent
        self.category.save(update_fields=("parent", "updated_at"))
        listing = create_listing(**self.listing_payload())
        publish_listing(listing)

        self.assertQuerySetEqual(
            apply_listing_filters(
                Listing.objects.public(), {"category": "electronics"}
            ),
            [listing],
        )
        self.assertQuerySetEqual(
            apply_listing_filters(Listing.objects.public(), {"category": "phones"}),
            [listing],
        )

    def test_price_only_edit_keeps_existing_resolved_location(self):
        listing = create_listing(**self.listing_payload())
        listing.location_provider = "google"
        listing.location_provider_id = "place-1"
        listing.save(
            update_fields=("location_provider", "location_provider_id", "updated_at")
        )

        with self.settings(MARKETLIFT_REQUIRE_RESOLVED_LISTING_LOCATION=True):
            update_listing(
                listing=listing,
                category=self.category,
                title=listing.title,
                description=listing.description,
                price="6000.00",
                condition=listing.condition,
                state=listing.state,
                state_code=listing.state_code,
                city=listing.city,
                district=listing.district,
                country_code=listing.country_code,
                attributes={
                    "brand": "apple",
                    "model": "iPhone 15 Pro",
                    "storage_gb": "256",
                },
            )

        listing.refresh_from_db()
        self.assertEqual(listing.price, Decimal("6000.00"))
        self.assertEqual(listing.location_provider, "google")
