"""Reconcile *marketplace* checkout sessions without trusting browser redirects.

Missing webhooks must not leave paid/expired Stripe sessions permanently pending.
Provider uncertainty never cancels an order: we only make terminal transitions
after a provider-confirmed outcome. The scheduled job is deliberately bounded.
"""
from __future__ import annotations

from datetime import timedelta
import logging

from django.db import transaction
from django.utils import timezone

from .checkout_reliability import _restore_reserved_stock
from .models import CommercePayment, Order, Settlement
from .providers.base import CommerceProviderError

logger = logging.getLogger(__name__)


@transaction.atomic
def close_unpaid_checkout(*, payment_id, status: str, expired: bool = False) -> bool:
    """End a provider-confirmed failed/expired checkout and restore stock once."""
    payment = CommercePayment.objects.select_for_update().get(pk=payment_id)
    order = Order.objects.select_for_update().get(pk=payment.order_id)
    if (
        payment.status != CommercePayment.Status.PENDING
        or order.status != Order.Status.PENDING_PAYMENT
    ):
        return False
    _restore_reserved_stock(order=order)
    payment.status = (
        CommercePayment.Status.CANCELLED if expired
        else CommercePayment.Status.FAILED
    )
    payment.provider_status = status[:80]
    # Do not show a stale payment link or Pix payload after terminal failure.
    payment.checkout_data = {
        key: value for key, value in (payment.checkout_data or {}).items()
        if key not in {"checkout_url", "qr_code", "qr_code_url"}
    }
    payment.save(update_fields=(
        "status", "provider_status", "checkout_data", "updated_at",
    ))
    order.status = Order.Status.CANCELLED
    order.cancelled_at = timezone.now()
    order.save(update_fields=("status", "cancelled_at", "updated_at"))
    Settlement.objects.select_for_update().filter(
        order=order, status=Settlement.Status.PENDING
    ).update(status=Settlement.Status.BLOCKED, updated_at=timezone.now())
    return True


def reconcile_stripe_checkout(payment: CommercePayment) -> str:
    """Trust a verified Stripe Checkout Session, not the redirect or its age."""
    from .providers.stripe import StripeCommerceProvider
    from .services import approve_commerce_payment

    if not payment.provider_order_id:
        return "needs_provider_session"
    provider = StripeCommerceProvider()
    session = provider.get_checkout_session(payment.provider_order_id)
    order = payment.order
    metadata = session.get("metadata") or {}
    if not isinstance(metadata, dict):
        metadata = {}
    reference = str(session.get("client_reference_id") or "")
    session_order_id = str(metadata.get("marketlift_order_id") or "")
    try:
        amount = int(session.get("amount_total"))
    except (TypeError, ValueError):
        amount = -1
    currency = str(session.get("currency") or "").upper()
    if (
        str(session.get("id") or "") != payment.provider_order_id
        or reference != order.reference
        or session_order_id != str(order.id)
        or amount != order.total_cents
        or currency != order.currency
    ):
        raise CommerceProviderError(
            "Stripe checkout verification does not match the original order.",
            retryable=False,
        )
    checkout_email = (
        (session.get("customer_details") or {}).get("email")
        or session.get("customer_email")
    )
    if checkout_email and str(checkout_email).casefold() != order.buyer.email.casefold():
        raise CommerceProviderError(
            "Stripe checkout buyer does not match this order.", retryable=False
        )

    status = str(session.get("status") or "").lower()
    payment_status = str(session.get("payment_status") or "").lower()
    if status == "complete" and payment_status == "paid":
        intent = session.get("payment_intent")
        intent_id = (
            str(intent.get("id") or "")
            if isinstance(intent, dict)
            else str(intent or "")
        )
        if not intent_id.startswith("pi_"):
            return "needs_payment_intent"

        # A paid Checkout Session may arrive without any charge webhook.
        # Do not approve it until we have a real refundable charge reference.
        intent_data = provider.get_payment_intent(intent_id)
        try:
            received = int(intent_data.get("amount_received"))
        except (TypeError, ValueError, AttributeError):
            received = -1
        if (
            not isinstance(intent_data, dict)
            or str(intent_data.get("id") or "") != intent_id
            or str(intent_data.get("status") or "").lower() != "succeeded"
            or str(intent_data.get("currency") or "").upper() != order.currency
            or received != order.total_cents
        ):
            raise CommerceProviderError(
                "Stripe PaymentIntent verification does not match this order.",
                retryable=False,
            )
        charge = intent_data.get("latest_charge")
        charge_id = (
            str(charge.get("id") or "")
            if isinstance(charge, dict)
            else str(charge or "")
        )
        if not charge_id.startswith("ch_"):
            # The charge may not have propagated to the read endpoint yet.
            # Leave checkout pending so a future reconciliation can retry.
            return "needs_charge_reference"

        with transaction.atomic():
            locked = CommercePayment.objects.select_for_update().get(pk=payment.pk)
            current_order = Order.objects.select_for_update().get(pk=locked.order_id)
            if locked.status == CommercePayment.Status.APPROVED:
                return "approved"
            if (
                locked.status != CommercePayment.Status.PENDING
                or current_order.status != Order.Status.PENDING_PAYMENT
            ):
                return "already_final"
            locked.provider_transaction_id = intent_id
            locked.provider_charge_id = charge_id
            locked.provider_status = "paid"
            locked.save(update_fields=(
                "provider_transaction_id", "provider_charge_id",
                "provider_status", "updated_at",
            ))
            approve_commerce_payment(locked)
        return "approved"
    if status == "expired" and payment_status != "paid":
        close_unpaid_checkout(
            payment_id=payment.pk, status="stripe_session_expired", expired=True,
        )
        return "expired"
    # Async Pix and open sessions can still settle. Never infer failure from age.
    return status or payment_status or "unconfirmed"


def reconcile_pending_checkout(order_id) -> str:
    payment = CommercePayment.objects.select_related(
        "order", "order__buyer"
    ).filter(order_id=order_id).order_by("-created_at").first()
    if not payment:
        return "missing_payment"
    if payment.status != CommercePayment.Status.PENDING:
        return payment.status
    if payment.order.status != Order.Status.PENDING_PAYMENT:
        return payment.order.status
    if payment.provider == "stripe":
        return reconcile_stripe_checkout(payment)
    if payment.provider == "paystack":
        from .ghana_checkout import reconcile_ghana_charge
        return reconcile_ghana_charge(payment.order.reference)
    return "unsupported_provider"


@transaction.atomic
def repair_terminal_payment_order(*, payment_id) -> bool:
    """Repair historical failed-payment orders without restoring stock twice.

    The legacy Stripe webhook restored inventory but left the order pending.
    Since its old stock transition may already have run, do not mutate stock
    again in this migration-free cleanup path.
    """
    payment = CommercePayment.objects.select_for_update().get(pk=payment_id)
    order = Order.objects.select_for_update().get(pk=payment.order_id)
    if (
        payment.status not in {
            CommercePayment.Status.FAILED,
            CommercePayment.Status.CANCELLED,
        }
        or order.status != Order.Status.PENDING_PAYMENT
    ):
        return False
    order.status = Order.Status.CANCELLED
    order.cancelled_at = timezone.now()
    order.save(update_fields=("status", "cancelled_at", "updated_at"))
    Settlement.objects.select_for_update().filter(
        order=order, status=Settlement.Status.PENDING,
    ).update(status=Settlement.Status.BLOCKED, updated_at=timezone.now())
    payment.checkout_data = {
        key: value for key, value in (payment.checkout_data or {}).items()
        if key not in {"checkout_url", "qr_code", "qr_code_url"}
    }
    payment.save(update_fields=("checkout_data", "updated_at"))
    return True


def reconcile_stale_checkouts(*, limit: int = 40) -> dict:
    """Run from Celery beat; also picks up pre-deployment stuck Stripe orders."""
    pending = list(
        CommercePayment.objects.filter(
            status=CommercePayment.Status.PENDING,
            order__status=Order.Status.PENDING_PAYMENT,
            created_at__lt=timezone.now() - timedelta(minutes=2),
            provider__in=("stripe", "paystack"),
        ).order_by("updated_at", "created_at").values_list("order_id", flat=True)[:limit]
    )
    counts = {"checked": 0, "changed": 0, "uncertain": 0, "legacy_repaired": 0}
    legacy = list(
        CommercePayment.objects.filter(
            status__in=(
                CommercePayment.Status.FAILED, CommercePayment.Status.CANCELLED,
            ),
            order__status=Order.Status.PENDING_PAYMENT,
            provider__in=("stripe", "paystack"),
        ).order_by("created_at").values_list("pk", flat=True)[:limit]
    )
    for payment_id in legacy:
        try:
            if repair_terminal_payment_order(payment_id=payment_id):
                counts["legacy_repaired"] += 1
        except Exception:
            counts["uncertain"] += 1
    for order_id in pending:
        try:
            before = Order.objects.filter(pk=order_id).values_list(
                "status", flat=True
            ).first()
            result = reconcile_pending_checkout(order_id)
            counts["checked"] += 1
            after = Order.objects.filter(pk=order_id).values_list(
                "status", flat=True
            ).first()
            if before != after:
                counts["changed"] += 1
            elif result in {
                "needs_provider_session", "needs_payment_intent",
                "needs_charge_reference", "unconfirmed",
            }:
                counts["uncertain"] += 1
        except Exception as exc:
            # Keep PII and provider payloads out of logs. Error class and
            # order UUID are sufficient for operational investigation.
            logger.warning(
                "checkout_reconciliation_unavailable order_id=%s error=%s",
                order_id, type(exc).__name__,
            )
            counts["uncertain"] += 1
        finally:
            # Rotate every attempted pending checkout, including failures.
            # Otherwise persistent upstream errors at the front of the
            # bounded sweep starve newer paid orders indefinitely.
            CommercePayment.objects.filter(
                order_id=order_id, status=CommercePayment.Status.PENDING,
            ).update(updated_at=timezone.now())
    return counts
