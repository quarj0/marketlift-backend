"""Paystack Ghana buyer checkout, verified settlement and bank/MoMo withdrawals.

Never equate checkout redirects, recipient creation or an accepted transfer
request with a paid order or a completed seller payout.
"""
from __future__ import annotations

import hashlib
import re

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .checkout_reliability import (
    _create_or_get_local_checkout,
    _finalize_definitive_provider_error,
)
from .flags import require_ghana_commerce_ready
from .models import CommercePayment, LedgerEntry, Order, SellerPaymentAccount, Settlement
from .providers.paystack import PaystackCommerceProvider
from .providers.base import CommerceProviderError
from .services import (
    _normalize_shipping_address, _scoped_checkout_idempotency_key,
    _validate_checkout_replay, approve_commerce_payment, release_due_settlements,
)


def _provider():
    return PaystackCommerceProvider()


@transaction.atomic
def activate_seller_payments(*, seller, recipient_payload=None, payout_method="mobile_money"):
    require_ghana_commerce_ready()
    if seller.country_code != "GH":
        raise ValidationError("Ghana payout setup is for Ghanaian sellers only.")
    if not seller.payment_verified:
        raise ValidationError("Complete your Marketlift Tier 2 identity verification first.")
    if payout_method not in {"mobile_money", "bank_account"}:
        raise ValidationError("Choose Mobile Money or a Ghanaian bank account.")

    payload = dict(recipient_payload or {})
    provider = _provider()
    current = SellerPaymentAccount.objects.select_for_update().filter(seller=seller).first()
    if current and current.provider == "paystack" and current.provider_recipient_id:
        # Existing recipients are immutable here. Updates require a dedicated
        # replace-recipient operation that keeps withdrawal state consistent.
        if current.payout_method != payout_method:
            raise ValidationError("Contact support to change your payout destination.")
        return current

    result = provider.create_recipient(
        payload={
            "name": payload.get("name") or seller.user.full_name or seller.display_name,
            "payout_method": payout_method,
            "account_number": payload.get("account_number"),
            "bank_code": payload.get("bank_code"),
        },
        idempotency_key=f"ghana-paystack-recipient-{seller.pk}",
    )
    recipient_code = str(result.get("recipient_code") or "").strip()
    if not re.fullmatch(r"RCP_[A-Za-z0-9]+", recipient_code):
        raise CommerceProviderError("Paystack did not confirm a payout recipient.", retryable=True)
    if str(result.get("currency") or "GHS").upper() != "GHS":
        raise CommerceProviderError("Paystack returned a recipient in the wrong currency.", retryable=False)

    account = current or SellerPaymentAccount(seller=seller)
    account.provider = "paystack"
    account.provider_recipient_id = recipient_code
    account.status = (
        SellerPaymentAccount.Status.ACTIVE
        if result.get("active") is True
        else SellerPaymentAccount.Status.PENDING
    )
    account.payouts_enabled = result.get("active") is True
    account.payout_method = payout_method
    number = re.sub(r"\D", "", str(payload.get("account_number") or ""))
    account.payout_destination_masked = "••••" + number[-4:]
    account.kyc_url = ""
    # Store no full account number, Ghana Card PIN or raw Paystack response.
    account.metadata = {"recipient_type": result.get("type") or ""}
    account.save()
    return account


def sync_seller_payment_account(*, seller):
    account = SellerPaymentAccount.objects.filter(seller=seller).first()
    if not account or account.provider != "paystack" or not account.provider_recipient_id:
        return account
    result = _provider().get_recipient(account.provider_recipient_id)
    if str(result.get("recipient_code") or "") != account.provider_recipient_id:
        raise CommerceProviderError("The payout provider returned an unexpected recipient.")
    active = bool(result.get("active") is True and not result.get("is_deleted"))
    with transaction.atomic():
        account = SellerPaymentAccount.objects.select_for_update().get(pk=account.pk)
        account.payouts_enabled = active
        account.status = (
            SellerPaymentAccount.Status.ACTIVE if active
            else SellerPaymentAccount.Status.RESTRICTED
        )
        account.save(update_fields=("payouts_enabled", "status", "updated_at"))
    return account


def create_checkout_order(
    *, buyer, listing_id, quantity, fulfillment_method, shipping_address,
    payment_method, customer_document="", customer_phone="", card_id=None,
    idempotency_key,
):
    require_ghana_commerce_ready()
    if not buyer.email_verified_at:
        raise ValidationError("Verify your email before purchasing online.")
    if not getattr(buyer, "country_code", None) == "GH":
        raise ValidationError("Ghanaian checkout requires a Ghana marketplace account.")
    if payment_method not in {"card", "mobile_money"}:
        raise ValidationError("Choose card or Mobile Money.")
    if quantity < 1:
        raise ValidationError("Quantity must be at least one.")
    from listings.models import Listing
    if not Listing.objects.filter(pk=listing_id, seller__country_code="GH").exists():
        raise ValidationError("This listing is not in the Ghana market.")

    normalized = _normalize_shipping_address(fulfillment_method, shipping_address)
    scoped_key = _scoped_checkout_idempotency_key(
        buyer_id=buyer.pk, raw_key=idempotency_key,
    )
    previous = CommercePayment.objects.select_related("order").filter(
        idempotency_key=scoped_key,
    ).first()
    if previous:
        _validate_checkout_replay(
            previous=previous, buyer=buyer, listing_id=listing_id,
            quantity=quantity, fulfillment_method=fulfillment_method,
            payment_method=payment_method, shipping_address=normalized,
        )
        return previous.order, previous

    order, payment = _create_or_get_local_checkout(
        buyer=buyer, listing_id=listing_id, quantity=quantity,
        fulfillment_method=fulfillment_method, normalized_address=normalized,
        payment_method=payment_method, scoped_key=scoped_key,
        provider_code="paystack",
    )
    if (order.status != Order.Status.PENDING_PAYMENT
            or payment.status != CommercePayment.Status.PENDING
            or payment.provider_order_id):
        return order, payment

    frontend = settings.MARKETLIFT_FRONTEND_URL.rstrip("/")
    try:
        result = _provider().create_order(
            payload={
                "reference": order.reference,
                "order_id": str(order.pk),
                "amount_cents": order.total_cents,
                "payment_method": payment_method,
                "buyer_email": buyer.email,
                "callback_url": f"{frontend}/account/orders?payment=processing",
            },
            idempotency_key=scoped_key,
        )
    except CommerceProviderError as exc:
        if exc.retryable:
            raise
        return _finalize_definitive_provider_error(payment_id=payment.pk, exc=exc)

    checkout_url = str(result.get("checkout_url") or "").strip()
    if not checkout_url:
        raise CommerceProviderError("Paystack did not return a checkout link.")
    with transaction.atomic():
        payment = CommercePayment.objects.select_for_update().get(pk=payment.pk)
        payment.provider_order_id = order.reference
        payment.provider_status = "pending"
        payment.checkout_data = {
            "checkout_url": checkout_url,
            "access_code": str(result.get("access_code") or ""),
        }
        payment.save(update_fields=(
            "provider_order_id", "provider_status", "checkout_data", "updated_at",
        ))
    return order, payment


def reconcile_paid_checkout(reference):
    """Verify from Paystack, not the caller/webhook payload or redirect."""
    payment = CommercePayment.objects.select_related("order").filter(
        provider="paystack", order__reference=reference,
    ).order_by("-created_at").first()
    if not payment:
        return False
    status = _provider().verify_order(reference)
    if (
        str(status.get("reference") or "") != payment.order.reference
        or str(status.get("currency") or "").upper() != "GHS"
        or int(status.get("amount") or 0) != payment.amount_cents
    ):
        raise CommerceProviderError("Payment verification details do not match the order.")
    if str(status.get("status") or "").lower() != "success":
        return False
    with transaction.atomic():
        payment = CommercePayment.objects.select_for_update().get(pk=payment.pk)
        if payment.status == CommercePayment.Status.APPROVED:
            return True
        if payment.status != CommercePayment.Status.PENDING:
            return False
        payment.provider_charge_id = str(status.get("id") or "")
        payment.provider_transaction_id = payment.provider_charge_id
        payment.provider_status = "success"
        payment.save(update_fields=(
            "provider_charge_id", "provider_transaction_id",
            "provider_status", "updated_at",
        ))
        approve_commerce_payment(payment)
        return True


def _paystack_transfer_reference(key: str) -> str:
    return "ml_" + hashlib.sha256(key.encode()).hexdigest()[:40]


def withdraw_available_balance(*, seller):
    require_ghana_commerce_ready()
    if not getattr(settings, "MARKETLIFT_GH_TRANSFERS_ENABLED", False):
        raise ValidationError("Ghana withdrawals are not yet enabled.")
    if seller.country_code != "GH" or not seller.payment_verified:
        raise ValidationError("Complete Tier 2 verification to withdraw funds.")
    release_due_settlements(seller=seller)
    # Recheck the recipient's active status directly with Paystack.
    sync_seller_payment_account(seller=seller)

    with transaction.atomic():
        account = SellerPaymentAccount.objects.select_for_update().get(seller=seller)
        if (
            account.provider != "paystack"
            or not account.payouts_enabled
            or not account.provider_recipient_id
            or account.status != SellerPaymentAccount.Status.ACTIVE
        ):
            raise ValidationError("Your payout destination is not ready.")
        pending = list(
            Settlement.objects.select_for_update().filter(
                seller=seller,
                status=Settlement.Status.PAYOUT_REQUESTED,
                provider_transfer_id="",
            ).exclude(payout_idempotency_key="").order_by("created_at")
        )
        if pending:
            key = pending[0].payout_idempotency_key
            rows = [row for row in pending if row.payout_idempotency_key == key]
        else:
            rows = list(
                Settlement.objects.select_for_update().filter(
                    seller=seller, status=Settlement.Status.AVAILABLE
                ).order_by("created_at")
            )
            if not rows:
                raise ValidationError("There is no available balance to withdraw.")
            ids = ":".join(sorted(str(x.pk) for x in rows))
            key = "gh-payout:" + hashlib.sha256(
                f"{seller.pk}:{ids}".encode()
            ).hexdigest()[:40]
            for row in rows:
                row.status = Settlement.Status.PAYOUT_REQUESTED
                row.payout_requested_at = timezone.now()
                row.payout_idempotency_key = key
                row.save(update_fields=(
                    "status", "payout_requested_at",
                    "payout_idempotency_key", "updated_at",
                ))
        amount = sum(row.amount_cents for row in rows)
        recipient_id = account.provider_recipient_id

    provider = _provider()
    reference = _paystack_transfer_reference(key)
    try:
        # If a prior call timed out, look up the identical reference before retrying.
        # Paystack may not expose a transfer until it is created; a 404 is fine.
        if pending:
            try:
                response = provider.verify_transfer(reference)
            except CommerceProviderError as exc:
                if exc.status_code != 404:
                    raise
                response = provider.create_transfer(
                    recipient_id=recipient_id, amount_cents=amount,
                    idempotency_key=key,
                )
        else:
            response = provider.create_transfer(
                recipient_id=recipient_id, amount_cents=amount,
                idempotency_key=key,
            )
    except CommerceProviderError as exc:
        if not exc.retryable:
            from .review_fixes import _requeue_unsubmitted_payout_batch
            _requeue_unsubmitted_payout_batch(seller=seller)
        raise

    provider_ref = str(response.get("reference") or "")
    if provider_ref != reference:
        raise CommerceProviderError("Paystack returned a different transfer reference.")
    state = str(response.get("status") or "").lower()
    if state == "otp":
        # Do not treat OTP-required initiation as success.
        raise ValidationError(
            "Paystack requires an additional transfer authorization. Contact support."
        )
    if state not in {"pending", "processing", "success", "successfully"}:
        raise CommerceProviderError("Paystack has not accepted this transfer.")
    with transaction.atomic():
        for row in Settlement.objects.select_for_update().filter(
            seller=seller, payout_idempotency_key=key,
            status=Settlement.Status.PAYOUT_REQUESTED,
        ):
            row.provider_transfer_id = reference
            row.save(update_fields=("provider_transfer_id", "updated_at"))
    # Even if the API says 'success', only verified final transfer processing
    # or authenticated reconciliation may mark seller settlements as PAID.
    return {"transfer_id": reference, "amount_cents": amount, "status": "pending"}


def reconcile_transfer(reference, *, event_type=None):
    if not reference:
        return False
    with transaction.atomic():
        rows = list(
            Settlement.objects.select_for_update()
            .select_related("order")
            .filter(provider_transfer_id=reference, status=Settlement.Status.PAYOUT_REQUESTED)
        )
        if not rows:
            return False
        seller = rows[0].seller
        if seller.country_code != "GH":
            return False
        checked = _provider().verify_transfer(reference)
        if (
            str(checked.get("reference") or "") != reference
            or str(checked.get("currency") or "").upper() != "GHS"
            or int(checked.get("amount") or 0) != sum(row.amount_cents for row in rows)
        ):
            raise CommerceProviderError("Transfer verification does not match this payout.")
        status = str(checked.get("status") or "").lower()
        if status in {"failed", "reversed", "cancelled"}:
            from .review_fixes import requeue_failed_transfer
            requeue_failed_transfer(transfer_id=reference)
            return False
        if status not in {"success", "successful", "succeeded"}:
            return False
        now = timezone.now()
        for row in rows:
            row.status = Settlement.Status.PAID
            row.paid_at = now
            row.save(update_fields=("status", "paid_at", "updated_at"))
            LedgerEntry.objects.get_or_create(
                order=row.order,
                seller_id=row.seller_id,
                kind=LedgerEntry.Kind.SELLER_PAYOUT,
                provider_reference=reference,
                defaults={
                    "amount_cents": -row.amount_cents,
                    "currency": "GHS",
                    "metadata": {"provider": "paystack"},
                },
            )
        return True
