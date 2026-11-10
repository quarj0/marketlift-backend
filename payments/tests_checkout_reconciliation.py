"""Missed Stripe/Paystack marketplace webhooks must never strand order state.

These are mocked provider tests; they do not authorize real charges or payouts.
"""
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings

from categories.models import Category
from commerce.checkout_reconciliation import (
    close_unpaid_checkout, reconcile_pending_checkout,
    repair_terminal_payment_order, reconcile_stale_checkouts,
)
from commerce.models import CommercePayment, Order, Settlement
from commerce.policy_models import ListingCommerceSettings
from commerce.providers.base import CommerceProviderError
from commerce.stripe_webhooks import _fail_pending_payment
from listings.models import Listing
from sellers.models import SellerProfile


@override_settings(
    MARKETLIFT_COMMERCE_ENABLED=True,
    STRIPE_SECRET_KEY="sk_test_stub",
    STRIPE_WEBHOOK_SECRET="whsec_test",
    STRIPE_CONNECT_WEBHOOK_SECRET="whsec_connect",
)
class CheckoutReconciliationTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.buyer = User.objects.create_user(
            email="reconcile-buyer@example.com", full_name="Checkout Buyer",
            country_code="BR",
        )
        owner = User.objects.create_user(
            email="reconcile-owner@example.com", full_name="Checkout Seller",
            country_code="BR",
        )
        seller = SellerProfile.objects.create(
            user=owner, country_code="BR", display_name="Seller",
        )
        category = Category.objects.create(
            name="Checkout Reconciliation", slug="reconciliation-test",
        )
        listing = Listing.objects.create(
            seller=seller, category=category, title="Test checkout",
            description="Status synchronization", price=Decimal("100.00"),
            state="SP", state_code="SP", city="Sao Paulo",
            status=Listing.Status.PUBLISHED,
        )
        self.stock = ListingCommerceSettings.objects.create(
            listing=listing, checkout_enabled=True, stock_quantity=1,
        )
        self.order = Order.objects.create(
            reference="ML-RECONCILE1", buyer=self.buyer, seller=seller,
            listing=listing, fulfillment_method=Order.FulfillmentMethod.PICKUP,
            quantity=1, unit_price_cents=10000, subtotal_cents=10000,
            total_cents=10000, marketplace_fee_cents=500,
            seller_proceeds_cents=9500, currency="BRL",
            listing_snapshot={"title": "Test checkout"},
        )
        self.settlement = Settlement.objects.create(
            order=self.order, seller=seller, amount_cents=9500,
        )
        self.payment = CommercePayment.objects.create(
            order=self.order, provider="stripe",
            method=CommercePayment.Method.CARD,
            amount_cents=10000, idempotency_key="checkout-reconcile-key",
            provider_order_id="cs_test_mock123",
            checkout_data={
                "checkout_url": "https://checkout.stripe.com/c/pay/test",
            },
        )

    def test_failed_reconciliation_rotates_pending_checkout_for_batch_fairness(self):
        from datetime import timedelta
        from django.utils import timezone

        old = timezone.now() - timedelta(minutes=15)
        CommercePayment.objects.filter(pk=self.payment.pk).update(
            created_at=old, updated_at=old,
        )
        with patch(
            "commerce.checkout_reconciliation.reconcile_pending_checkout",
            side_effect=CommerceProviderError("provider unavailable", retryable=True),
        ):
            counts = reconcile_stale_checkouts(limit=1)
        self.payment.refresh_from_db()
        self.assertEqual(counts["uncertain"], 1)
        self.assertEqual(self.payment.status, CommercePayment.Status.PENDING)
        self.assertGreater(self.payment.updated_at, old)
        self.assertEqual(self.order.status, Order.Status.PENDING_PAYMENT)

    def session(self, *, status="open", payment_status="unpaid"):
        return {
            "id": self.payment.provider_order_id,
            "client_reference_id": self.order.reference,
            "metadata": {"marketlift_order_id": str(self.order.pk)},
            "currency": "brl", "amount_total": self.order.total_cents,
            "customer_email": self.buyer.email,
            "status": status, "payment_status": payment_status,
            "payment_intent": "pi_test_abc",
        }

    @patch("commerce.providers.stripe.StripeCommerceProvider")
    def test_successful_session_updates_order_without_webhook(self, provider):
        provider.return_value.get_checkout_session.return_value = self.session(
            status="complete", payment_status="paid",
        )
        provider.return_value.get_payment_intent.return_value = {
            "id": "pi_test_abc", "status": "succeeded",
            "amount_received": self.order.total_cents,
            "currency": "brl", "latest_charge": "ch_test_reconciled",
        }
        self.assertEqual(reconcile_pending_checkout(self.order.pk), "approved")
        self.payment.refresh_from_db()
        self.order.refresh_from_db()
        self.settlement.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual(self.payment.status, CommercePayment.Status.APPROVED)
        self.assertEqual(self.payment.provider_charge_id, "ch_test_reconciled")
        self.assertEqual(self.order.status, Order.Status.AWAITING_SELLER)
        self.assertEqual(self.settlement.status, Settlement.Status.HELD)
        self.assertEqual(self.stock.stock_quantity, 1)
        self.assertEqual(reconcile_pending_checkout(self.order.pk), "approved")

    @patch("commerce.providers.stripe.StripeCommerceProvider")
    def test_paid_session_without_charge_is_reconciled_only_after_charge_exists(
        self, provider
    ):
        provider.return_value.get_checkout_session.return_value = self.session(
            status="complete", payment_status="paid"
        )
        intent = {
            "id": "pi_test_abc", "status": "succeeded",
            "amount_received": self.order.total_cents, "currency": "brl",
            "latest_charge": None,
        }
        provider.return_value.get_payment_intent.return_value = intent
        self.assertEqual(
            reconcile_pending_checkout(self.order.pk), "needs_charge_reference"
        )
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, CommercePayment.Status.PENDING)
        self.assertFalse(self.payment.provider_charge_id)

        provider.return_value.get_payment_intent.return_value = {
            **intent, "latest_charge": {"id": "ch_test_later"}
        }
        self.assertEqual(reconcile_pending_checkout(self.order.pk), "approved")
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.provider_charge_id, "ch_test_later")
        self.assertEqual(self.payment.status, CommercePayment.Status.APPROVED)

    @patch("commerce.providers.stripe.StripeCommerceProvider")
    def test_stripe_payment_intent_mismatch_never_approves_checkout(self, provider):
        provider.return_value.get_checkout_session.return_value = self.session(
            status="complete", payment_status="paid"
        )
        provider.return_value.get_payment_intent.return_value = {
            "id": "pi_test_abc", "status": "succeeded",
            "amount_received": self.order.total_cents, "currency": "ghs",
            "latest_charge": "ch_wrong_currency",
        }
        with self.assertRaises(CommerceProviderError):
            reconcile_pending_checkout(self.order.pk)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, CommercePayment.Status.PENDING)
        self.assertFalse(self.payment.provider_charge_id)

    @patch("commerce.providers.stripe.StripeCommerceProvider")
    def test_expired_provider_session_cancels_order_and_releases_stock_once(self, provider):
        provider.return_value.get_checkout_session.return_value = self.session(
            status="expired",
        )
        self.assertEqual(reconcile_pending_checkout(self.order.pk), "expired")
        self.payment.refresh_from_db()
        self.order.refresh_from_db()
        self.settlement.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual(self.payment.status, CommercePayment.Status.CANCELLED)
        self.assertEqual(self.order.status, Order.Status.CANCELLED)
        self.assertEqual(self.settlement.status, Settlement.Status.BLOCKED)
        self.assertEqual(self.stock.stock_quantity, 2)
        self.assertNotIn("checkout_url", self.payment.checkout_data)
        self.assertEqual(reconcile_pending_checkout(self.order.pk), "cancelled")
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.stock_quantity, 2)

    @patch("commerce.providers.stripe.StripeCommerceProvider")
    def test_open_or_async_session_is_not_cancelled_by_age(self, provider):
        provider.return_value.get_checkout_session.return_value = self.session(
            status="complete", payment_status="unpaid",
        )
        self.assertEqual(reconcile_pending_checkout(self.order.pk), "complete")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.PENDING_PAYMENT)

    @patch("commerce.providers.stripe.StripeCommerceProvider")
    def test_mismatched_provider_charge_is_never_approved(self, provider):
        bad = self.session(status="complete", payment_status="paid")
        bad["amount_total"] = 9999
        provider.return_value.get_checkout_session.return_value = bad
        with self.assertRaises(CommerceProviderError):
            reconcile_pending_checkout(self.order.pk)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, CommercePayment.Status.PENDING)

    def test_expiry_webhook_cancels_order_not_just_payment(self):
        _fail_pending_payment(self.payment, status="checkout.session.expired", cancelled=True)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.CANCELLED)

    def test_repair_old_failed_order_does_not_restore_stock_twice(self):
        self.payment.status = CommercePayment.Status.FAILED
        self.payment.save(update_fields=("status",))
        self.assertTrue(repair_terminal_payment_order(payment_id=self.payment.pk))
        self.order.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.CANCELLED)
        self.assertEqual(self.stock.stock_quantity, 1)
        self.assertFalse(repair_terminal_payment_order(payment_id=self.payment.pk))
