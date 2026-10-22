"""Regression coverage for admin-configured public listing media limits."""

from django.test import SimpleTestCase

from platform_settings.graphql.mappers import config_to_type
from platform_settings.graphql.types import PlatformConfigurationInput
from platform_settings.models import PlatformConfiguration


class ListingPhotoPolicyGraphQLTests(SimpleTestCase):
    def test_admin_configuration_exposes_minimum_and_maximum(self):
        config = PlatformConfiguration(min_listing_images=3, max_listing_images=6)
        result = config_to_type(config)
        self.assertEqual(result.min_listing_images, 3)
        self.assertEqual(result.max_listing_images, 6)

    def test_admin_configuration_input_can_set_minimum(self):
        self.assertIn("min_listing_images", PlatformConfigurationInput.__annotations__)
