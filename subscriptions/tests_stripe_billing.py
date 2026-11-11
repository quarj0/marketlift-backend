from copy import deepcopy
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import Mock

from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import User
from sellers.models import SellerProfile
from payments.models import Payment
from .models import SellerBillingAccount, SellerPlan, SellerSubscription
from .services import _period_end, get_active_subscription, get_effective_plan
from .stripe_billing import sync_subscription


class RecurringBillingTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="billing@example.com", password="password123", full_name="Seller")
        self.seller = SellerProfile.objects.create(user=self.user)
        SellerPlan.objects.create(code="free", name="Free", listing_limit=5)
        self.plan = SellerPlan.objects.create(code="pro", name="Pro", monthly_price=90, yearly_price=900, promotion_credits=4)
        SellerBillingAccount.objects.create(seller=self.seller, stripe_customer_id="cus_test")
        self.payment = Payment.objects.create(user=self.user, seller=self.seller, purpose="subscription", seller_plan=self.plan, billing_cycle="monthly", method="card", amount=90, currency="BRL", country_code="BR", provider="stripe", reference="ML-INITIAL", idempotency_key="initial", auto_renew_consented_at=timezone.now())
        self.start = timezone.now().replace(microsecond=0)
        self.end = self.start + timedelta(days=30)
        self.snapshot = {
            "id": "sub_test", "customer": "cus_test", "status": "active",
            "metadata": {"marketlift_billing_payment_id": str(self.payment.pk)},
            "cancel_at_period_end": False,
            "latest_invoice": {"id": "in_first", "status": "paid", "amount_paid": 9000, "currency": "brl", "hosted_invoice_url": "https://invoice.stripe.com/i/test"},
            "items": {"data": [{"id": "si_test", "current_period_start": int(self.start.timestamp()), "current_period_end": int(self.end.timestamp()), "price": {"currency": "brl", "metadata": {"marketlift_plan": "pro", "marketlift_cycle": "monthly", "marketlift_country": "BR"}}}]},
        }
        self.provider = Mock()
        self.provider.call.side_effect = lambda *args, **kwargs: deepcopy(self.snapshot)

    def sync(self):
        return sync_subscription("sub_test", provider=self.provider)

    def test_paid_invoice_activates_exact_provider_period_and_receipt_once(self):
        sub = self.sync()
        self.sync()
        self.payment.refresh_from_db()
        self.assertEqual(sub.current_period_end, self.end)
        self.assertEqual(self.payment.subscription_id, sub.pk)
        self.assertEqual(self.payment.status, "paid")
        self.assertEqual(self.payment.checkout_data["invoice_url"], "https://invoice.stripe.com/i/test")
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(get_effective_plan(self.seller).code, "pro")

    def test_renewal_invoice_extends_period_once_and_records_history(self):
        sub = self.sync()
        self.snapshot["latest_invoice"]["id"] = "in_renewal"
        self.snapshot["items"]["data"][0]["current_period_end"] += 30 * 86400
        self.sync()
        self.sync()
        sub.refresh_from_db()
        self.assertEqual(sub.current_period_end, self.end + timedelta(days=30))
        self.assertEqual(Payment.objects.count(), 2)
        self.assertEqual(Payment.objects.filter(provider_payment_id="in_renewal").count(), 1)

    def test_unpaid_initial_invoice_never_grants_access(self):
        self.snapshot["latest_invoice"]["status"] = "open"
        self.snapshot["status"] = "incomplete"
        self.assertIsNone(self.sync())
        self.assertFalse(SellerSubscription.objects.exists())
        self.assertEqual(get_effective_plan(self.seller).code, "free")

    def test_failed_renewal_preserves_only_previously_paid_access(self):
        sub = self.sync()
        self.snapshot["latest_invoice"].update(id="in_failed", status="open", amount_paid=0)
        self.snapshot["status"] = "past_due"
        self.snapshot["items"]["data"][0]["current_period_end"] += 30 * 86400
        self.sync()
        sub.refresh_from_db()
        self.assertEqual(sub.current_period_end, self.end)
        self.assertEqual(sub.status, "past_due")
        self.assertEqual(get_effective_plan(self.seller).code, "pro")
        sub.current_period_end = timezone.now() - timedelta(seconds=1)
        sub.save()
        self.assertEqual(get_effective_plan(self.seller).code, "free")
        self.assertEqual(Payment.objects.count(), 1)

    def test_cancel_at_period_end_keeps_paid_access_then_provider_cancellation_revokes(self):
        sub = self.sync()
        self.snapshot["cancel_at_period_end"] = True
        self.sync()
        sub.refresh_from_db()
        self.assertTrue(sub.cancel_at_period_end)
        self.assertEqual(get_effective_plan(self.seller).code, "pro")
        self.snapshot["status"] = "canceled"
        self.sync()
        self.assertEqual(get_effective_plan(self.seller).code, "free")

    def test_customer_or_currency_mismatch_cannot_grant_access(self):
        self.snapshot["customer"] = "cus_other"
        with self.assertRaises(ValidationError):
            self.sync()
        self.snapshot["customer"] = "cus_test"
        self.snapshot["items"]["data"][0]["price"]["currency"] = "usd"
        with self.assertRaises(ValidationError):
            self.sync()
        self.assertFalse(SellerSubscription.objects.exists())

    def test_annual_plan_refreshes_monthly_credits_only_once_per_month(self):
        start = timezone.now() - timedelta(days=45)
        sub = SellerSubscription.objects.create(seller=self.seller, plan=self.plan, billing_cycle="yearly", current_period_start=start, current_period_end=timezone.now() + timedelta(days=320), promotion_credits_remaining=0, promotion_credits_next_at=timezone.now() - timedelta(days=15))
        self.assertEqual(get_active_subscription(self.seller).promotion_credits_remaining, 4)
        sub.refresh_from_db()
        sub.promotion_credits_remaining = 1
        sub.save()
        self.assertEqual(get_active_subscription(self.seller).promotion_credits_remaining, 1)

    def test_retiring_a_plan_does_not_remove_previously_paid_benefits(self):
        self.sync()
        self.plan.active = False
        self.plan.save()
        self.assertEqual(get_effective_plan(self.seller).code, "pro")
        self.sync()
        self.assertEqual(get_effective_plan(self.seller).code, "pro")

    def test_webhook_replay_does_not_repeat_provider_reconciliation(self):
        from unittest.mock import patch
        from .stripe_billing import process_billing_event
        with patch("subscriptions.stripe_billing.StripeBillingProvider", return_value=self.provider):
            for _ in range(2):
                self.assertTrue(process_billing_event(event_id="evt_invoice", event_type="invoice.paid", data={"id": "in_first", "subscription": "sub_test"}, raw=b"signed-event"))
        self.assertEqual(self.provider.call.call_count, 1)
        self.assertEqual(Payment.objects.count(), 1)

    def test_calendar_period_handles_month_ends_and_leap_years(self):
        start = datetime(2028, 1, 31, tzinfo=dt_timezone.utc)
        self.assertEqual(_period_end(start, "monthly").day, 29)
        leap = datetime(2028, 2, 29, tzinfo=dt_timezone.utc)
        self.assertEqual(_period_end(leap, "yearly"), datetime(2029, 2, 28, tzinfo=dt_timezone.utc))


    def test_confirmation_recovers_a_paid_session_without_creating_checkout(self):
        from unittest.mock import patch
        from payments.providers.base import ProviderResult
        from payments.services import refresh_payment
        provider = Mock()
        provider.recover_order.return_value = ProviderResult(
            order_id="cs_recovered", status="success", amount=Decimal("90.00"), currency="BRL",
            checkout_data={"stripe_subscription_id": "sub_test"},
        )
        with patch("payments.services.get_payment_provider", return_value=provider), patch("subscriptions.stripe_billing.StripeBillingProvider", return_value=self.provider):
            refresh_payment(payment=self.payment)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.Status.PAID)
        self.assertEqual(self.payment.provider_order_id, "cs_recovered")
        self.assertEqual(self.payment.subscription.provider_subscription_id, "sub_test")
        self.assertEqual(get_effective_plan(self.seller).code, "pro")
        self.assertEqual(Payment.objects.count(), 1)
        provider.create_order.assert_not_called()


@override_settings(STRIPE_SECRET_KEY="sk_test_stub", STRIPE_WEBHOOK_SECRET="whsec_test", MARKETLIFT_FRONTEND_URL="https://dev.marketlift.com.br")
class StripeCheckoutContractTests(TestCase):
    def test_subscription_checkout_is_recurring_card_and_carries_owned_metadata(self):
        from unittest.mock import patch
        from payments.providers.stripe import StripeBillingProvider
        payment = Mock(method="card", pk="pay-one", seller_id="seller-one", purpose="subscription", reference="ML-ONE", idempotency_key="request-one", billing_cycle="yearly", country_code="BR", amount=Decimal("899.00"), currency="BRL", seller_plan_id="plan-one", auto_renew_consented_at=timezone.now())
        payment.seller_plan.code = "pro"
        with patch("payments.providers.stripe.StripeClient") as client:
            client.return_value.v1.checkout.sessions.create.return_value = {"id": "cs_one", "url": "https://checkout.stripe.com/c/pay/test", "status": "open", "payment_status": "unpaid", "amount_total": 89900, "currency": "brl"}
            provider = StripeBillingProvider()
            with patch.object(provider, "customer", return_value="cus_one"), patch.object(provider, "price", return_value=("price_year", "prod_pro")):
                result = provider.create_order(payment=payment, payer={})
            params, options = client.return_value.v1.checkout.sessions.create.call_args.args
            self.assertEqual(params["mode"], "subscription")
            self.assertEqual(params["payment_method_types"], ["card"])
            self.assertEqual(params["line_items"], [{"price": "price_year", "quantity": 1}])
            self.assertEqual(params["subscription_data"]["metadata"]["marketlift_billing_payment_id"], "pay-one")
            self.assertNotIn("transfer_data", params)
            self.assertEqual(options["idempotency_key"], "request-one")
            self.assertEqual(result.amount, Decimal("899.00"))
            self.assertEqual(result.status, "pending")


    def test_stripe_billing_api_errors_keep_sensitive_details_out_of_logs(self):
        import stripe
        from unittest.mock import patch
        from payments.providers.base import PaymentProviderError
        from payments.providers.stripe import StripeBillingProvider

        with patch("payments.providers.stripe.StripeClient"):
            provider = StripeBillingProvider()
        sensitive_detail = "private@example.com sk_live_do_not_log"
        failure = stripe.InvalidRequestError(sensitive_detail, param="customer")
        with self.assertLogs("payments.providers.stripe", level="WARNING") as captured:
            with self.assertRaisesMessage(PaymentProviderError, "Please contact support"):
                provider.call(Mock(side_effect=failure), operation="checkout.sessions.create")
        self.assertIn("checkout.sessions.create", captured.output[0])
        self.assertIn("InvalidRequestError", captured.output[0])
        self.assertNotIn(sensitive_detail, captured.output[0])
        self.assertNotIn("sk_live_", captured.output[0])

    def test_promotions_use_one_time_checkout_and_return_to_listings(self):
        from unittest.mock import patch
        from payments.providers.stripe import StripeBillingProvider
        payment = Mock(method="card", pk="promo-pay", seller_id="seller-one", purpose="promotion", reference="ML-PROMO", idempotency_key="promo-key", billing_cycle="", country_code="BR", amount=Decimal("20.00"), currency="BRL", seller_plan_id=None)
        payment.promotion_product.name = "Featured"
        with patch("payments.providers.stripe.StripeClient") as client:
            client.return_value.v1.checkout.sessions.create.return_value = {"id": "cs_promo", "status": "open", "payment_status": "unpaid", "amount_total": 2000, "currency": "brl"}
            provider = StripeBillingProvider()
            with patch.object(provider, "customer", return_value="cus_one"):
                provider.create_order(payment=payment, payer={})
            params = client.return_value.v1.checkout.sessions.create.call_args.args[0]
            self.assertEqual(params["mode"], "payment")
            self.assertNotIn("subscription_data", params)
            self.assertIn("/selling/listings?promotionPayment=promo-pay", params["success_url"])


@override_settings(STRIPE_SECRET_KEY="sk_test_stub", STRIPE_WEBHOOK_SECRET="whsec_test", MARKETLIFT_PAYMENTS_ENABLED=True)
class DurableSubscriptionCheckoutTests(TestCase):
    def setUp(self):
        from platform_settings.market_catalog import ensure_market_catalog
        from platform_settings.models import Market, SellerPlanMarketPrice
        from marketlift.markets.service import invalidate_market_cache
        ensure_market_catalog()
        market = Market.objects.get(code="BR")
        market.payment_provider = "stripe"
        market.payment_methods = ["card"]
        market.save()
        invalidate_market_cache()
        user = User.objects.create_user(email="retry@example.com", password="password123", full_name="Retry Seller")
        self.seller = SellerProfile.objects.create(user=user)
        self.plan = SellerPlan.objects.create(code="pro", name="Pro", monthly_price=90, yearly_price=900)
        SellerPlanMarketPrice.objects.create(market=market, plan=self.plan, monthly_price=90, yearly_price=900)
        self.kwargs = dict(seller=self.seller, plan=self.plan, billing_cycle="monthly", method="card", auto_renew_consent=True, idempotency_key="durable-request")

    def test_ambiguous_provider_failure_reuses_persisted_attempt(self):
        from unittest.mock import patch
        from payments.services import create_subscription_payment
        with patch("payments.services._send_to_provider", side_effect=ValidationError("Network timeout")) as send:
            for _ in range(2):
                with self.assertRaisesMessage(ValidationError, "Network timeout"):
                    create_subscription_payment(**self.kwargs)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args_list[0].kwargs["payment"].pk, send.call_args_list[1].kwargs["payment"].pk)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertIsNotNone(Payment.objects.get().auto_renew_consented_at)

    def test_pending_stripe_history_refresh_is_read_only_and_checkout_retry_reuses_attempt(self):
        from unittest.mock import patch
        from payments.services import create_subscription_payment, refresh_payment

        with patch("payments.services._send_to_provider", side_effect=ValidationError("Network timeout")) as send:
            with self.assertRaisesMessage(ValidationError, "Network timeout"):
                create_subscription_payment(**self.kwargs)
            attempt = Payment.objects.get()
            self.assertEqual(attempt.status, Payment.Status.PENDING)
            self.assertFalse(attempt.provider_order_id)

            send.reset_mock()
            refreshed = refresh_payment(payment=attempt)
            self.assertEqual(refreshed.pk, attempt.pk)
            self.assertEqual(refreshed.status, Payment.Status.PENDING)
            send.assert_not_called()

            # A new click in the browser must retry the same persisted
            # payment/Stripe idempotency key rather than create a second one.
            with self.assertRaisesMessage(ValidationError, "Network timeout"):
                create_subscription_payment(**{**self.kwargs, "idempotency_key": "new-browser-click"})
            self.assertEqual(send.call_count, 1)
            retried = send.call_args.kwargs["payment"]
            self.assertEqual(retried.pk, attempt.pk)
            self.assertEqual(retried.idempotency_key, "durable-request")

        self.assertEqual(Payment.objects.count(), 1)

    def test_backend_requires_explicit_renewal_consent(self):
        from payments.services import create_subscription_payment
        self.kwargs["auto_renew_consent"] = False
        with self.assertRaisesMessage(ValidationError, "Consent to automatic renewal"):
            create_subscription_payment(**self.kwargs)
        self.assertFalse(Payment.objects.exists())

    def test_existing_recurring_subscription_prevents_a_second_subscription(self):
        from payments.services import create_subscription_payment
        SellerSubscription.objects.create(seller=self.seller, plan=self.plan, provider_subscription_id="sub_existing", provider_status="active")
        with self.assertRaisesMessage(ValidationError, "Manage your existing Stripe subscription"):
            create_subscription_payment(**self.kwargs)
        self.assertFalse(Payment.objects.exists())

    def test_failed_attempt_recovers_with_original_key_and_clears_failure(self):
        from unittest.mock import patch
        from payments.providers.base import PaymentProviderError, ProviderResult
        from payments.services import create_subscription_payment, refresh_payment
        provider = Mock(name="stripe")
        provider.name = "stripe"
        provider.create_order.side_effect = [
            PaymentProviderError("Stripe could not complete the billing request. Please try again."),
            ProviderResult(order_id="cs_recovered", status="pending", amount=Decimal("90.00"), currency="BRL", checkout_data={"authorization_url": "https://checkout.stripe.com/c/pay/cs_recovered"}),
        ]
        with patch("payments.services.get_payment_provider", return_value=provider):
            pending = create_subscription_payment(**self.kwargs)
            self.assertEqual(pending.status, Payment.Status.PENDING)
            original = Payment.objects.get()
            self.assertEqual(original.status, Payment.Status.PENDING)
            self.assertTrue(original.failure_message)
            # Status refresh stays read-only; only an explicit checkout retry
            # may recover an uninitialized attempt.
            recovered = create_subscription_payment(**self.kwargs)
        recovered.refresh_from_db()
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(recovered.pk, original.pk)
        self.assertEqual(recovered.idempotency_key, "durable-request")
        self.assertEqual(recovered.provider_order_id, "cs_recovered")
        self.assertEqual(recovered.failure_message, "")
        self.assertEqual(recovered.status, Payment.Status.PENDING)
        keys = [call.kwargs["payment"].idempotency_key for call in provider.create_order.call_args_list]
        self.assertEqual(keys, ["durable-request", "durable-request"])

    def test_second_purchase_rejection_preserves_reconciled_payment(self):
        from unittest.mock import patch
        from payments.services import create_subscription_payment
        initial = Payment.objects.create(
            user=self.seller.user, seller=self.seller, purpose="subscription",
            seller_plan=self.plan, billing_cycle="monthly", method="card",
            amount=90, currency="BRL", country_code="BR", provider="stripe",
            reference="ML-RECOVERED", idempotency_key="original-attempt",
            provider_order_id="cs_already_paid", auto_renew_consented_at=timezone.now(),
        )

        def confirm_paid(*, payment, request=None):
            subscription = SellerSubscription.objects.create(
                seller=self.seller, plan=self.plan, provider_subscription_id="sub_recovered",
                provider_status="active", current_period_end=timezone.now() + timedelta(days=30),
            )
            payment.status = Payment.Status.PAID
            payment.subscription = subscription
            payment.save()
            return payment

        with patch("payments.services.refresh_payment", side_effect=confirm_paid):
            with self.assertRaisesMessage(ValidationError, "Your subscription is already active"):
                create_subscription_payment(**self.kwargs)
        initial.refresh_from_db()
        self.assertEqual(initial.status, Payment.Status.PAID)
        self.assertEqual(initial.subscription.provider_subscription_id, "sub_recovered")
        self.assertEqual(Payment.objects.count(), 1)

    def test_definitive_stripe_rejection_is_returned_as_failed_without_status_retry(self):
        from unittest.mock import patch
        from payments.providers.base import PaymentProviderError
        from payments.services import create_subscription_payment, refresh_payment
        provider = Mock()
        provider.name = "stripe"
        provider.create_order.side_effect = PaymentProviderError("Stripe rejected the checkout.", retryable=False)
        with patch("payments.services.get_payment_provider", return_value=provider):
            failed = create_subscription_payment(**self.kwargs)
            self.assertEqual(failed.status, Payment.Status.FAILED)
            self.assertIsNotNone(failed.failed_at)
            self.assertEqual(refresh_payment(payment=failed).status, Payment.Status.FAILED)
        provider.recover_order.assert_not_called()
        self.assertEqual(provider.create_order.call_count, 1)
        self.assertEqual(Payment.objects.count(), 1)

    def test_ambiguous_checkout_remains_pending_and_confirmation_does_not_resubmit(self):
        from unittest.mock import patch
        from payments.providers.base import PaymentProviderError
        from payments.services import create_subscription_payment, refresh_payment
        provider = Mock()
        provider.name = "stripe"
        provider.create_order.side_effect = PaymentProviderError("Network timeout")
        provider.recover_order.return_value = None
        with patch("payments.services.get_payment_provider", return_value=provider):
            pending = create_subscription_payment(**self.kwargs)
            self.assertEqual(pending.status, Payment.Status.PENDING)
            self.assertEqual(refresh_payment(payment=pending).status, Payment.Status.PENDING)
        self.assertEqual(provider.create_order.call_count, 1)
        provider.recover_order.assert_called_once()
        self.assertFalse(SellerSubscription.objects.exists())

    def test_session_recovery_reads_only_owned_payment_metadata(self):
        from unittest.mock import patch
        from payments.providers.stripe import StripeBillingProvider
        from payments.services import create_subscription_payment, refresh_payment
        from payments.providers.base import PaymentProviderError
        provider = Mock()
        provider.name = "stripe"
        provider.create_order.side_effect = PaymentProviderError("Timeout")
        with patch("payments.services.get_payment_provider", return_value=provider):
            pending = create_subscription_payment(**self.kwargs)
        SellerBillingAccount.objects.create(seller=self.seller, stripe_customer_id="cus_owned")
        session = {
            "id": "cs_owned", "client_reference_id": pending.reference, "customer": "cus_owned",
            "metadata": {"marketlift_billing_payment_id": str(pending.pk)},
            "status": "expired", "payment_status": "unpaid", "amount_total": 9000, "currency": "brl",
        }
        with patch("payments.providers.stripe.StripeClient") as client:
            client.return_value.v1.checkout.sessions.list.return_value = {"data": [
                {**session, "id": "cs_other", "metadata": {"marketlift_billing_payment_id": "another-payment"}},
                {**session, "id": "cs_wrong_customer", "customer": "cus_other"},
                {**session, "id": "cs_wrong_reference", "client_reference_id": "ML-OTHER"},
                session,
            ]}
            recovered = refresh_payment(payment=pending)
            self.assertEqual(recovered.status, Payment.Status.CANCELLED)
            self.assertEqual(recovered.provider_order_id, "cs_owned")
            client.return_value.v1.checkout.sessions.create.assert_not_called()
            client.return_value.v1.customers.create.assert_not_called()
            params = client.return_value.v1.checkout.sessions.list.call_args.args[0]
            self.assertEqual(params["customer"], "cus_owned")
            self.assertEqual(params["limit"], 100)

    def test_checkout_errors_preserve_an_outcome_confirmed_during_provider_call(self):
        from unittest.mock import patch
        from payments.providers.base import PaymentProviderError
        from payments.services import create_subscription_payment

        for status, timestamp_field in (
            (Payment.Status.PAID, "paid_at"),
            (Payment.Status.REFUNDED, "refunded_at"),
            (Payment.Status.CANCELLED, "cancelled_at"),
            (Payment.Status.FAILED, "failed_at"),
        ):
            for retryable in (True, False):
                with self.subTest(status=status, retryable=retryable):
                    confirmed_at = timezone.now()

                    def settle_then_raise(*, payment, payer, card):
                        # A separate webhook updates the database while the
                        # request still holds its original pending instance.
                        Payment.objects.filter(pk=payment.pk).update(**{
                            "status": status,
                            timestamp_field: confirmed_at,
                            "provider_status": "webhook-confirmed",
                            "provider_order_id": "cs_webhook",
                            "failure_message": "",
                        })
                        raise PaymentProviderError("Checkout request failed", retryable=retryable)

                    provider = Mock()
                    provider.name = "stripe"
                    provider.create_order.side_effect = settle_then_raise
                    with patch("payments.services.get_payment_provider", return_value=provider):
                        payment = create_subscription_payment(**{
                            **self.kwargs,
                            "idempotency_key": f"confirmed-{status}-{retryable}",
                        })
                    self.assertEqual(payment.status, status)
                    payment.refresh_from_db()
                    self.assertEqual(payment.status, status)
                    self.assertEqual(getattr(payment, timestamp_field), confirmed_at)
                    self.assertEqual(payment.provider_status, "webhook-confirmed")
                    self.assertEqual(payment.provider_order_id, "cs_webhook")
                    self.assertEqual(payment.failure_message, "")
