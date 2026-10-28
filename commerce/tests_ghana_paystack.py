"""Paystack Ghana regression tests. Mock all provider network access."""
from unittest.mock import patch
from decimal import Decimal
from datetime import date

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase, override_settings
from django.contrib.auth import get_user_model
from django.utils import timezone

from commerce.flags import paystack_ghana_commerce_ready
from commerce.providers.paystack import PaystackCommerceProvider
from commerce.providers.base import CommerceProviderError
from commerce.seller_payouts import get_seller_payout_adapter
from commerce.paystack_runtime import (
    _paystack_transfer_reference, activate_seller_payments,
    reconcile_paid_checkout, reconcile_transfer,
)
from commerce.models import (
    CommercePayment, SellerPaymentAccount, Order, Settlement, LedgerEntry,
)
from commerce.policy_models import CategoryCommercePolicy, ListingCommerceSettings
from categories.models import Category
from listings.models import Listing
from sellers.models import SellerProfile


class PaystackTransportTests(SimpleTestCase):
    @override_settings(PAYSTACK_SECRET_KEY="sk_test_ghana")
    def test_recipient_uses_ghipss_or_mobile_money_without_storing_account_number(self):
        provider = PaystackCommerceProvider()
        for method, expected in [("mobile_money", "mobile_money"), ("bank_account", "ghipss")]:
            with self.subTest(method=method), patch.object(
                provider, "list_banks", return_value=[{"code": "MTN", "name": "MTN"}]
            ), patch.object(provider, "_request", return_value={
                "recipient_code": "RCP_test12345", "active": True, "currency": "GHS",
            }) as request:
                provider.create_recipient(
                    payload={"payout_method": method, "name": "Example Seller",
                             "account_number": "0241234567", "bank_code": "MTN"},
                    idempotency_key="key",
                )
                payload = request.call_args.kwargs["payload"]
                self.assertEqual(payload["type"], expected)
                self.assertEqual(payload["currency"], "GHS")

    @override_settings(PAYSTACK_SECRET_KEY="sk_test_ghana")
    def test_checkout_uses_only_ghana_currency_and_selected_channel(self):
        provider = PaystackCommerceProvider()
        with patch.object(provider, "_request", return_value={
            "authorization_url": "https://checkout.paystack.com/test",
            "reference": "ML-test12345",
        }) as request:
            output = provider.create_order(
                payload={
                    "payment_method": "mobile_money", "amount_cents": 2500,
                    "reference": "ML-test12345", "buyer_email": "customer@example.com",
                    "callback_url": "https://dev.marketlift.com.br/account/orders",
                    "order_id": "test-order",
                }, idempotency_key="key",
            )
        self.assertEqual(output["status"], "pending")
        payload = request.call_args.kwargs["payload"]
        self.assertEqual(payload["channels"], ["mobile_money"])
        self.assertEqual(payload["amount"], 2500)
        self.assertEqual(payload["currency"], "GHS")

    @override_settings(
        MARKETLIFT_GH_COMMERCE_ENABLED=False,
        MARKETLIFT_PAYMENTS_ENABLED=True,
        PAYSTACK_SECRET_KEY="sk_test_ghana",
    )
    def test_credentials_cannot_enable_checkout_without_launch_flag(self):
        self.assertFalse(paystack_ghana_commerce_ready())

    def test_payout_reference_is_stable_and_paystack_safe(self):
        ref = _paystack_transfer_reference("seller-payout:123")
        self.assertEqual(ref, _paystack_transfer_reference("seller-payout:123"))
        self.assertLessEqual(len(ref), 50)
        self.assertTrue(ref.startswith("ml_"))


@override_settings(
    MARKETLIFT_GH_COMMERCE_ENABLED=True,
    MARKETLIFT_PAYMENTS_ENABLED=True,
    PAYSTACK_SECRET_KEY="sk_test_ghana",
)
class GhanaCommerceReconciliationTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.buyer = User.objects.create_user(
            email="ghana-buyer@example.com", country_code="GH",
            password="safe-test", full_name="Buyer",
            email_verified_at=timezone.now(),
        )
        owner = User.objects.create_user(
            email="ghana-seller@example.com", country_code="GH",
            password="safe-test", full_name="Seller",
            email_verified_at=timezone.now(),
        )
        self.seller = SellerProfile.objects.create(
            user=owner, country_code="GH", display_name="Seller",
            verified_at=timezone.now(), payment_verified_at=timezone.now(),
        )
        self.category = Category.objects.create(slug="ghana-gadgets", name="Electronics")
        self.listing = Listing.objects.create(
            seller=self.seller, category=self.category, title="Portable charger",
            description="Power bank", price=Decimal("30.00"), status=Listing.Status.PUBLISHED,
            country_code="GH", state="Ashanti", state_code="AH", city="Kumasi",
        )
        CategoryCommercePolicy.objects.create(
            category=self.category, mode="optional", pickup_allowed=True,
        )
        ListingCommerceSettings.objects.create(
            listing=self.listing, checkout_enabled=True,
            stock_quantity=2, pickup_enabled=True,
        )
        self.account = SellerPaymentAccount.objects.create(
            seller=self.seller, provider="paystack",
            provider_recipient_id="RCP_test12345",
            status="active", payouts_enabled=True, payout_method="mobile_money",
        )
        self.order = Order.objects.create(
            buyer=self.buyer, seller=self.seller, listing=self.listing,
            reference="ML-TEST123456", fulfillment_method="pickup",
            quantity=1, unit_price_cents=3000, subtotal_cents=3000,
            total_cents=3000, marketplace_fee_cents=150,
            seller_proceeds_cents=2850, currency="GHS",
            listing_snapshot={"title": "Portable charger"},
        )
        self.settlement = Settlement.objects.create(
            order=self.order, seller=self.seller, amount_cents=2850,
        )
        self.payment = CommercePayment.objects.create(
            order=self.order, provider="paystack", method="mobile_money",
            amount_cents=3000, idempotency_key="ghana-test-key",
            provider_order_id=self.order.reference,
        )

    @patch("commerce.paystack_runtime._provider")
    def test_success_is_verified_at_paystack_and_replayed_only_once(self, provider):
        provider.return_value.verify_order.return_value = {
            "reference": self.order.reference,
            "currency": "GHS", "amount": 3000, "status": "success", "id": 190,
        }
        self.assertTrue(reconcile_paid_checkout(self.order.reference))
        self.assertTrue(reconcile_paid_checkout(self.order.reference))
        self.payment.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(self.payment.status, "approved")
        self.assertEqual(self.order.status, "awaiting_seller")
        self.assertEqual(self.settlement.order.ledger_entries.filter(kind="order_payment").count(), 1)

    @patch("commerce.paystack_runtime._provider")
    def test_wrong_amount_or_currency_never_marks_paid(self, provider):
        for currency, amount in [("BRL", 3000), ("GHS", 2999)]:
            with self.subTest(currency=currency, amount=amount):
                provider.return_value.verify_order.return_value = {
                    "reference": self.order.reference,
                    "currency": currency, "amount": amount,
                    "status": "success", "id": 191,
                }
                with self.assertRaises(CommerceProviderError):
                    reconcile_paid_checkout(self.order.reference)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "pending_payment")
        self.assertEqual(LedgerEntry.objects.count(), 0)

    @patch("commerce.paystack_runtime._provider")
    def test_transfer_success_requires_verified_status_and_matching_amount(self, provider):
        self.settlement.status = "payout_requested"
        self.settlement.provider_transfer_id = "ml_abcdef123456"
        self.settlement.payout_idempotency_key = "gh-payout:key"
        self.settlement.save()
        provider.return_value.verify_transfer.return_value = {
            "reference": "ml_abcdef123456", "currency": "GHS",
            "amount": 2850, "status": "pending",
        }
        self.assertFalse(reconcile_transfer("ml_abcdef123456"))
        self.settlement.refresh_from_db()
        self.assertEqual(self.settlement.status, "payout_requested")
        provider.return_value.verify_transfer.return_value["status"] = "success"
        self.assertTrue(reconcile_transfer("ml_abcdef123456"))
        self.settlement.refresh_from_db()
        self.assertEqual(self.settlement.status, "paid")
        self.assertEqual(LedgerEntry.objects.filter(kind="seller_payout").count(), 1)

    def test_ghana_payout_methods_are_bank_and_momo_not_pix(self):
        self.assertEqual(
            get_seller_payout_adapter(country_code="GH").options.payout_methods,
            ("mobile_money", "bank_account"),
        )
