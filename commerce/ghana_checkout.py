"""GHS buyer checkout and Paystack transaction/refund reconciliation."""
from __future__ import annotations

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction, models
from django.utils import timezone

from .checkout_reliability import _create_or_get_local_checkout, _finalize_definitive_provider_error
from .flags import require_country_commerce_ready
from .models import CommercePayment, Order, Settlement
from .providers.base import CommerceProviderError
from .providers.paystack import GhanaPaystackClient
from .services import (
    _normalize_shipping_address, _scoped_checkout_idempotency_key,
    _validate_checkout_replay, approve_commerce_payment, finalize_order_refund,
)


def create_ghana_checkout(
    *, buyer, listing_id, quantity, fulfillment_method, shipping_address,
    payment_method, customer_document="", customer_phone="", card_id=None,
    idempotency_key,
):
    require_country_commerce_ready("GH")
    if payment_method not in {
        CommercePayment.Method.CARD, CommercePayment.Method.MOBILE_MONEY,
    }:
        raise ValidationError("Ghana checkout supports card and Mobile Money.")
    if quantity < 1:
        raise ValidationError("Quantity must be at least one.")
    normalized = _normalize_shipping_address(fulfillment_method, shipping_address)
    key = _scoped_checkout_idempotency_key(buyer_id=buyer.pk, raw_key=idempotency_key)
    previous = CommercePayment.objects.select_related("order").filter(idempotency_key=key).first()
    if previous:
        _validate_checkout_replay(
            previous=previous, buyer=buyer, listing_id=listing_id, quantity=quantity,
            fulfillment_method=fulfillment_method, payment_method=payment_method,
            shipping_address=normalized,
        )
        if previous.provider != "paystack":
            raise ValidationError("Checkout key belongs to another payment provider.")
        return previous.order, previous

    order, payment = _create_or_get_local_checkout(
        buyer=buyer, listing_id=listing_id, quantity=quantity,
        fulfillment_method=fulfillment_method,
        normalized_address=normalized, payment_method=payment_method, scoped_key=key,
    )
    if order.currency != "GHS" or payment.provider != "paystack":
        raise ValidationError("Checkout market and payment provider do not match.")
    if payment.provider_order_id or payment.status != CommercePayment.Status.PENDING:
        return order, payment

    frontend = settings.MARKETLIFT_FRONTEND_URL.rstrip("/")
    try:
        started = GhanaPaystackClient().initialize_checkout(
            reference=order.reference, email=buyer.email, amount_cents=order.total_cents,
            channel=payment_method, order_id=str(order.pk),
            callback_url=f"{frontend}/account/orders?payment=return",
        )
    except CommerceProviderError as exc:
        if exc.retryable:
            raise  # Keep reserved stock and same reference for safe replay.
        return _finalize_definitive_provider_error(payment_id=payment.pk, exc=exc)
    url = str(started.get("authorization_url") or "")
    if not url.startswith("https://checkout.paystack.com/"):
        raise CommerceProviderError("Paystack checkout authorization was not confirmed.")
    if str(started.get("reference") or "") != order.reference:
        raise CommerceProviderError("Paystack checkout reference mismatch.")

    with transaction.atomic():
        locked = CommercePayment.objects.select_for_update().get(pk=payment.pk)
        if locked.status == CommercePayment.Status.PENDING:
            locked.provider_order_id = order.reference
            locked.provider_status = "pending"
            locked.checkout_data = {"checkout_url": url, "reference": order.reference}
            locked.save(update_fields=(
                "provider_order_id", "provider_status", "checkout_data", "updated_at",
            ))
        return order, locked


def reconcile_ghana_charge(reference: str) -> str:
    payment = CommercePayment.objects.filter(
        provider="paystack", order__currency="GHS",
        order__reference=reference,
    ).select_related("order", "order__buyer").first()
    if payment is None:
        return "not_marketplace"
    data = GhanaPaystackClient().verify_checkout(reference)
    if (
        str(data.get("reference") or "") != payment.order.reference
        or str(data.get("currency") or "").upper() != "GHS"
        or int(data.get("amount") or 0) != payment.amount_cents
        or str((data.get("customer") or {}).get("email") or "").casefold() != payment.order.buyer.email.casefold()
    ):
        raise CommerceProviderError("Payment verification did not match the order.", retryable=False)

    status = str(data.get("status") or "").lower()
    with transaction.atomic():
        locked = CommercePayment.objects.select_for_update().get(pk=payment.pk)
        if locked.status in {
            CommercePayment.Status.APPROVED,
            CommercePayment.Status.REFUNDED,
            CommercePayment.Status.CHARGEBACK,
        }:
            return locked.status
        if status == "success":
            # Never trust the callback URL; only the server-side verify endpoint.
            locked.provider_transaction_id = str(data.get("id") or "")
            locked.provider_charge_id = str(data.get("id") or "")
            locked.provider_status = "success"
            locked.save(update_fields=(
                "provider_transaction_id", "provider_charge_id",
                "provider_status", "updated_at",
            ))
            approve_commerce_payment(locked)
            return "approved"
        if status in {"failed", "abandoned", "reversed"}:
            from .checkout_reliability import _restore_reserved_stock
            order = Order.objects.select_for_update().get(pk=locked.order_id)
            if order.status == Order.Status.PENDING_PAYMENT:
                _restore_reserved_stock(order=order)
                order.status = Order.Status.CANCELLED
                order.cancelled_at = timezone.now()
                order.save(update_fields=("status", "cancelled_at", "updated_at"))
            locked.status = CommercePayment.Status.FAILED
            locked.provider_status = status
            locked.save(update_fields=("status", "provider_status", "updated_at"))
        return status


def request_ghana_refund(*, order: Order, reason: str) -> Order:
    # Customer refunds remain possible even after emergency checkout shutdown.
    # Authorization and payout-state checks below remain enforced.
    payment = order.payments.filter(
        provider="paystack", status=CommercePayment.Status.APPROVED,
    ).order_by("-created_at").first()
    if not payment or not payment.provider_charge_id:
        raise ValidationError("No refundable Ghana payment exists.")
    settlement = Settlement.objects.get(order=order)
    if settlement.status in {Settlement.Status.PAID, Settlement.Status.PAYOUT_REQUESTED}:
        raise ValidationError("Payout has begun. Contact support for financial recovery.")
    if order.status == Order.Status.REFUND_PENDING:
        return order

    # Mark funds held before calling Paystack so a concurrent payout cannot run.
    with transaction.atomic():
        locked = Order.objects.select_for_update().get(pk=order.pk)
        reserved = Settlement.objects.select_for_update().get(order=locked)
        if reserved.status in {Settlement.Status.PAID, Settlement.Status.PAYOUT_REQUESTED}:
            raise ValidationError("Seller payout is already in progress.")
        locked.status = Order.Status.REFUND_PENDING
        locked.save(update_fields=("status", "updated_at"))
        reserved.status = Settlement.Status.BLOCKED
        reserved.release_after = None
        reserved.save(update_fields=("status", "release_after", "updated_at"))
    try:
        row = GhanaPaystackClient().request_refund(
            transaction=payment.provider_charge_id, amount_cents=order.total_cents,
            reason=reason or "Marketlift buyer protection",
        )
    except CommerceProviderError:
        # Fail closed: an uncertain refund must be resolved by Paystack/webhook,
        # never auto-release the seller settlement.
        raise
    data = dict(payment.checkout_data or {})
    data["refund_id"] = str(row.get("id") or "")
    payment.checkout_data = data
    payment.provider_status = "refund_pending"
    payment.save(update_fields=("checkout_data", "provider_status", "updated_at"))
    return order


def reconcile_ghana_refund(*, data: dict, event: str) -> bool:
    raw_transaction = data.get("transaction")
    transaction_id = str(raw_transaction.get("id") if isinstance(raw_transaction, dict) else raw_transaction or "")
    reference = str(data.get("transaction_reference") or "")
    if not transaction_id and not reference:
        return False
    payment_filter = models.Q(provider_charge_id=transaction_id) if transaction_id else models.Q(pk__isnull=True)
    if reference:
        payment_filter |= models.Q(order__reference=reference)
    payment = CommercePayment.objects.filter(
        provider="paystack", order__currency="GHS",
    ).filter(payment_filter).first()
    if not payment:
        return False
    if data.get("id") is not None:
        saved_refund = str((payment.checkout_data or {}).get("refund_id") or "")
        if saved_refund and str(data.get("id")) != saved_refund:
            return False
    with transaction.atomic():
        locked = CommercePayment.objects.select_for_update().get(pk=payment.pk)
        order = Order.objects.select_for_update().get(pk=locked.order_id)
        if order.status != Order.Status.REFUND_PENDING:
            return False
        if event == "refund.processed":
            if str(data.get("currency") or "GHS") != "GHS":
                return False
            if int(data.get("amount") or 0) != order.total_cents:
                return False
            finalize_order_refund(payment=locked, reason="Paystack confirmed refund")
            from .models import Dispute
            Dispute.objects.filter(order=order, status=Dispute.Status.OPEN).update(
                status=Dispute.Status.RESOLVED_BUYER,
                resolved_at=timezone.now(), updated_at=timezone.now(),
            )
        elif event == "refund.failed":
            # Never release held money automatically after a failed refund:
            # an administrator must review the financial status.
            locked.provider_status = "refund_failed"
            locked.save(update_fields=("provider_status", "updated_at"))
    return True
