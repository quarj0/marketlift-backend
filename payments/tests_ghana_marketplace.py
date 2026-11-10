"""Ghana Paystack marketplace checkout, KYC gating, transfers and refunds.

All Paystack calls are mocked: no money is collected or sent by these tests.
"""
import hashlib
import hmac
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.utils import timezone

from categories.models import Category
from commerce.checkout_reliability import create_checkout_order
from commerce.flags import commerce_ready_for_country
from commerce.ghana_checkout import reconcile_ghana_charge, request_ghana_refund, reconcile_ghana_refund
from commerce.ghana_payouts import activate_ghana_seller, withdraw_ghana_balance, reconcile_transfer
from commerce.models import CommercePayment, LedgerEntry, Order, SellerPaymentAccount, Settlement
from commerce.policy_models import CategoryCommercePolicy, ListingCommerceSettings
from commerce.providers.base import CommerceProviderError
from commerce.services import activate_seller_payments, listing_commerce_state, seller_wallet
from listings.models import Listing
from sellers.models import SellerProfile


@override_settings(
    MARKETLIFT_COMMERCE_ENABLED=True,
    MARKETLIFT_GH_COMMERCE_ENABLED=True,
    MARKETLIFT_PAYMENTS_ENABLED=True,
    MARKETLIFT_COMMERCE_PROVIDER="stripe",
    PAYSTACK_SECRET_KEY="sk_test_ghana_marketplace",
    MARKETLIFT_FRONTEND_URL="https://dev.marketlift.com.br",
    STRIPE_SECRET_KEY="sk_test_stripe",
    STRIPE_WEBHOOK_SECRET="whsec_stripe",
    STRIPE_CONNECT_WEBHOOK_SECRET="whsec_connect",
)
class GhanaCommerceTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.owner = User.objects.create_user(
            email="gh-seller@example.com", password="testpass123",
            full_name="Ghana Seller", country_code="GH",
        )
        self.buyer = User.objects.create_user(
            email="gh-buyer@example.com", password="testpass123",
            full_name="Ghana Buyer", country_code="GH",
        )
        self.seller = SellerProfile.objects.create(
            user=self.owner, display_name="Ghana Shop", country_code="GH",
            verified_at=timezone.now(), payment_verified_at=timezone.now(),
        )
        self.category = Category.objects.create(
            slug="gh-commerce-test", name="Ghana Electronics",
        )
        CategoryCommercePolicy.objects.create(
            category=self.category, mode=CategoryCommercePolicy.Mode.ENABLED,
            requires_verified_seller=True, pickup_allowed=True,
            shipping_allowed=True, local_delivery_allowed=True,
        )
        self.listing = Listing.objects.create(
            seller=self.seller, category=self.category,
            title="Ghana item", description="Test listing",
            price=Decimal("120.00"),
            country_code="GH", state="Ashanti",
            state_code="AH", city="Kumasi", status=Listing.Status.PUBLISHED,
        )
        ListingCommerceSettings.objects.create(
            listing=self.listing, checkout_enabled=True, stock_quantity=3,
            pickup_enabled=True, local_delivery_enabled=True,
        )
        self.account = SellerPaymentAccount.objects.create(
            seller=self.seller, provider="paystack",
            provider_recipient_id="RCP_ghana_test",
            status=SellerPaymentAccount.Status.ACTIVE,
            payout_method=SellerPaymentAccount.PayoutMethod.MOBILE_MONEY,
            payout_destination_masked="MoMo ••••1234", payouts_enabled=True,
        )

    def checkout(self, key="ghana-checkout", method="mobile_money", fulfillment="pickup", shipping=None):
        return create_checkout_order(
            buyer=self.buyer, listing_id=self.listing.pk, quantity=1,
            fulfillment_method=fulfillment, shipping_address=shipping or {},
            payment_method=method, idempotency_key=key,
            customer_document="", customer_phone="", card_id=None,
        )

    @patch("commerce.ghana_checkout.GhanaPaystackClient")
    def test_momo_checkout_uses_ghs_and_preserves_order_reservation(self, api_cls):
        api = api_cls.return_value
        api.initialize_checkout.side_effect = lambda **kw: {
            "reference": kw["reference"],
            "authorization_url": "https://checkout.paystack.com/ghana-test",
        }
        order, payment = self.checkout()
        self.assertEqual(order.currency, "GHS")
        self.assertEqual(payment.provider, "paystack")
        self.assertEqual(payment.method, "mobile_money")
        self.assertEqual(order.total_cents, 12000)
        self.assertEqual(payment.checkout_data["checkout_url"], "https://checkout.paystack.com/ghana-test")
        self.assertEqual(ListingCommerceSettings.objects.get(listing=self.listing).stock_quantity, 2)
        api.initialize_checkout.assert_called_once()
        arguments = api.initialize_checkout.call_args.kwargs
        self.assertEqual(arguments["currency"] if "currency" in arguments else "GHS", "GHS")
        self.assertEqual(arguments["channel"], "mobile_money")
        self.assertEqual(arguments["amount_cents"], 12000)
        same_order, same_payment = self.checkout()
        self.assertEqual(order.pk, same_order.pk)
        self.assertEqual(payment.pk, same_payment.pk)
        api.initialize_checkout.assert_called_once()

    @patch("commerce.ghana_checkout.GhanaPaystackClient")
    def test_retryable_initialize_resumes_original_reference_without_reserving_stock_twice(self, api_cls):
        api = api_cls.return_value
        api.initialize_checkout.side_effect = [
            CommerceProviderError("temporary timeout", retryable=True),
            {"reference": "", "authorization_url": "https://checkout.paystack.com/retry"},
        ]
        with self.assertRaises(CommerceProviderError):
            self.checkout(key="retryable-gh-init")
        payment = CommercePayment.objects.get(order__buyer=self.buyer)
        order = payment.order
        self.assertEqual(payment.provider_status, "initialization_uncertain")
        self.assertEqual(ListingCommerceSettings.objects.get(listing=self.listing).stock_quantity, 2)

        # Paystack has no transaction for that reference after the uncertainty
        # window; safely resume the *same* order and idempotency key.
        CommercePayment.objects.filter(pk=payment.pk).update(
            updated_at=timezone.now() - timedelta(minutes=2)
        )
        api.verify_checkout.side_effect = CommerceProviderError(
            "reference not found", status_code=404, retryable=False
        )
        api.initialize_checkout.side_effect = lambda **kw: {
            "reference": kw["reference"],
            "authorization_url": "https://checkout.paystack.com/retry",
        }
        same_order, same_payment = self.checkout(key="retryable-gh-init")
        self.assertEqual(same_order.pk, order.pk)
        self.assertEqual(same_payment.pk, payment.pk)
        self.assertEqual(same_payment.checkout_data["checkout_url"], "https://checkout.paystack.com/retry")
        self.assertEqual(ListingCommerceSettings.objects.get(listing=self.listing).stock_quantity, 2)
        self.assertEqual(api.initialize_checkout.call_count, 2)
        self.assertEqual(
            api.initialize_checkout.call_args.kwargs["reference"], order.reference
        )

    @patch("commerce.ghana_checkout.GhanaPaystackClient")
    def test_ambiguous_paystack_session_is_verified_not_reinitialized(self, api_cls):
        api = api_cls.return_value
        api.initialize_checkout.side_effect = CommerceProviderError("timeout", retryable=True)
        with self.assertRaises(CommerceProviderError):
            self.checkout(key="ambiguous-gh-init")
        payment = CommercePayment.objects.get(order__buyer=self.buyer)
        CommercePayment.objects.filter(pk=payment.pk).update(
            updated_at=timezone.now() - timedelta(minutes=2)
        )
        api.verify_checkout.return_value = {
            "reference": payment.order.reference, "currency": "GHS",
            "amount": payment.amount_cents, "status": "pending",
            "customer": {"email": self.buyer.email},
        }
        with self.assertRaises(CommerceProviderError) as raised:
            self.checkout(key="ambiguous-gh-init")
        self.assertTrue(raised.exception.retryable)
        self.assertEqual(api.initialize_checkout.call_count, 1)
        self.assertEqual(ListingCommerceSettings.objects.get(listing=self.listing).stock_quantity, 2)
        payment.refresh_from_db()
        self.assertEqual(payment.provider_status, "initialization_uncertain")

    @patch("commerce.ghana_checkout.GhanaPaystackClient")
    def test_replay_reconciles_completed_paystack_payment_without_new_initialize(self, api_cls):
        api = api_cls.return_value
        api.initialize_checkout.side_effect = CommerceProviderError("timeout", retryable=True)
        with self.assertRaises(CommerceProviderError):
            self.checkout(key="completed-gh-init")
        payment = CommercePayment.objects.get(order__buyer=self.buyer)
        api.verify_checkout.return_value = {
            "reference": payment.order.reference, "currency": "GHS",
            "amount": payment.amount_cents, "status": "success",
            "customer": {"email": self.buyer.email}, "id": 88221,
        }
        same_order, same_payment = self.checkout(key="completed-gh-init")
        self.assertEqual(same_order.pk, payment.order_id)
        self.assertEqual(same_payment.status, CommercePayment.Status.APPROVED)
        self.assertEqual(api.initialize_checkout.call_count, 1)
        self.assertEqual(ListingCommerceSettings.objects.get(listing=self.listing).stock_quantity, 2)

    @patch("commerce.ghana_checkout.GhanaPaystackClient")
    def test_replay_does_not_reinitialize_while_checkout_is_in_flight(self, api_cls):
        api = api_cls.return_value
        api.initialize_checkout.side_effect = CommerceProviderError("timeout", retryable=True)
        with self.assertRaises(CommerceProviderError):
            self.checkout(key="inflight-gh-init")
        payment = CommercePayment.objects.get(order__buyer=self.buyer)
        payment.provider_status = "initializing"
        payment.save(update_fields=("provider_status", "updated_at"))
        with self.assertRaises(CommerceProviderError) as raised:
            self.checkout(key="inflight-gh-init")
        self.assertTrue(raised.exception.retryable)
        api.verify_checkout.assert_not_called()
        self.assertEqual(api.initialize_checkout.call_count, 1)

    @patch("commerce.ghana_checkout.GhanaPaystackClient")
    def test_verified_amount_currency_buyer_are_required_before_approval(self, api_cls):
        api = api_cls.return_value
        api.initialize_checkout.side_effect = lambda **kw: {
            "reference": kw["reference"],
            "authorization_url": "https://checkout.paystack.com/test",
        }
        order, payment = self.checkout()
        valid = {
            "reference": order.reference, "currency": "GHS",
            "amount": 12000, "customer": {"email": self.buyer.email},
            "id": 98765, "status": "success",
        }
        api.verify_checkout.return_value = {**valid, "amount": 11999}
        with self.assertRaises(CommerceProviderError):
            reconcile_ghana_charge(order.reference)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.PENDING_PAYMENT)
        api.verify_checkout.return_value = valid
        self.assertEqual(reconcile_ghana_charge(order.reference), "approved")
        self.assertEqual(reconcile_ghana_charge(order.reference), "approved")
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.AWAITING_SELLER)
        payment.refresh_from_db()
        self.assertEqual(payment.provider_charge_id, "98765")
        self.assertEqual(
            LedgerEntry.objects.filter(order=order, kind=LedgerEntry.Kind.ORDER_PAYMENT).count(), 1
        )

    @patch("commerce.ghana_payouts.GhanaPaystackClient")
    def test_payout_recipient_stores_only_masked_destination(self, api_cls):
        api_cls.return_value.create_recipient.return_value = {
            "recipient_code": "RCP_new", "currency": "GHS", "active": True,
        }
        # Test the same public service entry point used by the GraphQL mutation.
        # A Ghana seller must reach Paystack instead of Stripe Connect.
        account = activate_seller_payments(
            seller=self.seller,
            recipient_payload={"account_number": "0241234567", "bank_code": "MTN"},
            payout_method="mobile_money",
        )
        self.assertEqual(account.provider, "paystack")
        self.assertTrue(account.payouts_enabled)
        self.assertEqual(account.payout_destination_masked, "MoMo ••••4567")
        self.assertNotIn("0241234567", str(account.metadata))
        self.assertNotIn("0241234567", str(account.__dict__))

    @patch("commerce.ghana_payouts.GhanaPaystackClient")
    def test_withdrawal_is_pending_until_paystack_confirms_success(self, api_cls):
        api = api_cls.return_value
        api.get_recipient.return_value = {
            "recipient_code": self.account.provider_recipient_id,
            "currency": "GHS", "active": True,
        }
        api.initiate_transfer.side_effect = lambda **kw: {
            "reference": kw["reference"], "status": "pending",
        }
        order, payment = self.make_available()
        result = withdraw_ghana_balance(seller=self.seller)
        self.assertEqual(result["status"], "pending")
        order.settlement.refresh_from_db()
        self.assertEqual(order.settlement.status, Settlement.Status.PAYOUT_REQUESTED)
        self.assertFalse(LedgerEntry.objects.filter(kind=LedgerEntry.Kind.SELLER_PAYOUT).exists())
        reference = result["transfer_id"]
        reconcile_transfer(reference=reference, row={"status": "success"})
        order.settlement.refresh_from_db()
        self.assertEqual(order.settlement.status, Settlement.Status.PAID)
        self.assertEqual(LedgerEntry.objects.filter(kind=LedgerEntry.Kind.SELLER_PAYOUT).count(), 1)
        self.seller.refresh_from_db()
        self.assertEqual(self.seller.country_code, "GH")
        self.assertEqual(seller_wallet(self.seller)["currency"], "GHS")
        reconcile_transfer(reference=reference, row={"status": "success"})
        self.assertEqual(LedgerEntry.objects.filter(kind=LedgerEntry.Kind.SELLER_PAYOUT).count(), 1)

    def make_available(self):
        order = Order.objects.create(
            reference="ML-GH-PAYOUT-TEST", buyer=self.buyer, seller=self.seller,
            listing=self.listing, status=Order.Status.COMPLETED,
            fulfillment_method=Order.FulfillmentMethod.PICKUP,
            quantity=1, unit_price_cents=12000, subtotal_cents=12000,
            total_cents=12000, marketplace_fee_cents=600,
            seller_proceeds_cents=11400, currency="GHS",
            listing_snapshot={"title": self.listing.title},
        )
        settlement = Settlement.objects.create(
            order=order, seller=self.seller,
            status=Settlement.Status.AVAILABLE, amount_cents=11400,
        )
        return order, settlement

    @patch("commerce.ghana_payouts.GhanaPaystackClient")
    def test_reversed_completed_transfer_reopens_balance_once_with_audit_entry(self, api_cls):
        api = api_cls.return_value
        api.get_recipient.return_value = {
            "recipient_code": self.account.provider_recipient_id,
            "currency": "GHS", "active": True,
        }
        api.initiate_transfer.side_effect = lambda **kw: {
            "reference": kw["reference"], "status": "pending",
        }
        order, settlement = self.make_available()
        ref = withdraw_ghana_balance(seller=self.seller)["transfer_id"]
        reconcile_transfer(reference=ref, row={"status": "success"})
        settlement.refresh_from_db()
        self.assertEqual(settlement.status, Settlement.Status.PAID)
        reconcile_transfer(reference=ref, row={"status": "reversed"})
        settlement.refresh_from_db()
        self.assertEqual(settlement.status, Settlement.Status.AVAILABLE)
        self.assertIsNone(settlement.paid_at)
        self.assertEqual(
            list(LedgerEntry.objects.filter(
                order=order, kind=LedgerEntry.Kind.SELLER_PAYOUT,
            ).values_list("amount_cents", flat=True)),
            [-11400, 11400],
        )
        reconcile_transfer(reference=ref, row={"status": "reversed"})
        self.assertEqual(
            LedgerEntry.objects.filter(
                order=order, kind=LedgerEntry.Kind.SELLER_PAYOUT,
            ).count(), 2,
        )

    @patch("commerce.ghana_payouts.GhanaPaystackClient")
    def test_reversed_transfer_uses_new_reference_and_debit_on_next_attempt(self, api_cls):
        api = api_cls.return_value
        api.get_recipient.return_value = {
            "recipient_code": self.account.provider_recipient_id,
            "currency": "GHS", "active": True,
        }
        api.initiate_transfer.side_effect = lambda **kw: {
            "reference": kw["reference"], "status": "pending",
        }
        order, settlement = self.make_available()
        first_ref = withdraw_ghana_balance(seller=self.seller)["transfer_id"]
        reconcile_transfer(reference=first_ref, row={"status": "success"})
        reconcile_transfer(reference=first_ref, row={"status": "reversed"})
        settlement.refresh_from_db()
        self.assertEqual(settlement.status, Settlement.Status.AVAILABLE)
        second_ref = withdraw_ghana_balance(seller=self.seller)["transfer_id"]
        self.assertNotEqual(first_ref, second_ref)
        reconcile_transfer(reference=second_ref, row={"status": "success"})
        settlement.refresh_from_db()
        self.assertEqual(settlement.status, Settlement.Status.PAID)
        self.assertEqual(
            list(LedgerEntry.objects.filter(
                order=order, kind=LedgerEntry.Kind.SELLER_PAYOUT,
            ).order_by("created_at").values_list("amount_cents", flat=True)),
            [-11400, 11400, -11400],
        )
        self.assertEqual(api.initiate_transfer.call_count, 2)

    @patch("commerce.ghana_events.GhanaPaystackClient")
    @patch("commerce.ghana_payouts.GhanaPaystackClient")
    def test_dispute_does_not_break_in_flight_transfer_reconciliation(self, payout_cls, event_cls):
        from commerce.ghana_events import process_ghana_paystack_event
        from commerce.models import ProviderWebhookEvent

        api = payout_cls.return_value
        api.get_recipient.return_value = {
            "recipient_code": self.account.provider_recipient_id,
            "currency": "GHS", "active": True,
        }
        api.initiate_transfer.side_effect = lambda **kw: {
            "reference": kw["reference"], "status": "pending",
        }
        order, settlement = self.make_available()
        payment = CommercePayment.objects.create(
            order=order, provider="paystack", method="mobile_money",
            status=CommercePayment.Status.APPROVED,
            amount_cents=12000, idempotency_key="disputed-ghana-transfer",
            provider_charge_id="tx-ghana-882",
        )
        reference = withdraw_ghana_balance(seller=self.seller)["transfer_id"]
        self.assertEqual(
            process_ghana_paystack_event(
                event="charge.dispute.create",
                data={"reference": order.reference, "transaction": {"id": "tx-ghana-882"}},
            ),
            "processed",
        )
        order.refresh_from_db()
        payment.refresh_from_db()
        settlement.refresh_from_db()
        self.assertEqual(order.status, Order.Status.DISPUTED)
        self.assertEqual(payment.status, CommercePayment.Status.CHARGEBACK)
        self.assertEqual(payment.provider_status, "disputed_payout_pending")
        self.assertEqual(settlement.status, Settlement.Status.PAYOUT_REQUESTED)
        self.assertEqual(settlement.payout_idempotency_key, reference)
        self.assertTrue(ProviderWebhookEvent.objects.filter(
            provider="paystack", event_type="charge.dispute.create",
            processed_at__isnull=False,
        ).exists())

        event_cls.return_value.verify_transfer.return_value = {
            "reference": reference, "currency": "GHS",
            "amount": settlement.amount_cents, "status": "success",
        }
        self.assertEqual(
            process_ghana_paystack_event(
                event="transfer.success",
                data={"reference": reference},
            ),
            "processed",
        )
        settlement.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(settlement.status, Settlement.Status.PAID)
        self.assertEqual(order.status, Order.Status.DISPUTED)
        self.assertEqual(LedgerEntry.objects.filter(
            order=order, kind=LedgerEntry.Kind.SELLER_PAYOUT,
            provider_reference=reference,
        ).count(), 1)

    @patch("commerce.ghana_payouts.GhanaPaystackClient")
    def test_retryable_transfer_failure_keeps_batch_reserved_and_no_duplicate(self, api_cls):
        api = api_cls.return_value
        api.get_recipient.return_value = {
            "recipient_code": self.account.provider_recipient_id, "currency": "GHS", "active": True,
        }
        api.initiate_transfer.side_effect = CommerceProviderError("timeout", retryable=True)
        order, settlement = self.make_available()
        with self.assertRaises(CommerceProviderError):
            withdraw_ghana_balance(seller=self.seller)
        settlement.refresh_from_db()
        self.assertEqual(settlement.status, Settlement.Status.PAYOUT_REQUESTED)
        api.verify_transfer.return_value = {
            "reference": settlement.payout_idempotency_key,
            "status": "pending",
        }
        result = withdraw_ghana_balance(seller=self.seller)
        self.assertEqual(result["status"], "pending")
        api.initiate_transfer.assert_called_once()

    @patch("commerce.ghana_checkout.GhanaPaystackClient")
    def test_refund_remains_pending_until_processed_webhook(self, api_cls):
        order, settlement = self.make_available()
        settlement.status = Settlement.Status.HELD
        settlement.save(update_fields=("status", "updated_at"))
        payment = CommercePayment.objects.create(
            order=order, provider="paystack", method="card",
            status=CommercePayment.Status.APPROVED,
            amount_cents=12000, idempotency_key="test-ghana-refund",
            provider_charge_id="1234567",
        )
        api_cls.return_value.request_refund.return_value = {"id": "RF_ghi"}
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            request_ghana_refund(order=order, reason="Buyer request")
            api_cls.return_value.request_refund.assert_not_called()
        self.assertEqual(len(callbacks), 1)
        api_cls.return_value.request_refund.assert_called_once()
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.REFUND_PENDING)
        payment.refresh_from_db()
        self.assertEqual(payment.status, CommercePayment.Status.APPROVED)
        reconcile_ghana_refund(data={
            "transaction": "1234567",
            "currency": "GHS", "amount": 12000,
        }, event="refund.processed")
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.REFUNDED)

    @patch("commerce.ghana_checkout.GhanaPaystackClient")
    def test_ambiguous_ghana_refund_keeps_committed_hold_for_manual_review(self, api_cls):
        from django.db import transaction
        from commerce.providers.base import CommerceProviderError

        order, settlement = self.make_available()
        payment = CommercePayment.objects.create(
            order=order, provider="paystack", method="card",
            status=CommercePayment.Status.APPROVED, amount_cents=12000,
            idempotency_key="test-ghana-ambiguous-refund",
            provider_charge_id="1234569",
        )
        api_cls.return_value.request_refund.side_effect = CommerceProviderError(
            "Provider timed out after receiving request", retryable=True
        )
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            with transaction.atomic():
                request_ghana_refund(order=order, reason="Buyer request")
                request_ghana_refund(order=order, reason="Duplicate request")
                api_cls.return_value.request_refund.assert_not_called()
            order.refresh_from_db()
            settlement.refresh_from_db()
            self.assertEqual(order.status, Order.Status.REFUND_PENDING)
            self.assertEqual(settlement.status, Settlement.Status.BLOCKED)
            self.assertIsNone(settlement.release_after)
        self.assertEqual(len(callbacks), 1)
        api_cls.return_value.request_refund.assert_called_once()
        payment.refresh_from_db()
        self.assertEqual(payment.provider_status, "refund_review_required")
        order.refresh_from_db()
        settlement.refresh_from_db()
        self.assertEqual(order.status, Order.Status.REFUND_PENDING)
        self.assertEqual(settlement.status, Settlement.Status.BLOCKED)

    @patch("commerce.ghana_checkout.GhanaPaystackClient")
    def test_seller_dispute_resolution_cannot_release_pending_ghana_refund(
        self, api_cls
    ):
        from commerce.models import Dispute
        from commerce.graphql.mutations import CommerceMutation
        from marketlift.admin_test_helpers import admin_info
        from graphql import GraphQLError

        order, settlement = self.make_available()
        settlement.status = Settlement.Status.BLOCKED
        settlement.save(update_fields=("status", "updated_at"))
        CommercePayment.objects.create(
            order=order, provider="paystack", method="card",
            status=CommercePayment.Status.APPROVED, amount_cents=12000,
            idempotency_key="test-ghana-dispute-refund",
            provider_charge_id="1234570",
        )
        dispute = Dispute.objects.create(
            order=order, opened_by=self.buyer,
            reason="other", description="Disputed order",
        )
        admin = get_user_model().objects.create_superuser(
            email="ghana-dispute-admin@example.com",
            password="SecureExample123!", full_name="Admin",
        )
        with self.captureOnCommitCallbacks(execute=True):
            request_ghana_refund(order=order, reason="Buyer dispute")
        with self.assertRaises(GraphQLError):
            CommerceMutation().resolve_commerce_dispute(
                admin_info(admin), dispute_id=str(dispute.pk),
                resolution="seller",
            )
        order.refresh_from_db()
        settlement.refresh_from_db()
        dispute.refresh_from_db()
        self.assertEqual(order.status, Order.Status.REFUND_PENDING)
        self.assertEqual(settlement.status, Settlement.Status.BLOCKED)
        self.assertEqual(dispute.status, Dispute.Status.OPEN)

    @override_settings(MARKETLIFT_GH_COMMERCE_ENABLED=False)
    def test_launch_gate_blocks_checkout_even_with_paystack_billing_credentials(self):
        self.assertFalse(commerce_ready_for_country("GH"))
        self.assertFalse(listing_commerce_state(self.listing)["checkout_enabled"])
        with self.assertRaises(ValidationError):
            self.checkout()
        self.assertTrue(commerce_ready_for_country("BR"))

    @override_settings(
        MARKETLIFT_ENV="production",
        MARKETLIFT_GH_IDENTITY_LIVE_ENABLED=False,
        PAYSTACK_SECRET_KEY="sk_live_test_placeholder",
    )
    def test_production_requires_ghana_identity_approval(self):
        self.assertFalse(commerce_ready_for_country("GH"))
        self.assertFalse(listing_commerce_state(self.listing)["checkout_enabled"])

    @override_settings(
        MARKETLIFT_ENV="production",
        MARKETLIFT_GH_IDENTITY_LIVE_ENABLED=True,
        DIDIT_GH_WORKFLOW_ID="gh-workflow",
        DIDIT_WEBHOOK_SECRET="test-secret",
        DIDIT_ENVIRONMENT="live",
        PAYSTACK_SECRET_KEY="sk_test_ghana_marketplace",
    )
    def test_production_requires_live_paystack_credentials(self):
        self.assertFalse(commerce_ready_for_country("GH"))

    @patch("commerce.ghana_checkout.GhanaPaystackClient")
    def test_cross_market_buyer_cannot_buy_ghana_listing(self, api_cls):
        self.buyer.country_code = "BR"
        self.buyer.save(update_fields=("country_code",))
        with self.assertRaises(ValidationError):
            self.checkout()
        api_cls.assert_not_called()
        self.assertEqual(
            ListingCommerceSettings.objects.get(listing=self.listing).stock_quantity, 3
        )

    @patch("commerce.ghana_checkout.GhanaPaystackClient")
    def test_ghana_shipping_uses_region_without_brazil_cep(self, api_cls):
        api_cls.return_value.initialize_checkout.side_effect = lambda **kw: {
            "reference": kw["reference"],
            "authorization_url": "https://checkout.paystack.com/gh-address",
        }
        order, payment = self.checkout(
            key="ghana-shipping", fulfillment="local_delivery",
            shipping={
                "country": "GH", "street": "Asokwa Road",
                "district": "Asokwa", "city": "Kumasi", "state": "Ashanti",
            }
        )
        self.assertEqual(order.shipping_address["state"], "ASHANTI")
        self.assertEqual(order.shipping_address["country"], "GH")
        self.assertEqual(payment.provider, "paystack")

    def test_signed_paystack_webhook_routes_transfer_and_rejects_tampering(self):
        import hashlib
        import hmac
        from unittest.mock import patch

        payload = {
            "event": "transfer.success",
            "data": {"reference": "ml-gh-batch-test"},
        }
        raw = json.dumps(payload, separators=(",", ":")).encode()
        signature = hmac.new(
            b"sk_test_ghana_marketplace", raw, hashlib.sha512
        ).hexdigest()

        with patch("payments.api.views.reconcile_ghana_paystack_event.delay") as queued:
            response = self.client.post(
                "/api/v1/webhooks/paystack/", data=raw,
                content_type="application/json",
                HTTP_X_PAYSTACK_SIGNATURE=signature,
            )
            self.assertEqual(response.status_code, 200)
            queued.assert_called_once_with(
                "transfer.success", {"reference": "ml-gh-batch-test"}
            )

            tampered = raw.replace(b"success", b"failed")
            response = self.client.post(
                "/api/v1/webhooks/paystack/", data=tampered,
                content_type="application/json",
                HTTP_X_PAYSTACK_SIGNATURE=signature,
            )
            self.assertEqual(response.status_code, 401)
            queued.assert_called_once()

    @override_settings(MARKETLIFT_PAYMENTS_ENABLED=False)
    def test_signed_transfer_webhook_still_reconciles_when_checkout_paused(self):
        import hashlib
        import hmac
        from unittest.mock import patch
        payload = {"event": "transfer.failed", "data": {"reference": "ml-gh-abcd"}}
        raw = json.dumps(payload).encode()
        signature = hmac.new(b"sk_test_ghana_marketplace", raw, hashlib.sha512).hexdigest()
        with patch("payments.api.views.reconcile_ghana_paystack_event.delay") as queued:
            response = self.client.post(
                "/api/v1/webhooks/paystack/", data=raw,
                content_type="application/json",
                HTTP_X_PAYSTACK_SIGNATURE=signature,
            )
        self.assertEqual(response.status_code, 200)
        queued.assert_called_once()
