from django.test import TestCase
from django.core.exceptions import ValidationError

from accounts.models import User
from sellers.models import SellerProfile
from listings.models import Listing

from categories.models import Category
from listings.services import _listing_min_images, validate_listing_photo_count
from platform_settings.services import get_platform_configuration


class OptionalPhotoCategoryTests(TestCase):
    def setUp(self):
        self.jobs = Category.objects.create(slug="jobs", name="Jobs")
        self.job = Category.objects.create(
            slug="software-it",
            name="Software & IT",
            parent=self.jobs,
            pricing_mode=Category.PricingMode.OPTIONAL,
            condition_enabled=False,
            condition_required=False,
        )
        self.services = Category.objects.create(slug="services", name="Services")
        self.service = Category.objects.create(
            slug="it-services",
            name="IT Services",
            parent=self.services,
            pricing_mode=Category.PricingMode.OPTIONAL,
            condition_enabled=False,
            condition_required=False,
        )
        self.electronics = Category.objects.create(slug="electronics", name="Electronics")
        self.phone = Category.objects.create(
            slug="phones",
            name="Phones",
            parent=self.electronics,
        )

    def test_jobs_and_services_do_not_require_placeholder_photos(self):
        for category in (self.jobs, self.job, self.services, self.service):
            self.assertEqual(_listing_min_images(category), 0)

    def test_goods_keep_the_platform_photo_requirement(self):
        self.assertEqual(
            _listing_min_images(self.phone),
            get_platform_configuration().min_listing_images,
        )

    def _listing(self, category):
        user = User.objects.create_user(
            email=f"test-seller-{category.slug}@example.invalid",
            password="pass123",
            full_name="Seller",
            state="São Paulo",
            state_code="SP",
            city="São Paulo",
        )
        seller = SellerProfile.objects.create(user=user, display_name="Seller")
        return Listing.objects.create(
            seller=seller,
            category=category,
            title="Relevant listing",
            description="A descriptive and clear listing.",
            city="São Paulo",
            state_code="SP",
        )

    def test_job_listing_can_pass_photo_validation_with_no_images(self):
        validate_listing_photo_count(self._listing(self.job))

    def test_service_listing_can_pass_photo_validation_with_no_images(self):
        validate_listing_photo_count(self._listing(self.service))

    def test_product_listing_without_photos_still_fails(self):
        listing = self._listing(self.phone)
        with self.assertRaises(ValidationError):
            validate_listing_photo_count(listing)
