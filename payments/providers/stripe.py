"""Stripe-hosted recurring platform billing; separate from Connect seller payouts."""
from decimal import Decimal
import logging
import re

import stripe
from django.conf import settings
from django.db import transaction
from stripe import StripeClient

from .base import BasePaymentProvider, PaymentProviderError, ProviderResult


logger = logging.getLogger(__name__)


def _safe_stripe_log_value(value, pattern):
    text = str(value or "")
    return text if re.fullmatch(pattern, text) else "unknown"


def plain(value):
    if isinstance(value, dict):
        return value
    return value.to_dict()


class StripeBillingProvider(BasePaymentProvider):
    name = "stripe"

    def __init__(self):
        key = getattr(settings, "STRIPE_SECRET_KEY", "")
        if not key:
            raise PaymentProviderError("Stripe billing is not configured.", retryable=False)
        # A first checkout may make four calls. Keep each call bounded and let
        # explicit retries reuse the durable payment's original idempotency key.
        self.client = StripeClient(
            key, max_network_retries=0,
            http_client=stripe.RequestsClient(timeout=(3.0, 6.0)),
        )

    def call(self, method, *args, operation="unknown"):
        try:
            return plain(method(*args))
        except stripe.StripeError as exc:
            # Never log the exception string, response body, parameters or API
            # key: they can contain payment details. Keep enough structured
            # Stripe metadata to find the failing request in the dashboard.
            status = getattr(exc, "http_status", None)
            retryable = not (
                isinstance(status, int) and 400 <= status < 500 and status not in {408, 409, 429}
            )
            if isinstance(exc, (stripe.AuthenticationError, stripe.PermissionError)):
                retryable = False
            if isinstance(exc, stripe.InvalidRequestError) and status is None:
                retryable = False
            logger.warning(
                "Stripe billing API error operation=%s type=%s status=%s code=%s param=%s request_id=%s",
                _safe_stripe_log_value(operation, r"[a-z_.]{1,64}"),
                type(exc).__name__,
                status if isinstance(status, int) and 400 <= status <= 599 else "unknown",
                _safe_stripe_log_value(getattr(exc, "code", None), r"[a-z0-9_]{1,64}"),
                _safe_stripe_log_value(getattr(exc, "param", None), r"[a-zA-Z0-9_.:\[\]-]{1,120}"),
                _safe_stripe_log_value(getattr(exc, "request_id", None), r"req_[A-Za-z0-9]{3,64}"),
            )
            if isinstance(exc, (stripe.AuthenticationError, stripe.PermissionError)):
                raise PaymentProviderError("Stripe billing is unavailable. Please contact support.", retryable=False) from exc
            if isinstance(exc, stripe.InvalidRequestError):
                raise PaymentProviderError("Stripe could not start billing. Please contact support.", retryable=retryable) from exc
            raise PaymentProviderError("Stripe could not complete the billing request. Please try again.", retryable=retryable) from exc

    @transaction.atomic
    def customer(self, seller):
        from subscriptions.models import SellerBillingAccount
        type(seller).objects.select_for_update().get(pk=seller.pk)
        account = SellerBillingAccount.objects.filter(seller=seller).first()
        if account:
            return account.stripe_customer_id
        customer = self.call(self.client.v1.customers.create, {
            "email": seller.user.email,
            "name": seller.display_name or seller.user.full_name,
            "metadata": {"marketlift_seller_id": str(seller.pk)},
        }, {"idempotency_key": f"billing-customer:{seller.pk}"}, operation="customers.create")
        return SellerBillingAccount.objects.create(seller=seller, stripe_customer_id=customer["id"]).stripe_customer_id

    @transaction.atomic
    def price(self, plan, country_code, cycle, amount=None):
        from subscriptions.models import SellerPlan
        from marketlift.markets.pricing import seller_plan_price
        from marketlift.markets.service import profile_for_country_code
        plan = SellerPlan.objects.select_for_update().get(pk=plan.pk)
        if not plan.stripe_product_id:
            product = self.call(self.client.v1.products.create, {
                "name": f"Marketlift {plan.name}", "metadata": {"marketlift_plan": plan.code},
            }, {"idempotency_key": f"billing-product:{plan.pk}"}, operation="products.create")
            plan.stripe_product_id = product["id"]
            plan.save(update_fields=("stripe_product_id", "updated_at"))
        profile = profile_for_country_code(country_code)
        amount = amount if amount is not None else seller_plan_price(plan=plan, country_code=country_code, billing_cycle=cycle)
        cents = int(amount * 100)
        if cents <= 0:
            raise PaymentProviderError("The selected plan has no positive configured price.", retryable=False)
        price = self.call(self.client.v1.prices.create, {
            "product": plan.stripe_product_id, "currency": profile.currency.lower(),
            "unit_amount": cents, "recurring": {"interval": "year" if cycle == "yearly" else "month"},
            "metadata": {"marketlift_plan": plan.code, "marketlift_cycle": cycle, "marketlift_country": country_code},
        }, {"idempotency_key": f"billing-price:{plan.pk}:{profile.currency}:{cycle}:{cents}"}, operation="prices.create")
        return price["id"], plan.stripe_product_id

    def create_order(self, *, payment, payer, card=None):
        if not getattr(settings, "STRIPE_WEBHOOK_SECRET", ""):
            raise PaymentProviderError("Stripe billing webhook is not configured.", retryable=False)
        if payment.purpose == "subscription" and not payment.auto_renew_consented_at:
            raise PaymentProviderError("Consent to automatic renewal is required.", retryable=False)
        if payment.method != "card":
            raise PaymentProviderError("Automatic Stripe subscriptions require card payment.", retryable=False)
        customer = self.customer(payment.seller)
        metadata = {"marketlift_billing_payment_id": str(payment.pk), "marketlift_seller_id": str(payment.seller_id)}
        base = settings.MARKETLIFT_FRONTEND_URL.rstrip("/")
        params = {
            "customer": customer, "client_reference_id": payment.reference,
            "payment_method_types": ["card"], "metadata": metadata,
            "success_url": f"{base}/selling/checkout?plan={payment.seller_plan.code if payment.seller_plan_id else ''}&cycle={payment.billing_cycle}&payment={payment.pk}",
            "cancel_url": f"{base}/selling/plan", "locale": "pt-BR",
        }
        if payment.purpose != "subscription":
            params["success_url"] = f"{base}/selling/listings?promotionPayment={payment.pk}"
            params["cancel_url"] = f"{base}/selling/listings"
        if payment.purpose == "subscription":
            price, _ = self.price(payment.seller_plan, payment.country_code, payment.billing_cycle, payment.amount)
            params.update(mode="subscription", line_items=[{"price": price, "quantity": 1}], subscription_data={"metadata": metadata})
        else:
            params.update(mode="payment", line_items=[{"quantity": 1, "price_data": {
                "currency": payment.currency.lower(), "unit_amount": int(payment.amount * 100),
                "product_data": {"name": f"Marketlift {payment.promotion_product.name}"},
            }}], payment_intent_data={"metadata": metadata})
        result = self.call(self.client.v1.checkout.sessions.create, params, {"idempotency_key": payment.idempotency_key}, operation="checkout.sessions.create")
        return self.extract(result)

    def extract(self, result):
        status = "success" if result.get("payment_status") == "paid" else "cancelled" if result.get("status") == "expired" else "pending"
        subscription = result.get("subscription")
        subscription_id = subscription.get("id") if isinstance(subscription, dict) else subscription
        intent = result.get("payment_intent")
        intent_id = intent.get("id") if isinstance(intent, dict) else intent
        return ProviderResult(
            order_id=result["id"], payment_id=intent_id or "", status=status,
            amount=Decimal(result["amount_total"]) / 100 if result.get("amount_total") is not None else None,
            currency=str(result.get("currency") or "").upper(),
            checkout_data={"authorization_url": result.get("url") or "", "customer_id": result.get("customer") or "", "stripe_subscription_id": subscription_id or ""},
        )

    def get_order(self, order_id):
        result = self.call(self.client.v1.checkout.sessions.retrieve, order_id, operation="checkout.sessions.retrieve")
        return self.extract(result)

    def recover_order(self, payment):
        """Find a session lost after a timeout without creating another checkout."""
        from subscriptions.models import SellerBillingAccount

        account = SellerBillingAccount.objects.filter(seller_id=payment.seller_id).first()
        if account is None:
            return None
        sessions = self.call(self.client.v1.checkout.sessions.list, {
            "customer": account.stripe_customer_id,
            "created": {"gte": max(0, int(payment.created_at.timestamp()) - 60)},
            "limit": 100,
        }, operation="checkout.sessions.list")
        for session in sessions.get("data", []):
            if (
                (session.get("metadata") or {}).get("marketlift_billing_payment_id") == str(payment.pk)
                and session.get("client_reference_id") == payment.reference
                and session.get("customer") == account.stripe_customer_id
            ):
                return self.extract(session)
        return None
