"""Bounded account deletion retention-review triage."""
from celery import shared_task


@shared_task
def review_due_account_deletions():
    from accounts.deletion import review_due_account_deletions as review
    return review(limit=100)


@shared_task(bind=True, autoretry_for=(Exception,), retry_backoff=True,
             retry_kwargs={"max_retries": 5})
def stop_recurring_billing_for_deletion(self, deletion_request_id: str):
    """Cancel Stripe auto-renewal; never fabricate a provider cancellation."""
    from accounts.models import AccountDeletionRequest
    from sellers.models import SellerProfile
    from subscriptions.stripe_billing import (
        change_cancellation, latest_stripe_subscription,
    )

    request = AccountDeletionRequest.objects.select_related("user").filter(
        pk=deletion_request_id
    ).first()
    if request is None:
        return {"ignored": "request_not_found"}
    seller = SellerProfile.objects.filter(user=request.user).first()
    if seller is None or seller.country_code != "BR":
        return {"ignored": "no_stripe_seller"}
    local = latest_stripe_subscription(seller)
    if local is None:
        return {"ignored": "no_active_subscription"}
    if local.cancel_at_period_end:
        return {"already_cancelled": True}
    change_cancellation(seller=seller, cancel=True)
    return {"cancellation_requested": True}


@shared_task
def recover_deletion_subscription_cancellations():
    """Periodic repair if the initial queue publish or Stripe call failed."""
    from accounts.models import AccountDeletionRequest

    pending = AccountDeletionRequest.objects.filter(
        user__seller_profile__country_code="BR",
        user__seller_profile__subscriptions__status__in=["active", "past_due"],
        user__seller_profile__subscriptions__cancel_at_period_end=False,
    ).exclude(
        user__seller_profile__subscriptions__provider_subscription_id=""
    ).exclude(
        user__seller_profile__subscriptions__provider_subscription_id__isnull=True
    ).order_by("created_at").values_list("pk", flat=True).distinct()[:100]
    queued = 0
    for pk in pending:
        stop_recurring_billing_for_deletion.delay(str(pk))
        queued += 1
    return {"queued": queued}


@shared_task(bind=True, autoretry_for=(Exception,), retry_backoff=True,
             retry_kwargs={"max_retries": 5})
def stop_recurring_billing_for_closed_account(self, user_id: str):
    """Cancel future recurring billing for owner-closed Brazil accounts.

    Ghana Paystack charges are one-time seller-plan purchases; they have no
    Stripe subscription ID to cancel. Never cancel unrelated open accounts.
    """
    from accounts.models import User
    from accounts.recovery import CLOSED_BY_OWNER
    from sellers.models import SellerProfile
    from subscriptions.stripe_billing import (
        change_cancellation, latest_stripe_subscription,
    )

    user = User.objects.filter(
        pk=user_id, is_active=False, deactivation_reason=CLOSED_BY_OWNER,
    ).first()
    if user is None:
        return {"ignored": "not_closed"}
    seller = SellerProfile.objects.filter(user=user, country_code="BR").first()
    if not seller:
        return {"ignored": "no_stripe_seller"}
    local = latest_stripe_subscription(seller)
    if local is None or local.cancel_at_period_end:
        return {"already_cancelled": True}
    change_cancellation(seller=seller, cancel=True)
    return {"cancellation_requested": True}


@shared_task
def recover_closed_account_subscription_cancellations():
    """Retry incomplete Stripe cancellations without any scheduled data purge."""
    from accounts.models import User
    from accounts.recovery import CLOSED_BY_OWNER

    pending = (
        User.objects.filter(
            is_active=False,
            deactivation_reason=CLOSED_BY_OWNER,
            seller_profile__country_code="BR",
            seller_profile__subscriptions__status__in=["active", "past_due"],
            seller_profile__subscriptions__cancel_at_period_end=False,
        )
        .exclude(seller_profile__subscriptions__provider_subscription_id="")
        .exclude(seller_profile__subscriptions__provider_subscription_id__isnull=True)
        .order_by("date_joined")
        .values_list("pk", flat=True)
        .distinct()[:100]
    )
    for pk in pending:
        stop_recurring_billing_for_closed_account.delay(str(pk))
    return {"queued": len(pending)}
