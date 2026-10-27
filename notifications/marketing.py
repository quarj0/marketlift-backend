"""Consent-based campaigns and signed, unauthenticated unsubscribe links."""
import logging
from urllib.parse import urlsplit

from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.urls import reverse

from accounts.models import AccountSettings, User
from accounts.services import get_account_settings
from audit.services import record_audit_event

from .models import MarketingCampaign, MarketingCampaignRecipient
from .services import create_notification

logger = logging.getLogger(__name__)
UNSUBSCRIBE_SALT = "marketlift-marketing-unsubscribe-v1"
UNSUBSCRIBE_LINK_MAX_AGE = 60 * 60 * 24 * 730
CAMPAIGN_BATCH_SIZE = 100


def _marketing_api_origin() -> str:
    explicit = str(getattr(settings, "MARKETLIFT_PUBLIC_API_URL", "")).strip().rstrip("/")
    if explicit:
        parsed = urlsplit(explicit)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValidationError("Marketing unsubscribe origin must be an HTTPS API origin.")
        return explicit
    host = urlsplit(settings.MARKETLIFT_FRONTEND_URL).hostname
    if host == "dev.marketlift.com.br":
        return "https://api-dev.marketlift.com.br"
    if host in {"marketlift.com.br", "www.marketlift.com.br"}:
        return "https://api.marketlift.com.br"
    raise ValidationError("Configure MARKETLIFT_PUBLIC_API_URL for marketing unsubscribe links.")


def unsubscribe_url(user) -> str:
    token = signing.dumps({"u": str(user.pk)}, salt=UNSUBSCRIBE_SALT)
    return _marketing_api_origin() + reverse("marketlift-marketing-unsubscribe", kwargs={"token": token})


def unsubscribe_user(token: str) -> bool:
    try:
        payload = signing.loads(
            token, salt=UNSUBSCRIBE_SALT, max_age=UNSUBSCRIBE_LINK_MAX_AGE
        )
        user = User.objects.get(pk=payload["u"])
    except (signing.BadSignature, KeyError, TypeError, ValueError, User.DoesNotExist):
        return False
    account = get_account_settings(user)
    if account.marketing_emails:
        account.marketing_emails = False
        account.save(update_fields=("marketing_emails", "updated_at"))
    return True


def create_campaign(*, actor, subject, body, request=None):
    subject = str(subject or "").strip()
    body = str(body or "").strip()
    if (
        not 5 <= len(subject) <= 160
        or "\n" in subject or "\r" in subject
        or not 10 <= len(body) <= 4000
    ):
        raise ValidationError("Enter a subject (5–160 characters) and message (10–4000 characters).")
    campaign = MarketingCampaign.objects.create(
        created_by=actor, subject=subject, body=body,
    )
    record_audit_event(
        actor=actor, action="marketing.campaign.created",
        target=campaign, target_type="marketing_campaign",
        target_label=subject, request=request,
    )
    return campaign


@transaction.atomic
def queue_campaign(*, actor, campaign_id, request=None):
    campaign = MarketingCampaign.objects.select_for_update().get(pk=campaign_id)
    if campaign.status != MarketingCampaign.Status.DRAFT:
        raise ValidationError("Only a draft campaign can be sent.")
    if not getattr(settings, "ANYMAIL", {}).get("RESEND_API_KEY"):
        raise ValidationError("Email delivery is not configured on this server.")
    # Fail before queueing, not after messages are sent with unusable opt-out links.
    _marketing_api_origin()
    campaign.status = MarketingCampaign.Status.QUEUED
    campaign.queued_at = timezone.now()
    campaign.save(update_fields=("status", "queued_at", "updated_at"))
    record_audit_event(
        actor=actor, action="marketing.campaign.queued",
        target=campaign, target_type="marketing_campaign",
        target_label=campaign.subject, request=request,
    )

    def publish():
        from .tasks import process_marketing_campaign_batch
        try:
            process_marketing_campaign_batch.delay(str(campaign.pk))
        except Exception:
            # Scheduled Celery recovery requeues the campaign.
            logger.warning("Campaign queue handoff failed; awaiting sweep", exc_info=True)

    transaction.on_commit(publish, robust=True)
    return campaign


@transaction.atomic
def dispatch_campaign_batch(campaign_id):
    """Queue at most 100 opt-in emails, resumable after broker/worker failures."""
    campaign = MarketingCampaign.objects.select_for_update().get(pk=campaign_id)
    if campaign.status not in (
        MarketingCampaign.Status.QUEUED, MarketingCampaign.Status.DISPATCHING,
    ):
        return 0
    recipients = AccountSettings.objects.filter(
        marketing_emails=True,
        user__is_active=True,
        user__deactivated_at__isnull=True,
        user__suspended_at__isnull=True,
        user__email_verified_at__isnull=False,
    )
    if campaign.audience_cursor:
        recipients = recipients.filter(user_id__gt=campaign.audience_cursor)
    user_ids = list(
        recipients.order_by("user_id")
        .values_list("user_id", flat=True)[:CAMPAIGN_BATCH_SIZE]
    )
    campaign.status = MarketingCampaign.Status.DISPATCHING
    queued = 0
    for user_id in user_ids:
        entry, new = MarketingCampaignRecipient.objects.get_or_create(
            campaign=campaign, user_id=user_id,
        )
        if new:
            item = create_notification(
                user=User.objects.get(pk=user_id),
                notification_type="marketing",
                title=campaign.subject,
                body=campaign.body,
                href="/account/settings",
                data={"marketingCampaignId": str(campaign.pk)},
            )
            entry.notification = item
            entry.save(update_fields=("notification", "updated_at"))
            queued += 1
    if user_ids:
        campaign.audience_cursor = user_ids[-1]
    if len(user_ids) < CAMPAIGN_BATCH_SIZE:
        campaign.status = MarketingCampaign.Status.DISPATCHED
        campaign.dispatched_at = timezone.now()
    campaign.save(update_fields=("status", "audience_cursor", "dispatched_at", "updated_at"))
    return queued
