"""Stripe refund retries must not produce duplicate provider refunds."""

from unittest.mock import Mock

from django.test import SimpleTestCase

from commerce.providers.stripe import StripeCommerceProvider


class StripeRefundIdempotencyTests(SimpleTestCase):
    def setUp(self):
        # Exercise the adapter without network calls or Stripe credentials.
        self.provider = object.__new__(StripeCommerceProvider)
        self.provider.stripe_client = Mock()
        self.provider.stripe_client.v1.refunds.create.return_value = {
            "id": "re_test_refund",
        }

    def test_full_refund_retries_reuse_same_idempotency_key(self):
        for _ in range(2):
            self.provider.cancel_charge("ch_test_charge")

        expected = (
            {"charge": "ch_test_charge"},
            {"idempotency_key": "marketlift:refund:ch_test_charge:full"},
        )
        self.assertEqual(
            self.provider.stripe_client.v1.refunds.create.call_count, 2
        )
        for call in self.provider.stripe_client.v1.refunds.create.call_args_list:
            self.assertEqual(call.args, expected)

    def test_partial_refund_amounts_have_distinct_keys(self):
        self.provider.cancel_charge("ch_test_charge", amount_cents=2500)
        self.provider.cancel_charge("ch_test_charge", amount_cents=5000)
        calls = self.provider.stripe_client.v1.refunds.create.call_args_list
        self.assertEqual(
            calls[0].args,
            (
                {"charge": "ch_test_charge", "amount": 2500},
                {"idempotency_key": "marketlift:refund:ch_test_charge:2500"},
            ),
        )
        self.assertEqual(
            calls[1].args,
            (
                {"charge": "ch_test_charge", "amount": 5000},
                {"idempotency_key": "marketlift:refund:ch_test_charge:5000"},
            ),
        )
