"""Regression coverage for Stripe Accounts v2 recipient-first activation."""

from unittest.mock import Mock, patch

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, override_settings

from commerce.providers.base import CommerceProviderError
from commerce.providers.stripe import StripeCommerceProvider
from commerce.seller_payouts import StripeSellerPayoutAdapter, get_seller_payout_adapter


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

    def test_return_url_requires_server_side_account_lookup(self):
        with patch.object(
            self.provider,
            "get_recipient",
            return_value={"configuration": {"recipient": {"capabilities": {}}}},
        ), patch.object(self.provider, "_call", return_value={"url": "https://connect.stripe.com/setup/test"}) as call:
            self.provider.create_kyc_link("acct_private_test")
        return_url = call.call_args.args[1]["use_case"]["account_onboarding"]["return_url"]
        self.assertEqual(
            return_url, "https://dev.marketlift.com.br/selling/payments?stripe=return"
        )
        self.assertNotIn("acct_private_test", return_url)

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

    def test_marketlift_tier_two_verification_is_required_for_activation(self):
        seller = Mock(payment_verified=False)
        with patch("commerce.stripe_runtime.activate_seller_payments") as activation:
            with self.assertRaises(ValidationError):
                StripeSellerPayoutAdapter().activate(
                    seller=seller, recipient_payload={}, payout_method="bank_account"
                )
        activation.assert_not_called()

    def test_verified_tier_two_is_reused_without_second_didit_submission(self):
        seller = Mock(payment_verified=True)
        with patch("commerce.stripe_runtime.activate_seller_payments") as activation:
            StripeSellerPayoutAdapter().activate(
                seller=seller, recipient_payload={}, payout_method="bank_account"
            )
        activation.assert_called_once_with(
            seller=seller, recipient_payload={}, payout_method="bank_account"
        )

    def test_unsupported_pix_payouts_are_not_advertised(self):
        options = get_seller_payout_adapter(country_code="BR").options
        self.assertEqual(options.payout_methods, ("bank_account",))
        self.assertTrue(options.requires_provider_verification)
