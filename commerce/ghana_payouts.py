"""Ghana Paystack seller payout onboarding and guarded settlement withdrawals."""
from __future__ import annotations

import hashlib
import uuid
import re
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .flags import require_country_commerce_ready
from .models import CommercePayment, LedgerEntry, Order, SellerPaymentAccount, Settlement
from .providers.base import CommerceProviderError
from .providers.paystack import GhanaPaystackClient
from .services import release_due_settlements


def _recipient_code(row: dict) -> str:
    return str(row.get("recipient_code") or "").strip()


def activate_ghana_seller(*, seller, recipient_payload: dict, payout_method: str):
    require_country_commerce_ready(seller.country_code)
    if seller.country_code != "GH" or not seller.payment_verified:
        raise ValidationError("Complete Ghana seller identity verification before setting up payouts.")
    if payout_method not in {"bank_account", "mobile_money"}:
        raise ValidationError("Choose a Ghana bank account or Mobile Money destination.")
    payload = recipient_payload or {}
    account_number = str(payload.get("account_number") or "").strip()
    bank_code = str(payload.get("bank_code") or "").strip()
    if not re.fullmatch(r"[0-9]{9,20}", account_number):
        raise ValidationError({"accountNumber": "Enter a valid account or Mobile Money number."})
    if not re.fullmatch(r"[A-Za-z0-9_-]{2,32}", bank_code):
        raise ValidationError({"bankCode": "Choose a valid bank or Mobile Money provider."})
    if Settlement.objects.filter(seller=seller, status__in=[
        Settlement.Status.AVAILABLE, Settlement.Status.PAYOUT_REQUESTED,
    ]).exists():
        raise ValidationError("Contact support to change payout details while funds are pending.")
    result = GhanaPaystackClient().create_recipient(
        name=(seller.user.full_name or seller.display_name or seller.user.email),
        account_number=account_number, bank_code=bank_code,
        payout_method=payout_method,
    )
    code = _recipient_code(result)
    if not code or str(result.get("currency") or "GHS") != "GHS":
        raise CommerceProviderError("Paystack did not confirm the Ghana transfer recipient.")
    # A created recipient is not automatically a usable transfer destination.
    # Provider activation must be confirmed before accepting buyer checkout.
    recipient_active = result.get("active") is True
    with transaction.atomic():
        account, _ = SellerPaymentAccount.objects.select_for_update().get_or_create(
            seller=seller, defaults={"provider": "paystack"}
        )
        account.provider = "paystack"
        account.provider_recipient_id = code
        account.payout_method = payout_method
        account.payout_destination_masked = f"{'MoMo' if payout_method == 'mobile_money' else 'Bank'} ••••{account_number[-4:]}"
        account.status = (
            SellerPaymentAccount.Status.ACTIVE if recipient_active
            else SellerPaymentAccount.Status.PENDING
        )
        account.payouts_enabled = recipient_active
        account.kyc_url = ""
        # Do not persist account number, bank code, account name or raw provider response.
        account.metadata = {"currency": "GHS", "type": "mobile_money" if payout_method == "mobile_money" else "ghipss"}
        account.save()
        return account


def refresh_ghana_seller(*, seller):
    account = SellerPaymentAccount.objects.filter(seller=seller).first()
    if not account:
        return None
    if account.provider != "paystack" or not account.provider_recipient_id:
        return account
    if not seller.payment_verified:
        account.status = SellerPaymentAccount.Status.RESTRICTED
        account.payouts_enabled = False
        account.save(update_fields=("status", "payouts_enabled", "updated_at"))
        return account
    result = GhanaPaystackClient().get_recipient(account.provider_recipient_id)
    eligible = (
        bool(result.get("active"))
        and str(result.get("currency") or "") == "GHS"
        and str(result.get("recipient_code") or "") == account.provider_recipient_id
        and not bool(result.get("is_deleted") or result.get("isDeleted"))
    )
    account.status = SellerPaymentAccount.Status.ACTIVE if eligible else SellerPaymentAccount.Status.RESTRICTED
    account.payouts_enabled = eligible
    account.save(update_fields=("status", "payouts_enabled", "updated_at"))
    return account


def _batch_reference(*, seller_id, settlements) -> str:
    # A new payout attempt gets a fresh provider reference, even if it
    # contains the same settlements after a confirmed transfer reversal.
    # Ambiguous retries reuse the previously persisted reference instead.
    ids = ":".join(sorted(str(row.pk) for row in settlements))
    attempt_id = uuid.uuid4().hex
    digest = hashlib.sha256(f"gh:{seller_id}:{ids}:{attempt_id}".encode()).hexdigest()[:36]
    return f"ml-gh-{digest}"


@transaction.atomic
def _finish_transfer(reference: str, *, successful: bool) -> int:
    rows = list(
        Settlement.objects.select_for_update().select_related("order", "seller")
        .filter(
            seller__country_code="GH",
            status=Settlement.Status.PAYOUT_REQUESTED,
            payout_idempotency_key=reference,
        )
    )
    # A previously successful transfer can later be reversed by Paystack.
    # Restore balances with an auditable reversal ledger entry, never leave
    # returned funds permanently displayed as paid.
    if not successful:
        reversed_rows = list(
            Settlement.objects.select_for_update().select_related("order", "seller")
            .filter(
                seller__country_code="GH",
                status=Settlement.Status.PAID,
                payout_idempotency_key=reference,
                provider_transfer_id=reference,
            )
        )
        for settlement in reversed_rows:
            LedgerEntry.objects.get_or_create(
                order=settlement.order,
                seller=settlement.seller,
                kind=LedgerEntry.Kind.SELLER_PAYOUT,
                provider_reference=f"reversal:{reference}",
                defaults={
                    "amount_cents": settlement.amount_cents,
                    "currency": settlement.order.currency,
                    "metadata": {"provider": "paystack", "reversal_of": reference},
                },
            )
            risky = settlement.order.status in {
                Order.Status.REFUNDED, Order.Status.REFUND_PENDING, Order.Status.DISPUTED
            }
            settlement.status = Settlement.Status.BLOCKED if risky else Settlement.Status.AVAILABLE
            settlement.paid_at = None
            settlement.payout_requested_at = None
            settlement.payout_idempotency_key = ""
            settlement.provider_transfer_id = ""
            settlement.save()
    completed = 0
    for row in rows:
        if successful:
            row.status = Settlement.Status.PAID
            row.paid_at = timezone.now()
            row.provider_transfer_id = reference
            LedgerEntry.objects.get_or_create(
                order=row.order, seller=row.seller,
                kind=LedgerEntry.Kind.SELLER_PAYOUT,
                provider_reference=reference,
                defaults={
                    "amount_cents": -row.amount_cents,
                    "currency": row.order.currency,
                    "metadata": {"provider": "paystack", "reference": reference},
                },
            )
            completed += 1
        else:
            financial_risk = row.order.status in {Order.Status.REFUNDED, Order.Status.REFUND_PENDING, Order.Status.DISPUTED}
            row.status = Settlement.Status.BLOCKED if financial_risk else Settlement.Status.AVAILABLE
            row.payout_requested_at = None
            row.payout_idempotency_key = ""
            row.provider_transfer_id = ""
        row.save()
    return completed


def reconcile_transfer(*, reference: str, row: dict):
    # Paystack transfer success is final; pending/otp are NOT successful.
    status = str(row.get("status") or "").lower()
    if status in {"success", "successful"}:
        return _finish_transfer(reference, successful=True)
    if status in {"failed", "reversed"}:
        return _finish_transfer(reference, successful=False)
    return 0


def withdraw_ghana_balance(*, seller) -> dict:
    require_country_commerce_ready(seller.country_code)
    if seller.country_code != "GH" or not seller.payment_verified:
        raise ValidationError("Verify your Ghana seller identity before withdrawing.")
    release_due_settlements(seller=seller)
    account = refresh_ghana_seller(seller=seller)
    if (
        not account or account.provider != "paystack"
        or account.status != SellerPaymentAccount.Status.ACTIVE
        or not account.payouts_enabled or not account.provider_recipient_id
    ):
        raise ValidationError("Set up an active Ghana payout account first.")

    with transaction.atomic():
        locked = SellerPaymentAccount.objects.select_for_update().get(pk=account.pk)
        if not locked.payouts_enabled:
            raise ValidationError("Payout account is unavailable.")
        pending = list(
            Settlement.objects.select_for_update()
            .filter(seller=seller, status=Settlement.Status.PAYOUT_REQUESTED)
            .order_by("payout_requested_at")
        )
        if pending:
            reference = pending[0].payout_idempotency_key
            rows = [row for row in pending if row.payout_idempotency_key == reference]
            if not reference:
                raise ValidationError("An earlier payout needs support review before retrying.")
            replay = True
        else:
            rows = list(
                Settlement.objects.select_for_update()
                .filter(seller=seller, status=Settlement.Status.AVAILABLE)
                .order_by("created_at")
            )
            if not rows:
                raise ValidationError("No funds are available for withdrawal.")
            reference = _batch_reference(seller_id=seller.pk, settlements=rows)
            replay = False
            for row in rows:
                row.status = Settlement.Status.PAYOUT_REQUESTED
                row.payout_idempotency_key = reference
                row.payout_requested_at = timezone.now()
                row.save(update_fields=("status", "payout_idempotency_key", "payout_requested_at", "updated_at"))
        amount = sum(row.amount_cents for row in rows)
        recipient = locked.provider_recipient_id

    api = GhanaPaystackClient()
    if replay:
        # Verify ambiguous prior submissions before any retry; never double-send
        # a new transfer if Paystack's previous request may have succeeded.
        try:
            state = api.verify_transfer(reference)
        except CommerceProviderError:
            raise CommerceProviderError("The earlier transfer is being reconciled. Try again later.")
        reconcile_transfer(reference=reference, row=state)
        return {"transfer_id": reference, "amount_cents": amount, "status": str(state.get("status") or "pending")}

    try:
        sent = api.initiate_transfer(
            recipient=recipient, amount_cents=amount, reference=reference
        )
    except CommerceProviderError as exc:
        if not exc.retryable:
            _finish_transfer(reference, successful=False)
        raise
    if str(sent.get("reference") or "") != reference:
        raise CommerceProviderError("Paystack has not confirmed the transfer reference.")
    # Do not mark this batch PAID. Only a confirmed success webhook/verification
    # transitions settlement to PAID and creates the ledger payout entry.
    with transaction.atomic():
        Settlement.objects.filter(
            seller=seller,
            status=Settlement.Status.PAYOUT_REQUESTED,
            payout_idempotency_key=reference,
        ).update(provider_transfer_id=reference, updated_at=timezone.now())
    return {"transfer_id": reference, "amount_cents": amount, "status": str(sent.get("status") or "pending")}
