"""Signed Paystack commerce webhook reconciliation (worker-owned)."""
from celery import shared_task

from .models import CommercePayment, ProviderWebhookEvent, Settlement
from .providers.base import CommerceProviderError
from .paystack_runtime import reconcile_paid_checkout, reconcile_transfer


@shared_task(
    bind=True, autoretry_for=(CommerceProviderError,),
    retry_backoff=True, retry_kwargs={"max_retries": 6},
)
def reconcile_paystack_marketplace_event(self, event_type, reference, event_id=""):
    if event_type == "charge.success":
        if not CommercePayment.objects.filter(
            provider="paystack", order__reference=reference,
        ).exists():
            return {"ignored": "not_marketplace_payment"}
        completed = reconcile_paid_checkout(reference)
    elif event_type in {"transfer.success", "transfer.failed", "transfer.reversed"}:
        if not Settlement.objects.filter(provider_transfer_id=reference).exists():
            return {"ignored": "not_marketplace_transfer"}
        completed = reconcile_transfer(reference, event_type=event_type)
    else:
        return {"ignored": "unsupported_event"}

    return {"processed": completed}


@shared_task
def reconcile_pending_ghana_commerce():
    """Recover lost checkout callbacks and missing transfer webhooks.

    A provider verification result is authoritative; never trust client-side
    success redirects. Uncertain provider errors are retried in a later sweep.
    """
    from .models import Order
    from .paystack_runtime import reconcile_paid_checkout, reconcile_transfer
    from .providers.base import CommerceProviderError
    import logging

    logger = logging.getLogger(__name__)
    payments = (
        CommercePayment.objects.filter(
            provider="paystack", status=CommercePayment.Status.PENDING,
            order__status=Order.Status.PENDING_PAYMENT,
        )
        .exclude(provider_order_id="")
        .values_list("order__reference", flat=True)[:100]
    )
    transfers = (
        Settlement.objects.filter(
            order__currency="GHS", status=Settlement.Status.PAYOUT_REQUESTED,
        )
        .exclude(provider_transfer_id="")
        .values_list("provider_transfer_id", flat=True)
        .distinct()[:100]
    )
    resolved = 0
    for reference in list(payments):
        try:
            resolved += int(reconcile_paid_checkout(reference))
        except CommerceProviderError:
            logger.warning("Ghana payment reconciliation unavailable")
    for reference in list(transfers):
        try:
            resolved += int(reconcile_transfer(reference))
        except CommerceProviderError:
            logger.warning("Ghana payout reconciliation unavailable")
    return {"reconciled": resolved}
