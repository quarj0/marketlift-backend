from datetime import datetime

import strawberry
from django.core.exceptions import ValidationError
from django.db import transaction

from accounts.models import AccountSettings
from audit.services import record_audit_event
from marketlift.graphql.auth import require_staff, request_from_info
from marketlift.graphql.errors import not_found_error, validation_error
from notifications.marketing import create_campaign, queue_campaign
from notifications.models import MarketingCampaign


@strawberry.type
class MarketingCampaignType:
    id: strawberry.ID
    subject: str
    body: str
    status: str
    created_at: datetime
    queued_at: datetime | None
    dispatched_at: datetime | None
    queued_recipient_count: int
    accepted_email_count: int


def campaign_type(campaign):
    return MarketingCampaignType(
        id=str(campaign.pk),
        subject=campaign.subject,
        body=campaign.body,
        status=campaign.status,
        created_at=campaign.created_at,
        queued_at=campaign.queued_at,
        dispatched_at=campaign.dispatched_at,
        queued_recipient_count=campaign.recipients.count(),
        accepted_email_count=campaign.recipients.filter(
            notification__email_sent_at__isnull=False,
            notification__delivery_attempts__gt=0,
        ).count(),
    )


def opt_in_count():
    return AccountSettings.objects.filter(
        marketing_emails=True,
        user__is_active=True,
        user__deactivated_at__isnull=True,
        user__suspended_at__isnull=True,
        user__email_verified_at__isnull=False,
    ).count()


@strawberry.type
class MarketingQuery:
    @strawberry.field
    def admin_marketing_audience_count(self, info: strawberry.Info) -> int:
        require_staff(info, roles={"admin"})
        return opt_in_count()

    @strawberry.field
    def admin_marketing_campaigns(
        self, info: strawberry.Info, limit: int = 30,
    ) -> list[MarketingCampaignType]:
        require_staff(info, roles={"admin"})
        return [
            campaign_type(row)
            for row in MarketingCampaign.objects.all()[:min(50, max(1, limit))]
        ]


@strawberry.type
class MarketingMutation:
    @strawberry.mutation
    def create_marketing_campaign(
        self, info: strawberry.Info, subject: str, body: str,
    ) -> MarketingCampaignType:
        actor = require_staff(info, roles={"admin"})
        try:
            campaign = create_campaign(
                actor=actor, subject=subject, body=body,
                request=request_from_info(info),
            )
        except ValidationError as exc:
            raise validation_error(exc, code="MARKETING_VALIDATION_ERROR") from exc
        return campaign_type(campaign)

    @strawberry.mutation
    def queue_marketing_campaign(
        self, info: strawberry.Info, campaign_id: strawberry.ID,
    ) -> MarketingCampaignType:
        actor = require_staff(info, roles={"admin"})
        try:
            campaign = queue_campaign(
                actor=actor, campaign_id=str(campaign_id),
                request=request_from_info(info),
            )
        except MarketingCampaign.DoesNotExist as exc:
            raise not_found_error("Campaign", code="CAMPAIGN_NOT_FOUND") from exc
        except (ValidationError, ValueError) as exc:
            raise validation_error(exc, code="MARKETING_VALIDATION_ERROR") from exc
        return campaign_type(campaign)

    @strawberry.mutation
    @transaction.atomic
    def cancel_marketing_campaign(
        self, info: strawberry.Info, campaign_id: strawberry.ID,
    ) -> MarketingCampaignType:
        actor = require_staff(info, roles={"admin"})
        try:
            campaign = MarketingCampaign.objects.select_for_update().get(pk=str(campaign_id))
        except (MarketingCampaign.DoesNotExist, ValueError) as exc:
            raise not_found_error("Campaign", code="CAMPAIGN_NOT_FOUND") from exc
        if campaign.status not in (
            MarketingCampaign.Status.DRAFT, MarketingCampaign.Status.QUEUED,
            MarketingCampaign.Status.DISPATCHING,
        ):
            raise validation_error(
                ValidationError("Already dispatched campaigns cannot be cancelled."),
                code="MARKETING_VALIDATION_ERROR",
            )
        campaign.status = MarketingCampaign.Status.CANCELLED
        campaign.save(update_fields=("status", "updated_at"))
        record_audit_event(
            actor=actor, action="marketing.campaign.cancelled",
            target=campaign, target_type="marketing_campaign",
            target_label=campaign.subject, request=request_from_info(info),
        )
        return campaign_type(campaign)
