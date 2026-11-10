"""Signed Paystack events routed to Ghana marketplace state machines."""
from __future__ import annotations

import hashlib
import json
from django.db import transaction
from django.utils import timezone

from .models import CommercePayment, Order, ProviderWebhookEvent, Settlement
from .providers.base import CommerceProviderError
from .providers.paystack import GhanaPaystackClient


def process_ghana_paystack_event(*, event: str, data: dict) -> str:
    if event not in {
        "transfer.success", "transfer.failed", "transfer.reversed",
        "refund.processed", "refund.failed", "charge.dispute.create",
    }:
        return "ignored"
    digest = hashlib.sha256(json.dumps(
        {"event": event, "data": data}, sort_keys=True, default=str,
        separators=(",", ":"),
    ).encode()).hexdigest()
    with transaction.atomic():
        inbox, _ = ProviderWebhookEvent.objects.select_for_update().get_or_create(
            provider="paystack",
            provider_event_id=digest,
            defaults={"event_type": event, "payload_hash": digest},
        )
        if inbox.processed_at:
            return "duplicate"

    if event.startswith("transfer."):
        reference = str(data.get("reference") or "").strip()
        if not reference:
            return "missing_reference"
        from .ghana_payouts import reconcile_transfer
        rows = list(Settlement.objects.filter(
            seller__country_code="GH",
            payout_idempotency_key=reference,
            status__in=[
                Settlement.Status.PAYOUT_REQUESTED,
                Settlement.Status.PAID,
            ],
        ).select_related("seller"))
        if not rows:
            return "not_marketplace"
        result = GhanaPaystackClient().verify_transfer(reference)
        if (
            str(result.get("reference") or "") != reference
            or str(result.get("currency") or "").upper() != "GHS"
            or int(result.get("amount") or 0) != sum(row.amount_cents for row in rows)
        ):
            raise CommerceProviderError(
                "Transfer reconciliation did not match the reserved payout.",
                retryable=False,
            )
        reconcile_transfer(reference=reference, row=result)
    elif event.startswith("refund."):
        from .ghana_checkout import reconcile_ghana_refund
        if not reconcile_ghana_refund(data=data, event=event):
            return "not_marketplace"
    else:
        # Dispute creates a hold immediately. Resolving provider disputes
        # requires manual financial review; no automatic seller withdrawal.
        transaction_data = data.get("transaction") or {}
        reference = str(data.get("reference") or data.get("transaction_reference") or (
            transaction_data.get("reference") if isinstance(transaction_data, dict) else ""
        ) or "")
        charge_id = str(transaction_data.get("id") if isinstance(transaction_data, dict) else transaction_data or "")
        with transaction.atomic():
            payment = CommercePayment.objects.select_for_update().filter(
                provider="paystack", order__currency="GHS",
                order__reference=reference,
            ).first()
            if not payment:
                payment = CommercePayment.objects.select_for_update().filter(
                    provider="paystack", order__currency="GHS",
                    provider_charge_id=charge_id,
                ).first()
            if not payment:
                return "not_marketplace"
            settlement = Settlement.objects.select_for_update().get(order_id=payment.order_id)
            # An in-flight transfer has already been sent to Paystack. Do
            # not move it to BLOCKED until transfer reconciliation finishes:
            # payout reconciliation needs the reservation and batch total.
            # The disputed order itself is never eligible for a new payout.
            payout_in_flight = settlement.status == Settlement.Status.PAYOUT_REQUESTED
            payout_completed = settlement.status == Settlement.Status.PAID
            payment.status = CommercePayment.Status.CHARGEBACK
            payment.provider_status = (
                "disputed_after_payout" if payout_completed else
                "disputed_payout_pending" if payout_in_flight else "disputed"
            )
            payment.save(update_fields=("status", "provider_status", "updated_at"))
            order = Order.objects.select_for_update().get(pk=payment.order_id)
            order.status = Order.Status.DISPUTED
            order.save(update_fields=("status", "updated_at"))
            if not (payout_in_flight or payout_completed):
                settlement.status = Settlement.Status.BLOCKED
            settlement.release_after = None
            settlement.save(update_fields=("status", "release_after", "updated_at"))

    ProviderWebhookEvent.objects.filter(pk=inbox.pk).update(
        processed_at=timezone.now(), updated_at=timezone.now()
    )
    return "processed"
