"""Account erasure requests and retention triage.

Deletion is a privacy workflow, NOT Django's recursive User.delete(). Orders,
messages, disputes, audits, attached media and regulated identity records have
their own legal lifecycles. A timed job may classify cases but must never claim
those external records were erased without an auditable, completed purge.
"""
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from audit.services import record_audit_event
from .models import (
    AccountDeletionRequest, AccountSettings,
    EmailVerificationChallenge, User,
)


def _review_delay_days() -> int:
    # Default immediate triage; this is not a universal statutory period.
    configured = int(getattr(settings, "MARKETLIFT_ACCOUNT_DELETION_REVIEW_DAYS", 0))
    return min(max(configured, 0), 365)


def request_account_deletion(*, user, confirmation: str, current_password: str = "", request=None):
    if confirmation != "DELETE":
        raise ValidationError({"confirmation": 'Enter "DELETE" to confirm your request.'})
    if user.is_staff or user.is_superuser:
        raise ValidationError("Administrator accounts require a separate verified support process.")
    if user.has_usable_password() and not user.check_password(current_password):
        raise ValidationError({"currentPassword": "Confirm your current password to request deletion."})

    now = timezone.now()
    with transaction.atomic():
        locked = User.objects.select_for_update().get(pk=user.pk)
        if not locked.is_active or locked.deactivated_at or locked.suspended_at:
            raise ValidationError("This account is already inactive. Contact support to request erasure.")
        if AccountDeletionRequest.objects.filter(user=locked).exists():
            raise ValidationError("An account deletion request already exists.")
        row = AccountDeletionRequest.objects.create(
            user=locked,
            requested_at=now,
            review_after=now + timedelta(days=_review_delay_days()),
        )
        locked.is_active = False
        locked.deactivated_at = now
        locked.deactivation_reason = "Account deletion requested"
        # Remove optional public biography/avatar immediately. Identity/contact
        # fields stay restricted for the lawful retention review.
        locked.bio = ""
        locked.avatar_url = ""
        locked.save(update_fields=(
            "is_active", "deactivated_at", "deactivation_reason",
            "bio", "avatar_url", "updated_at",
        ))

        # Hide the storefront and all listings without falsifying earlier
        # listing/moderation decisions or deleting evidence linked to orders.
        from sellers.models import SellerProfile
        SellerProfile.objects.filter(user=locked).update(
            is_suspended=True,
            suspended_at=now,
            suspension_reason="Account deletion requested",
            public_phone="",
            public_location={},
            bio="",
            store_address="",
        )
        AccountSettings.objects.filter(user=locked).update(
            email_messages=False,
            email_listing_updates=False,
            email_recommendations=False,
            push_messages=False,
            push_listing_updates=False,
            marketing_emails=False,
            show_phone_to_sellers=False,
            show_online_status=False,
        )
        from notifications.models import WebPushSubscription
        WebPushSubscription.objects.filter(user=locked, disabled_at__isnull=True).update(
            disabled_at=now
        )
        EmailVerificationChallenge.objects.filter(
            user=locked, consumed_at__isnull=True
        ).update(consumed_at=now)
        record_audit_event(
            actor=locked,
            action="account.deletion_requested",
            target=locked,
            target_type="user",
            target_label="Account deletion request",
            metadata={"deletion_request_id": str(row.pk)},
            request=None,  # Do not add the requester's IP/user-agent to this event.
        )
    # Queue cancellation of any recurring provider subscription. If the broker
    # is unavailable, scheduled recovery will retry; no cancellation is
    # represented as complete until Stripe confirms it.
    from accounts.tasks import stop_recurring_billing_for_deletion
    transaction.on_commit(
        lambda: stop_recurring_billing_for_deletion.delay(str(row.pk)),
        robust=True,
    )
    # Drop the authenticated browser session after the transaction commits.
    if request is not None and hasattr(request, "session"):
        request.session.flush()
    return row


def retention_review_reasons(*, user) -> list[str]:
    """Only non-identifying categories are retained with the review request."""
    from commerce.models import Order, Settlement, Dispute
    from messaging.models import Message
    from payments.models import Payment
    from support.models import SupportTicket
    from subscriptions.models import SellerSubscription
    from uploads.models import UploadAsset
    from verifications.models import VerificationSubmission

    reasons = []
    if Order.objects.filter(Q(buyer=user) | Q(seller__user=user)).exists():
        reasons.append("order_records")
    if Payment.objects.filter(user=user).exists():
        reasons.append("service_payment_records")
    if Settlement.objects.filter(seller__user=user).exclude(
        status__in=[Settlement.Status.PAID, Settlement.Status.BLOCKED]
    ).exists():
        reasons.append("unsettled_seller_funds")
    if Dispute.objects.filter(
        Q(order__buyer=user) | Q(order__seller__user=user)
    ).exclude(status__in=[Dispute.Status.CLOSED]).exists():
        reasons.append("open_disputes")
    if SellerSubscription.objects.filter(
        seller__user=user, status__in=[
            SellerSubscription.Status.ACTIVE, SellerSubscription.Status.PAST_DUE
        ]
    ).exists():
        reasons.append("subscription_records")
    if SupportTicket.objects.filter(
        user=user, status__in=[SupportTicket.Status.OPEN, SupportTicket.Status.REVIEW]
    ).exists():
        reasons.append("open_support_case")
    if VerificationSubmission.objects.filter(seller__user=user).exists():
        reasons.append("verification_records")
    if Message.objects.filter(sender=user).exists():
        reasons.append("conversation_history")
    if UploadAsset.objects.filter(owner=user).exclude(status="deleted").exists():
        reasons.append("stored_uploads")
    return reasons


def review_due_account_deletions(*, limit: int = 100) -> dict:
    """Daily classification only; no silent hard delete or compliance claim."""
    now = timezone.now()
    due = list(
        AccountDeletionRequest.objects.filter(
            status=AccountDeletionRequest.Status.REQUESTED,
            review_after__lte=now,
        ).order_by("review_after").values_list("pk", flat=True)[:max(1, min(limit, 500))]
    )
    reviewed = 0
    for pk in due:
        with transaction.atomic():
            request = (
                AccountDeletionRequest.objects.select_for_update()
                .select_related("user")
                .get(pk=pk)
            )
            if request.status != AccountDeletionRequest.Status.REQUESTED:
                continue
            request.retention_reasons = retention_review_reasons(user=request.user)
            request.status = AccountDeletionRequest.Status.REVIEW_REQUIRED
            request.review_started_at = timezone.now()
            request.save(update_fields=(
                "retention_reasons", "status", "review_started_at", "updated_at"
            ))
            reviewed += 1
    return {"reviewed": reviewed, "due_found": len(due)}
