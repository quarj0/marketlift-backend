from django.test import TestCase

from categories.models import Category
from listings.services import _listing_min_images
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
