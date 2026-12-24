from celery import shared_task
from django.conf import settings
from django.core.exceptions import ValidationError

from payments.models import Payment
from payments.providers import get_payment_provider
from payments.providers.base import PaymentProviderError
from payments.services import sync_payment_from_provider


@shared_task(
    bind=True,
    autoretry_for=(PaymentProviderError,),
    retry_backoff=True,
    retry_kwargs={"max_retries": 5},
)
def sync_mercado_pago_order(self, order_id: str):
    if not getattr(settings, "MARKETLIFT_PAYMENTS_ENABLED", False):
        return {"ignored": True, "reason": "payments_disabled"}
    provider = get_payment_provider(name="mercado_pago")
    payment = Payment.objects.filter(
        provider="mercado_pago", provider_order_id=order_id
    ).first()
    if not payment:
        return {"ignored": True, "reason": "payment_not_found"}
    result = provider.get_order(order_id)
    sync_payment_from_provider(payment=payment, result=result)
    return {"payment_id": str(payment.id), "status": payment.status}


@shared_task(
    bind=True,
    autoretry_for=(PaymentProviderError,),
    retry_backoff=True,
    retry_kwargs={"max_retries": 5},
)
def sync_paystack_transaction(self, reference: str):
    # Reconcile already-created payments even if new billing is paused.
    provider = get_payment_provider(name="paystack")
    payment = Payment.objects.filter(
        provider="paystack", provider_order_id=reference
    ).first()
    if payment is None:
        payment = Payment.objects.filter(
            provider="paystack", reference=reference
        ).first()
    if not payment:
        from commerce.ghana_checkout import reconcile_ghana_charge
        return {"commerce": reconcile_ghana_charge(reference)}
    result = provider.get_order(reference)
    sync_payment_from_provider(payment=payment, result=result)
    return {"payment_id": str(payment.id), "status": payment.status}


@shared_task(
    bind=True,
    autoretry_for=(PaymentProviderError,),
    retry_backoff=True,
    retry_kwargs={"max_retries": 3},
)
def reconcile_pending_payments(self):
    # Continue verifying existing purchases even when new paid tools are paused.
    checked = 0
    failed = 0
    pending = (
        Payment.objects.filter(status=Payment.Status.PENDING)
        .exclude(provider_order_id="")
        .exclude(provider__in=("", "mock"))[:100]
    )
    for payment in pending:
        try:
            provider = get_payment_provider(name=payment.provider)
            result = provider.get_order(payment.provider_order_id)
            sync_payment_from_provider(payment=payment, result=result)
            checked += 1
        except (PaymentProviderError, ValidationError):
            # A stale checkout must not prevent other sellers receiving paid services.
            failed += 1
    return {"checked": checked, "failed": failed}


@shared_task
def release_due_commerce_settlements():
    from commerce.services import release_due_settlements

    return {"released": release_due_settlements()}


@shared_task(
    bind=True,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_kwargs={"max_retries": 5},
)
def reconcile_ghana_paystack_event(self, event: str, data: dict):
    from commerce.ghana_events import process_ghana_paystack_event
    return process_ghana_paystack_event(event=event, data=data)


@shared_task
def reconcile_pending_ghana_money():
    """Catch missed Paystack webhooks; bounded to avoid API saturation."""
    from commerce.models import CommercePayment, Settlement, Order
    from commerce.ghana_checkout import reconcile_ghana_charge
    from commerce.ghana_events import process_ghana_paystack_event
    from commerce.providers.paystack import GhanaPaystackClient
    from django.utils import timezone
    from datetime import timedelta

    pending_payments = list(
        CommercePayment.objects.filter(
            provider="paystack",
            order__currency="GHS",
            status=CommercePayment.Status.PENDING,
            created_at__lt=timezone.now() - timedelta(minutes=2),
        ).order_by("created_at").values_list("order__reference", flat=True)[:30]
    )
    done = 0
    for reference in pending_payments:
        try:
            reconcile_ghana_charge(reference)
            done += 1
        except Exception:
            # Uncertain provider responses must never release reserved stock.
            continue

    pending_transfers = list(
        Settlement.objects.filter(
            seller__country_code="GH",
            status=Settlement.Status.PAYOUT_REQUESTED,
            payout_requested_at__lt=timezone.now() - timedelta(minutes=2),
        ).exclude(payout_idempotency_key="")
        .values_list("payout_idempotency_key", flat=True)
        .distinct()[:30]
    )
    for reference in pending_transfers:
        try:
            row = GhanaPaystackClient().verify_transfer(reference)
            process_ghana_paystack_event(
                event="transfer.success" if str(row.get("status")).lower() == "success"
                else "transfer.failed" if str(row.get("status")).lower() in {"failed", "reversed"}
                else "transfer.pending",
                data={"reference": reference},
            )
            done += 1
        except Exception:
            continue
    # Missing refund webhooks must not strand a refund indefinitely.
    refunds = list(
        CommercePayment.objects.filter(
            provider="paystack", order__currency="GHS",
            order__status=Order.Status.REFUND_PENDING,
        ).order_by("updated_at")[:30]
    )
    from commerce.ghana_checkout import reconcile_ghana_refund
    for payment in refunds:
        refund_id = (payment.checkout_data or {}).get("refund_id")
        if not refund_id:
            continue  # Ambiguous initiation requires support-led reconciliation.
        try:
            row = GhanaPaystackClient().get_refund(str(refund_id))
            if str(row.get("id") or "") != str(refund_id):
                continue
            status = str(row.get("status") or "").lower()
            if status in {"processed", "failed"}:
                if reconcile_ghana_refund(
                    data=row, event="refund.processed" if status == "processed" else "refund.failed",
                ):
                    done += 1
        except Exception:
            continue
    return {"reconciled": done}


@shared_task(name="payments.tasks.reconcile_pending_commerce_checkouts")
def reconcile_pending_commerce_checkouts():
    """Backfill missed Stripe/Paystack checkout events and old stuck order rows."""
    from commerce.checkout_reconciliation import reconcile_stale_checkouts

    return reconcile_stale_checkouts(limit=40)


@shared_task
def purge_expired_delivery_location():
    from commerce.delivery_operations import purge_delivery_locations
    return {"purged": purge_delivery_locations()}
