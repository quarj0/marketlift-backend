from unittest.mock import Mock, patch

import stripe
from django.test import SimpleTestCase, override_settings

from payments.providers.base import PaymentProviderError
from payments.providers.stripe import StripeBillingProvider


@override_settings(STRIPE_SECRET_KEY="sk_test_stub")
class StripeBillingErrorTests(SimpleTestCase):
    def test_provider_failure_logs_diagnostics_without_private_details(self):
        error = stripe.InvalidRequestError(
            "Private customer email seller@example.com token=secret",
            param="customer",
            code="resource_missing",
            http_status=400,
            headers={"request-id": "req_BillingFailure123"},
        )
        operation = Mock(side_effect=error)
        with self.assertLogs("payments.providers.stripe", level="WARNING") as logs:
            with self.assertRaisesMessage(
                PaymentProviderError, "Please contact support"
            ) as caught:
                StripeBillingProvider().call(operation, {"private": "payload"})
        self.assertIs(caught.exception.__cause__, error)
        output = " ".join(logs.output)
        self.assertIn("code=resource_missing", output)
        self.assertIn("param=customer", output)
        self.assertIn("request_id=req_BillingFailure123", output)
        self.assertIn("status=400", output)
        for private in (
            "seller@example.com",
            "token=secret",
            "payload",
            "sk_test_stub",
        ):
            self.assertNotIn(private, output)

    def test_provider_controlled_identifiers_are_sanitized(self):
        error = stripe.InvalidRequestError(
            "private", param="customer\nsecret=hidden", code="bad\ncode"
        )
        with self.assertLogs("payments.providers.stripe", level="WARNING") as logs:
            with self.assertRaises(PaymentProviderError):
                StripeBillingProvider().call(Mock(side_effect=error))
        self.assertIn("code=unknown param=unknown", " ".join(logs.output))

    def test_network_failure_remains_retryable_by_the_original_payment(self):
        error = stripe.APIConnectionError("Private network failure")
        with self.assertLogs("payments.providers.stripe", level="WARNING") as logs:
            with self.assertRaises(PaymentProviderError):
                StripeBillingProvider().call(Mock(side_effect=error))
        self.assertIn("type=APIConnectionError", " ".join(logs.output))

    @patch("payments.providers.stripe.stripe.RequestsClient")
    @patch("payments.providers.stripe.StripeClient")
    def test_interactive_billing_uses_bounded_network_calls(self, client, http_client):
        StripeBillingProvider()
        http_client.assert_called_once_with(timeout=(3.0, 6.0))
        client.assert_called_once_with(
            "sk_test_stub", max_network_retries=0, http_client=http_client.return_value
        )

    def test_definitive_rejections_and_uncertain_failures_have_distinct_outcomes(self):
        cases = [
            (stripe.InvalidRequestError("Invalid customer", param="customer", http_status=400), False),
            (stripe.AuthenticationError("Invalid key", http_status=401), False),
            (stripe.RateLimitError("Busy", http_status=429), True),
            (stripe.APIError("Unavailable", http_status=503), True),
            (stripe.APIConnectionError("Timed out"), True),
        ]
        for error, retryable in cases:
            with self.subTest(error=type(error).__name__):
                with self.assertLogs("payments.providers.stripe", level="WARNING"):
                    with self.assertRaises(PaymentProviderError) as caught:
                        StripeBillingProvider().call(Mock(side_effect=error))
                self.assertEqual(caught.exception.retryable, retryable)
