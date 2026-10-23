"""Verified Stripe Checkout webhooks for one-time seller plan/promotion billing.

This endpoint is intentionally isolated from the Stripe Connect buyer-commerce
snapshot and Accounts v2 thin event destinations.
"""
from __future__ import annotations

from decimal import Decimal

import stripe
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from notifications.services import create_admin_notifications
from payments.models import Payment
from payments.providers.base import PaymentProviderError, ProviderResult
from payments.providers.stripe_billing import StripeBillingProvider
from payments.services import sync_payment_from_provider


SESSION_EVENTS = {
    "checkout.session.completed",
    "checkout.session.async_payment_succeeded",
    "checkout.session.async_payment_failed",
    "checkout.session.expired",
}


@csrf_exempt
def stripe_billing_webhook(request):
    if request.method != "POST":
        return JsonResponse({"detail": "Method not allowed."}, status=405)
    if not getattr(settings, "MARKETLIFT_PAYMENTS_ENABLED", False):
        return JsonResponse({"detail": "Seller billing is disabled."}, status=503)
    secret = str(getattr(settings, "STRIPE_BILLING_WEBHOOK_SECRET", "") or "")
    if not secret:
        return JsonResponse({"detail": "Stripe seller billing webhook is not configured."}, status=503)

    signature = request.headers.get("Stripe-Signature", "")
    try:
        event = stripe.Webhook.construct_event(
            request.body,
            signature,
            secret,
            tolerance=getattr(settings, "STRIPE_WEBHOOK_TOLERANCE_SECONDS", 300),
        )
    except (ValueError, stripe.SignatureVerificationError):
        return JsonResponse({"detail": "Invalid Stripe signature or payload."}, status=400)

    event_type = str(event.get("type") or "")
    if event_type not in SESSION_EVENTS and event_type != "charge.refunded":
        return JsonResponse({"received": True, "ignored": True})
    data = (event.get("data") or {}).get("object") or {}

    try:
        with transaction.atomic():
            if event_type == "charge.refunded":
                return _handle_refund(data)
            return _handle_session(data)
    except PaymentProviderError:
        # Stripe should retry temporary API failures; never acknowledge a
        # paid event that could not be independently verified with Stripe.
        return JsonResponse({"detail": "Stripe billing verification unavailable."}, status=503)
    except ValidationError:
        return JsonResponse({"detail": "Stripe billing payment data mismatch."}, status=409)


def _handle_session(data):
    session_id = str(data.get("id") or "")
    metadata = data.get("metadata") or {}
    ref = str(data.get("client_reference_id") or "")
    local_id = str(metadata.get("marketlift_billing_payment_id") or "")
    local_reference = str(metadata.get("marketlift_billing_reference") or "")
    if not session_id.startswith("cs_") or not local_id or not ref or not local_reference:
        return JsonResponse({"received": True, "ignored": True})

    payment = (
        Payment.objects.select_for_update()
        .filter(provider="stripe", provider_order_id=session_id)
        .first()
    )
    if not payment:
        return JsonResponse({"received": True, "ignored": True})
    if str(payment.id) != local_id or payment.reference != ref or ref != local_reference:
        return JsonResponse({"detail": "Stripe billing reference mismatch."}, status=400)

    # NEVER mark paid solely because a signed Checkout event says "complete".
    # Fetch the session from Stripe and compare the paid amount and currency
    # in sync_payment_from_provider before activating the plan or promotion.
    result = StripeBillingProvider().get_order(session_id)
    if result.order_id != session_id or result.status == "paid" and (
        result.amount is None or result.currency != payment.currency
    ):
        return JsonResponse({"detail": "Stripe billing verification mismatch."}, status=400)
    sync_payment_from_provider(payment=payment, result=result)
    return JsonResponse({"received": True})


def _handle_refund(data):
    charge_amount = data.get("amount")
    refunded_amount = data.get("amount_refunded")
    currency = str(data.get("currency") or "").upper()
    payment_intent = str(data.get("payment_intent") or "")
    # Only full refunds alter this payment status. Partial refunds require
    # an explicit finance decision on revoking seller entitlements.
    if not payment_intent or charge_amount is None or refunded_amount is None:
        return JsonResponse({"received": True, "ignored": True})
    if int(refunded_amount) != int(charge_amount):
        return JsonResponse({"received": True, "partial": True})

    payment = (
        Payment.objects.select_for_update()
        .filter(provider="stripe", provider_payment_id=payment_intent)
        .first()
    )
    if not payment:
        return JsonResponse({"received": True, "ignored": True})
    expected_subunits = int(Decimal(payment.amount) * 100)
    if payment.currency != currency or expected_subunits != int(charge_amount):
        return JsonResponse({"detail": "Stripe refund amount mismatch."}, status=400)
    if payment.status != Payment.Status.PAID:
        return JsonResponse({"received": True, "ignored": True})
    sync_payment_from_provider(
        payment=payment,
        result=ProviderResult(
            order_id=payment.provider_order_id,
            payment_id=payment_intent,
            status="refunded",
            amount=payment.amount,
            currency=payment.currency,
        ),
    )
    create_admin_notifications(
        notification_type="payment",
        title="Stripe seller billing refund requires review",
        body=f"Payment {payment.reference} refunded: review active plan/promotion entitlement.",
        href="/payments",
        data={"paymentId": str(payment.id), "reference": payment.reference},
        preference="admin_payment_failure_alerts",
    )
    return JsonResponse({"received": True})
