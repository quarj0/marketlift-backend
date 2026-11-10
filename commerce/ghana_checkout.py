"""GHS buyer checkout and Paystack transaction/refund reconciliation."""
from __future__ import annotations

import logging
from datetime import timedelta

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

logger = logging.getLogger(__name__)


# A Paystack initialize request times out at 18 seconds. Give an in-flight
# request time to finish before a second worker checks the same reference.
GHANA_INITIALIZATION_LEASE = timedelta(seconds=45)


def _mark_ghana_initialization_uncertain(payment_id) -> None:
    with transaction.atomic():
        CommercePayment.objects.filter(
            pk=payment_id,
            status=CommercePayment.Status.PENDING,
            provider_status="initializing",
            provider_order_id="",
        ).update(provider_status="initialization_uncertain", updated_at=timezone.now())


def _verified_ghana_replay(*, client, order: Order, payment: CommercePayment):
    """Check an ambiguous provider attempt before reusing its reference.

    Never issue a second initialize request if Paystack knows the reference.
    The verify API does not promise to return a hosted checkout URL.
    """
    try:
        remote = client.verify_checkout(order.reference)
    except CommerceProviderError as exc:
        # A definite 404 means this integration has no such transaction.
        # A transport failure, 429 or 5xx is still ambiguous and must not
        # trigger a new initialization attempt.
        if exc.status_code == 404 and not exc.retryable:
            return "not_found"
        raise

    if (
        str(remote.get("reference") or "") != order.reference
        or str(remote.get("currency") or "").upper() != "GHS"
        or int(remote.get("amount") or 0) != payment.amount_cents
        or str((remote.get("customer") or {}).get("email") or "").casefold()
        != order.buyer.email.casefold()
    ):
        raise CommerceProviderError(
            "The prior Paystack transaction could not be verified.", retryable=False
        )

    status = str(remote.get("status") or "").lower()
    if status in {"success", "failed", "abandoned", "reversed"}:
        # Reconciliation verifies the payment again before changing the order
        # or stock, and never approves a payment from the browser redirect.
        reconcile_ghana_charge(order.reference)
        return "reconciled"

    # A hosted checkout was created but its URL was lost in a timeout. A new
    # reference could double-reserve inventory; await provider resolution.
    return "provider_pending"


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
        if (
            previous.status != CommercePayment.Status.PENDING
            or (previous.provider_order_id and (previous.checkout_data or {}).get("checkout_url"))
        ):
            return previous.order, previous

    order, payment = _create_or_get_local_checkout(
        buyer=buyer, listing_id=listing_id, quantity=quantity,
        fulfillment_method=fulfillment_method,
        normalized_address=normalized, payment_method=payment_method, scoped_key=key,
    )
    if order.currency != "GHS" or payment.provider != "paystack":
        raise ValidationError("Checkout market and payment provider do not match.")
    if (
        payment.status != CommercePayment.Status.PENDING
        or (payment.provider_order_id and (payment.checkout_data or {}).get("checkout_url"))
    ):
        return order, payment

    # Claim the pending checkout before any network call. This protects the
    # same idempotency key from concurrent HTTP requests without holding a DB
    # transaction open during the external Paystack request.
    with transaction.atomic():
        locked = (
            CommercePayment.objects.select_for_update()
            .select_related("order")
            .get(pk=payment.pk)
        )
        if (
            locked.status != CommercePayment.Status.PENDING
            or (locked.provider_order_id and (locked.checkout_data or {}).get("checkout_url"))
        ):
            return locked.order, locked
        last_attempt = locked.updated_at
        now = timezone.now()
        elapsed = now - last_attempt
        if locked.provider_status == "initializing" and elapsed < GHANA_INITIALIZATION_LEASE:
            raise CommerceProviderError(
                "Checkout initialization is still in progress. Retry shortly.", retryable=True
            )
        must_reconcile = bool(
            previous or locked.provider_status in {"initializing", "initialization_uncertain"}
            or locked.provider_order_id
        )
        locked.provider_status = "initializing"
        locked.save(update_fields=("provider_status", "updated_at"))
        order = locked.order
        payment = locked

    client = GhanaPaystackClient()
    if must_reconcile:
        try:
            outcome = _verified_ghana_replay(client=client, order=order, payment=payment)
        except CommerceProviderError:
            _mark_ghana_initialization_uncertain(payment.pk)
            raise
        if outcome == "reconciled":
            return Order.objects.get(pk=order.pk), CommercePayment.objects.get(pk=payment.pk)
        if outcome == "provider_pending" or elapsed < GHANA_INITIALIZATION_LEASE:
            _mark_ghana_initialization_uncertain(payment.pk)
            raise CommerceProviderError(
                "Existing Paystack checkout needs verification before a retry.",
                retryable=True,
            )

    frontend = settings.MARKETLIFT_FRONTEND_URL.rstrip("/")
    try:
        started = client.initialize_checkout(
            reference=order.reference, email=buyer.email, amount_cents=order.total_cents,
            channel=payment_method, order_id=str(order.pk),
            callback_url=f"{frontend}/account/orders?payment=return",
        )
    except CommerceProviderError as exc:
        if exc.retryable or must_reconcile:
            # A duplicate-reference rejection after an ambiguous request is
            # not proof of a failed payment. Reconcile rather than cancel stock.
            _mark_ghana_initialization_uncertain(payment.pk)
            if not exc.retryable:
                raise CommerceProviderError(
                    "The prior Paystack checkout requires verification.", retryable=True
                ) from exc
            raise
        return _finalize_definitive_provider_error(payment_id=payment.pk, exc=exc)

    url = str(started.get("authorization_url") or "")
    if (
        not url.startswith("https://checkout.paystack.com/")
        or str(started.get("reference") or "") != order.reference
    ):
        _mark_ghana_initialization_uncertain(payment.pk)
        raise CommerceProviderError("Paystack checkout authorization was not confirmed.")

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
            from .checkout_reconciliation import close_unpaid_checkout
            close_unpaid_checkout(
                payment_id=locked.pk, status=status, expired=status == "abandoned",
            )
        return status


def _submit_ghana_refund_after_commit(
    *, order_id, payment_id, transaction_id: str, amount_cents: int, reason: str
) -> None:
    """Submit only after the outermost transaction commits the refund hold.

    If Paystack times out after accepting the refund, do not retry blindly:
    keep the settlement blocked for webhook reconciliation or manual review.
    """
    try:
        row = GhanaPaystackClient().request_refund(
            transaction=transaction_id,
            amount_cents=amount_cents,
            reason=reason or "Marketlift buyer protection",
        )
        refund_id = str(row.get("id") or "").strip()
        if not refund_id:
            raise CommerceProviderError(
                "Paystack did not return a refund reference.", retryable=True
            )
    except Exception as exc:
        # The order/settlement hold has already committed. Never undo it on an
        # uncertain provider response, and do not log provider payloads or PII.
        logger.warning(
            "ghana_refund_submission_needs_review order_id=%s error_type=%s",
            order_id, type(exc).__name__,
        )
        with transaction.atomic():
            locked_order = Order.objects.select_for_update().get(pk=order_id)
            locked_payment = CommercePayment.objects.select_for_update().get(
                pk=payment_id
            )
            if (
                locked_order.status == Order.Status.REFUND_PENDING
                and locked_payment.status == CommercePayment.Status.APPROVED
            ):
                locked_payment.provider_status = "refund_review_required"
                locked_payment.save(update_fields=("provider_status", "updated_at"))
        return

    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order_id)
        locked_payment = CommercePayment.objects.select_for_update().get(pk=payment_id)
        # A fast, verified webhook may already have finalized the refund.
        if (
            locked_order.status != Order.Status.REFUND_PENDING
            or locked_payment.status != CommercePayment.Status.APPROVED
        ):
            return
        data = dict(locked_payment.checkout_data or {})
        data["refund_id"] = refund_id
        locked_payment.checkout_data = data
        locked_payment.provider_status = "refund_pending"
        locked_payment.save(
            update_fields=("checkout_data", "provider_status", "updated_at")
        )


def request_ghana_refund(*, order: Order, reason: str) -> Order:
    """Commit a durable hold before initiating a non-idempotent Paystack refund.

    This is safe even when called inside the administrator mutation's outer
    atomic block. Multiple requests for a pending order register only one
    provider submission. An ambiguous outcome requires reconciliation.
    """
    with transaction.atomic():
        locked = Order.objects.select_for_update().get(pk=order.pk)
        if locked.status == Order.Status.REFUND_PENDING:
            return locked
        if locked.currency != "GHS" or locked.status == Order.Status.REFUNDED:
            raise ValidationError("No refundable Ghana order exists.")

        payment = (
            locked.payments.select_for_update()
            .filter(
                provider="paystack", status=CommercePayment.Status.APPROVED
            )
            .order_by("-created_at")
            .first()
        )
        if not payment or not payment.provider_charge_id:
            raise ValidationError("No refundable Ghana payment exists.")

        settlement = Settlement.objects.select_for_update().get(order=locked)
        if settlement.status in {
            Settlement.Status.PAID, Settlement.Status.PAYOUT_REQUESTED
        }:
            raise ValidationError(
                "Payout has begun. Contact support for financial recovery."
            )

        locked.status = Order.Status.REFUND_PENDING
        locked.save(update_fields=("status", "updated_at"))
        settlement.status = Settlement.Status.BLOCKED
        settlement.release_after = None
        settlement.save(
            update_fields=("status", "release_after", "updated_at")
        )
        payment.provider_status = "refund_submission_pending"
        payment.save(update_fields=("provider_status", "updated_at"))

        # Django executes this after the *outermost* transaction commits.
        # Do not contact Paystack while an admin mutation can still roll back
        # the refund intent and allow seller payouts.
        transaction.on_commit(
            lambda oid=locked.pk, pid=payment.pk, tid=payment.provider_charge_id,
            amount=locked.total_cents, note=(reason or "")[:200]:
            _submit_ghana_refund_after_commit(
                order_id=oid, payment_id=pid, transaction_id=tid,
                amount_cents=amount, reason=note,
            )
        )
        return locked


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
