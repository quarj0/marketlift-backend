from celery import shared_task
from django.core.exceptions import ValidationError

from payments.providers.base import PaymentProviderError
from subscriptions.models import SellerSubscription
from subscriptions.services import expire_due_subscriptions


@shared_task
def expire_due_seller_subscriptions():
    # Recover missed renewal/cancellation webhooks before expiring paid access.
    refreshed = failed = 0
    if SellerSubscription.objects.exclude(provider_subscription_id__isnull=True).exists():
        from subscriptions.stripe_billing import sync_subscription
        rows = SellerSubscription.objects.exclude(provider_subscription_id__isnull=True).exclude(provider_status__in=["canceled", "incomplete_expired", "unpaid", "paused"])
        for row in rows.iterator():
            try:
                sync_subscription(row.provider_subscription_id)
                refreshed += 1
            except (PaymentProviderError, ValidationError):
                failed += 1
    return {"expired": expire_due_subscriptions(), "refreshed": refreshed, "failed": failed}
