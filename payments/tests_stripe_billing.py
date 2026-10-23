"""Stripe seller billing sandbox-contract tests: no real money or network."""
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings

from payments.models import Payment
from payments.providers.base import ProviderResult
from payments.providers.stripe_billing import StripeBillingProvider
from sellers.models import SellerProfile
from subscriptions.models import SellerPlan, SellerSubscription


@override_settings(
    STRIPE_SECRET_KEY="sk_test_marketlift",
    STRIPE_BILLING_WEBHOOK_SECRET="whsec_billing_test",
    MARKETLIFT_FRONTEND_URL="https://marketlift.com.br",
)
class StripeBillingProviderTests(SimpleTestCase):
    @patch("payments.providers.stripe_billing.StripeClient")
    def test_checkout_uses_server_price_and_scoped_idempotency(self, client_class):
        client = client_class.return_value
        client.v1.checkout.sessions.create.return_value = {
            "id": "cs_test_123",
            "url": "https://checkout.stripe.com/c/pay/cs_test_123",
        }
        payment = SimpleNamespace(
            id="5a5a", country_code="BR", currency="BRL",
            method="card", amount=Decimal("59.90"),
            user=SimpleNamespace(email="seller@example.com"),
            seller_plan=SimpleNamespace(name="Pro"),
            purpose="subscription",
            reference="ML-REF",
            idempotency_key="unique-key",
        )
        provider = StripeBillingProvider()
        result = provider.create_order(
            payment=payment,
            payer={"email": "seller@example.com"},
        )
        self.assertEqual(result.status, "pending")
        self.assertEqual(result.order_id, "cs_test_123")
        params, options = client.v1.checkout.sessions.create.call_args.args
        self.assertEqual(params["mode"], "payment")
        self.assertEqual(params["payment_method_types"], ["card"])
        self.assertEqual(params["line_items"][0]["price_data"]["unit_amount"], 5990)
        self.assertEqual(params["client_reference_id"], "ML-REF")
        self.assertEqual(
            params["metadata"]["marketlift_billing_payment_id"], "5a5a"
        )
        self.assertEqual(options["idempotency_key"], "marketlift-billing-unique-key")

    @patch("payments.providers.stripe_billing.StripeClient")
    def test_only_paid_checkout_sessions_confirm_payment(self, client_class):
        client_class.return_value.v1.checkout.sessions.retrieve.return_value = {
            "id": "cs_test_123", "mode": "payment", "status": "complete",
            "payment_status": "unpaid", "currency": "brl",
            "amount_total": 5990,
        }
        result = StripeBillingProvider().get_order("cs_test_123")
        self.assertEqual(result.status, "pending")
        self.assertEqual(result.amount, Decimal("59.90"))
        client_class.return_value.v1.checkout.sessions.retrieve.return_value[
            "payment_status"
        ] = "paid"
        self.assertEqual(StripeBillingProvider().get_order("cs_test_123").status, "paid")


@override_settings(
    MARKETLIFT_PAYMENTS_ENABLED=True,
    STRIPE_SECRET_KEY="sk_test_marketlift",
    STRIPE_BILLING_WEBHOOK_SECRET="whsec_billing_test",
)
class StripeBillingWebhookTests(TestCase):
    URL = "/api/v1/webhooks/stripe/billing/"

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            email="billing@example.com",
            password="testing-safe",
            full_name="Billing Seller",
        )
        self.seller = SellerProfile.objects.create(
            user=self.user, display_name="Billing Seller", country_code="BR"
        )
        self.plan = SellerPlan.objects.create(
            code="stripe-plan", name="Stripe Plan",
            monthly_price=Decimal("59.90"), yearly_price=Decimal("599.00"),
            listing_limit=15,
        )
        self.payment = Payment.objects.create(
            user=self.user, seller=self.seller,
            purpose=Payment.Purpose.SUBSCRIPTION, method=Payment.Method.CARD,
            amount=Decimal("59.90"), country_code="BR", currency="BRL",
            reference="ML-REF", idempotency_key="webhook-idempotency",
            provider="stripe", provider_order_id="cs_test_123",
            seller_plan=self.plan, billing_cycle="monthly",
        )

    def _event(self):
        return {
            "id": "evt_billing_test", "type": "checkout.session.completed",
            "data": {"object": {
                "id": "cs_test_123",
                "client_reference_id": self.payment.reference,
                "metadata": {
                    "marketlift_billing_payment_id": str(self.payment.id),
                    "marketlift_billing_reference": self.payment.reference,
                },
            }},
        }

    @patch("payments.stripe_billing_webhook.stripe.Webhook.construct_event")
    @patch("payments.stripe_billing_webhook.StripeBillingProvider.get_order")
    def test_paid_event_activates_exactly_once(self, get_order, verify):
        verify.return_value = self._event()
        get_order.return_value = ProviderResult(
            order_id="cs_test_123", payment_id="pi_test_123",
            status="paid", amount=Decimal("59.90"), currency="BRL",
        )
        for _ in range(2):
            response = self.client.post(
                self.URL, data=json.dumps({"test": True}),
                content_type="application/json", HTTP_STRIPE_SIGNATURE="fixture",
            )
            self.assertEqual(response.status_code, 200)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.Status.PAID)
        self.assertEqual(self.payment.provider_payment_id, "pi_test_123")
        self.assertEqual(
            SellerSubscription.objects.filter(seller=self.seller).count(), 1
        )

    @patch("payments.stripe_billing_webhook.stripe.Webhook.construct_event")
    @patch("payments.stripe_billing_webhook.StripeBillingProvider.get_order")
    def test_wrong_amount_is_never_fulfilled(self, get_order, verify):
        verify.return_value = self._event()
        get_order.return_value = ProviderResult(
            order_id="cs_test_123", status="paid",
            amount=Decimal("0.01"), currency="BRL",
        )
        # The provider confirmation cannot override a local price mismatch.
        # Exceptions become a non-success HTTP response and no entitlement.
        response = self.client.post(
            self.URL, data="{}", content_type="application/json",
            HTTP_STRIPE_SIGNATURE="fixture",
        )
        self.assertEqual(response.status_code, 409)
        self.assertFalse(SellerSubscription.objects.filter(seller=self.seller).exists())

    @patch("payments.stripe_billing_webhook.stripe.Webhook.construct_event")
    def test_mismatched_reference_does_not_activate(self, verify):
        event = self._event()
        event["data"]["object"]["client_reference_id"] = "DIFFERENT"
        verify.return_value = event
        response = self.client.post(
            self.URL, data="{}", content_type="application/json",
            HTTP_STRIPE_SIGNATURE="fixture",
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(SellerSubscription.objects.filter(seller=self.seller).exists())

    def test_invalid_stripe_signature_is_rejected(self):
        response = self.client.post(
            self.URL, data="{}", content_type="application/json",
            HTTP_STRIPE_SIGNATURE="t=invalid,v1=invalid",
        )
        self.assertEqual(response.status_code, 400)

    @patch("payments.stripe_billing_webhook.stripe.Webhook.construct_event")
    @patch("payments.stripe_billing_webhook.StripeBillingProvider.get_order")
    def test_unpaid_checkout_never_creates_subscription(self, get_order, verify):
        verify.return_value = self._event()
        get_order.return_value = ProviderResult(
            order_id="cs_test_123", status="pending",
            amount=Decimal("59.90"), currency="BRL",
        )
        response = self.client.post(
            self.URL, data="{}", content_type="application/json",
            HTTP_STRIPE_SIGNATURE="fixture",
        )
        self.assertEqual(response.status_code, 200)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.Status.PENDING)
        self.assertFalse(SellerSubscription.objects.filter(seller=self.seller).exists())
