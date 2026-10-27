"""Regression coverage for Stripe Accounts v2 recipient-first activation."""

from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings

from commerce.providers.base import CommerceProviderError
from commerce.providers.stripe import StripeCommerceProvider


@override_settings(MARKETLIFT_FRONTEND_URL="https://dev.marketlift.com.br")
class RecipientFirstStripeTests(SimpleTestCase):
    def setUp(self):
        # No Stripe API calls or real credentials needed.
        self.provider = object.__new__(StripeCommerceProvider)
        self.provider.onboarding_client = Mock()
        self.payload = {
            "country": "BR",
            "email": "seller@example.com",
            "display_name": "Example Seller",
        }
        self.key = "stripe-connect-account:recipient-only-v2:seller-id"

    def test_recipient_only_succeeds_without_merchant_configuration(self):
        with patch.object(self.provider, "_call", return_value={"id": "acct_recipient"}) as call:
            result = self.provider.create_recipient(payload=self.payload, idempotency_key=self.key)
        self.assertEqual(result["id"], "acct_recipient")
        self.assertEqual(call.call_count, 1)
        args, kwargs = call.call_args
        self.assertEqual(list(args[1]["configuration"]), ["recipient"])
        self.assertNotIn("defaults", args[1])
        self.assertEqual(args[2]["idempotency_key"], self.key)

    def test_specific_capability_dependency_falls_back_to_legacy_request(self):
        unavailable = CommerceProviderError(
            "capability dependency",
            code="capability_not_available_without_other_capability",
            retryable=False,
            status_code=400,
        )
        with patch.object(self.provider, "_call", side_effect=[unavailable, {"id": "acct_fallback"}]) as call:
            result = self.provider.create_recipient(payload=self.payload, idempotency_key=self.key)
        self.assertEqual(result["id"], "acct_fallback")
        self.assertEqual(call.call_count, 2)
        original = call.call_args_list[0].args[1]
        fallback = call.call_args_list[1].args[1]
        self.assertEqual(list(original["configuration"]), ["recipient"])
        self.assertIn("merchant", fallback["configuration"])
        self.assertTrue(fallback["configuration"]["merchant"]["capabilities"]["card_payments"]["requested"])
        self.assertEqual(
            call.call_args_list[1].args[2]["idempotency_key"],
            "stripe-connect-account:merchant-recipient-v1:seller-id",
        )

    def test_other_provider_errors_are_not_retried_with_more_capabilities(self):
        with patch.object(
            self.provider,
            "_call",
            side_effect=CommerceProviderError("verification failed", code="invalid_request"),
        ) as call:
            with self.assertRaises(CommerceProviderError):
                self.provider.create_recipient(payload=self.payload, idempotency_key=self.key)
        self.assertEqual(call.call_count, 1)

    def test_onboarding_link_requests_only_recipient_for_recipient_account(self):
        with patch.object(
            self.provider,
            "get_recipient",
            return_value={"configuration": {"recipient": {"capabilities": {}}}},
        ), patch.object(self.provider, "_call", return_value={"url": "https://connect.stripe.com/setup/example"}) as call:
            self.provider.create_kyc_link("acct_recipient")
        request = call.call_args.args[1]
        self.assertEqual(
            request["use_case"]["account_onboarding"]["configurations"], ["recipient"]
        )

    def test_existing_merchant_recipient_account_keeps_compatible_onboarding(self):
        with patch.object(
            self.provider,
            "get_recipient",
            return_value={
                "configuration": {
                    "recipient": {"capabilities": {}},
                    "merchant": {"capabilities": {"card_payments": {"status": "active"}}},
                }
            },
        ), patch.object(self.provider, "_call", return_value={"url": "https://connect.stripe.com/setup/example"}) as call:
            self.provider.create_kyc_link("acct_existing")
        request = call.call_args.args[1]
        self.assertEqual(
            request["use_case"]["account_onboarding"]["configurations"],
            ["merchant", "recipient"],
        )
