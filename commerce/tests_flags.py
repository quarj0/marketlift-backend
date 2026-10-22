from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, override_settings

from commerce.flags import require_stripe_commerce_ready, stripe_commerce_ready


class StripeCommerceCapabilityTests(SimpleTestCase):
    @override_settings(
        MARKETLIFT_COMMERCE_ENABLED=False,
        MARKETLIFT_COMMERCE_PROVIDER="stripe",
        STRIPE_SECRET_KEY="sk_test_example",
        STRIPE_WEBHOOK_SECRET="whsec_example",
        STRIPE_CONNECT_WEBHOOK_SECRET="whsec_connect_example",
    )
    def test_credentials_do_not_implicitly_activate_marketplace_checkout(self):
        self.assertFalse(stripe_commerce_ready())
        with self.assertRaises(ValidationError):
            require_stripe_commerce_ready()

    @override_settings(
        MARKETLIFT_COMMERCE_ENABLED=True,
        MARKETLIFT_COMMERCE_PROVIDER="stripe",
        STRIPE_SECRET_KEY="sk_test_example",
        STRIPE_WEBHOOK_SECRET="",
        STRIPE_CONNECT_WEBHOOK_SECRET="whsec_connect_example",
    )
    def test_missing_signed_checkout_webhook_blocks_checkout(self):
        self.assertFalse(stripe_commerce_ready())

    @override_settings(
        MARKETLIFT_COMMERCE_ENABLED=True,
        MARKETLIFT_COMMERCE_PROVIDER="stripe",
        STRIPE_SECRET_KEY="sk_test_example",
        STRIPE_WEBHOOK_SECRET="whsec_example",
        STRIPE_CONNECT_WEBHOOK_SECRET="whsec_connect_example",
    )
    def test_explicit_flag_and_both_webhook_secrets_are_required(self):
        self.assertTrue(stripe_commerce_ready())
        require_stripe_commerce_ready()
