"""Stripe-hosted, one-time BRL checkout for Marketlift seller services.

Buyer-to-seller Stripe Connect orders use commerce/ and a different webhook.
A plan cycle here is a one-time purchase, not an auto-renewing Stripe Billing
subscription; Marketlift's SellerSubscription handles the entitlement period.
"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import urlparse

import stripe
from django.conf import settings
from stripe import StripeClient

from .base import BasePaymentProvider, PaymentProviderError, ProviderResult


def _as_dict(value):
    if isinstance(value, dict):
        return value
    converter = getattr(value, "to_dict", None)
    return converter() if callable(converter) else dict(value)


class StripeBillingProvider(BasePaymentProvider):
    name = "stripe"

    def __init__(self):
        secret = str(getattr(settings, "STRIPE_SECRET_KEY", "") or "").strip()
        signing_secret = str(
            getattr(settings, "STRIPE_BILLING_WEBHOOK_SECRET", "") or ""
        ).strip()
        if not secret or not signing_secret:
            raise PaymentProviderError(
                "Stripe seller billing requires STRIPE_SECRET_KEY and "
                "STRIPE_BILLING_WEBHOOK_SECRET."
            )
        self.client = StripeClient(secret, max_network_retries=2)

    @staticmethod
    def _frontend_origin():
        base = str(
            getattr(settings, "MARKETLIFT_FRONTEND_URL", "") or
            "https://marketlift.com.br"
        ).strip().rstrip("/")
        parsed = urlparse(base)
        # HTTP only for local development. Never redirect to arbitrary URLs
        # submitted by a client.
        if parsed.scheme != "https" and not (
            parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1"}
        ):
            raise PaymentProviderError("A valid storefront origin is required.")
        if not parsed.netloc or parsed.username or parsed.password or parsed.path not in {"", "/"}:
            raise PaymentProviderError("Invalid storefront origin.")
        return base

    def _call(self, method, *args):
        try:
            return _as_dict(method(*args))
        except stripe.StripeError as exc:
            raise PaymentProviderError(
                "Stripe seller billing request failed."
            ) from exc

    def create_order(self, *, payment, payer: dict, card=None):
        if payment.country_code != "BR" or payment.currency != "BRL":
            raise PaymentProviderError("Stripe seller billing currently supports BRL only.")
        if payment.method != "card":
            raise PaymentProviderError("Stripe seller billing currently supports cards only.")
        amount = int(
            (Decimal(payment.amount) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )
        if amount <= 0:
            raise PaymentProviderError("Stripe checkout requires a positive amount.")
        origin = self._frontend_origin()
        name = (
            f"Marketlift {payment.seller_plan.name} seller plan"
            if payment.purpose == "subscription"
            else f"Marketlift {payment.promotion_product.name} listing promotion"
        )
        metadata = {
            "marketlift_billing_payment_id": str(payment.id),
            "marketlift_billing_reference": payment.reference,
            "marketlift_billing_purpose": payment.purpose,
        }
        session = self._call(
            self.client.v1.checkout.sessions.create,
            {
                "mode": "payment",
                "payment_method_types": ["card"],
                "line_items": [{
                    "price_data": {
                        "currency": "brl",
                        "unit_amount": amount,
                        "product_data": {"name": name[:255]},
                    },
                    "quantity": 1,
                }],
                "customer_email": str(payer.get("email") or payment.user.email),
                "client_reference_id": payment.reference,
                "metadata": metadata,
                "payment_intent_data": {"metadata": metadata},
                "success_url": origin + "/selling/payments?billing=success&payment=" + str(payment.id),
                "cancel_url": origin + "/selling/payments?billing=cancelled&payment=" + str(payment.id),
                "locale": "pt-BR",
            },
            {"idempotency_key": "marketlift-billing-" + payment.idempotency_key},
        )
        if not session.get("id") or not session.get("url"):
            raise PaymentProviderError("Stripe did not return a usable checkout session.")
        return ProviderResult(
            order_id=str(session["id"]),
            status="pending",
            status_detail="Stripe Checkout session created.",
            checkout_data={"authorization_url": str(session["url"])},
            amount=Decimal(payment.amount),
            currency="BRL",
        )

    def get_order(self, order_id: str):
        if not str(order_id).startswith("cs_"):
            raise PaymentProviderError("Invalid Stripe Checkout session reference.")
        session = self._call(self.client.v1.checkout.sessions.retrieve, order_id)
        if session.get("id") != order_id or session.get("mode") != "payment":
            raise PaymentProviderError("Stripe returned a mismatched checkout session.")
        currency = str(session.get("currency") or "").upper()
        paid = session.get("payment_status") == "paid"
        state = str(session.get("status") or "")
        status = (
            "paid" if paid
            else "cancelled" if state == "expired"
            else "pending"
        )
        total = session.get("amount_total")
        return ProviderResult(
            order_id=str(session["id"]),
            payment_id=str(session.get("payment_intent") or ""),
            status=status,
            status_detail=f"checkout:{state}",
            checkout_data={"authorization_url": session.get("url") or ""},
            amount=Decimal(total) / 100 if total is not None else None,
            currency=currency,
        )
