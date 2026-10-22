"""Regression coverage for admin-configured public listing media limits."""

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase

from platform_settings.graphql.mappers import config_to_type
from platform_settings.graphql.types import PlatformConfigurationInput
from platform_settings.models import PlatformConfiguration
from platform_settings.services import validate_listing_image_limits


class ListingPhotoPolicyGraphQLTests(SimpleTestCase):
    def test_admin_configuration_exposes_minimum_and_maximum(self):
        config = PlatformConfiguration(min_listing_images=3, max_listing_images=6)
        result = config_to_type(config)
        self.assertEqual(result.min_listing_images, 3)
        self.assertEqual(result.max_listing_images, 6)

    def test_admin_configuration_input_can_set_minimum(self):
        self.assertIn("min_listing_images", PlatformConfigurationInput.__annotations__)


class ListingImageValidationTests(SimpleTestCase):
    def test_minimum_above_property_cap_is_rejected(self):
        with self.assertRaises(ValidationError):
            validate_listing_image_limits(minimum=8, maximum=12)

    def test_minimum_may_match_property_cap(self):
        validate_listing_image_limits(minimum=7, maximum=12)

    def test_minimum_may_not_exceed_platform_maximum(self):
        with self.assertRaises(ValidationError):
            validate_listing_image_limits(minimum=5, maximum=4)

    def test_default_media_limits(self):
        validate_listing_image_limits(minimum=3, maximum=6)
