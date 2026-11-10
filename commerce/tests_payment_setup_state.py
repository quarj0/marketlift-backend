"""Onboarding statuses shown to sellers must reflect actual provider state."""

from types import SimpleNamespace

from django.test import SimpleTestCase

from commerce.graphql.mappers import payment_account_to_type


class PaymentSetupStateTests(SimpleTestCase):
    def account(self, *, status="pending", payouts_enabled=False, requirements="none", transfers="pending"):
        return SimpleNamespace(
            provider="stripe",
            provider_recipient_id="acct_test_seller",
            status=status,
            payouts_enabled=payouts_enabled,
            payout_method="bank_account",
            payout_destination_masked="Stripe Connect",
            kyc_url="",
            metadata={
                "requirements_status": requirements,
                "stripe_transfers_status": transfers,
            },
        )

    def test_completed_recipient_capability_is_approved(self):
        response = payment_account_to_type(
            self.account(status="active", payouts_enabled=True, transfers="active")
        )
        self.assertEqual(response.setup_state, "approved")
        self.assertTrue(response.payouts_enabled)

    def test_currently_due_requirements_mean_action_not_review(self):
        for status, due in [
            ("pending", "currently_due"),
            ("restricted", "past_due"),
        ]:
            with self.subTest(status=status, due=due):
                response = payment_account_to_type(self.account(status=status, requirements=due))
                self.assertEqual(response.setup_state, "action_required")

    def test_capability_pending_with_no_requirements_is_under_review(self):
        response = payment_account_to_type(self.account(status="pending", requirements="none"))
        self.assertEqual(response.setup_state, "under_review")

    def test_unknown_requirement_state_is_only_pending(self):
        response = payment_account_to_type(self.account(status="pending", requirements=""))
        self.assertEqual(response.setup_state, "pending")

    def test_provider_restriction_is_not_mislabeled_as_rejection(self):
        response = payment_account_to_type(
            self.account(status="restricted", requirements="none", transfers="restricted")
        )
        self.assertEqual(response.setup_state, "restricted")

    def test_explicit_rejection_is_not_mislabeled_as_review(self):
        response = payment_account_to_type(self.account(status="rejected"))
        self.assertEqual(response.setup_state, "rejected")

    def test_empty_mapping_remains_not_started(self):
        row = self.account(status="not_started")
        row.provider_recipient_id = None
        response = payment_account_to_type(row)
        self.assertEqual(response.setup_state, "not_started")
