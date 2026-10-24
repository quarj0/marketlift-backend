import logging
from datetime import timedelta

from celery import shared_task
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .didit_services import refresh
from .models import DiditResourceState, DiditWebhookEvent, VerificationSubmission

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 10


def _update_resource(event):
    lookup = {
        key: getattr(event, key)
        for key in ("application_id", "environment", "resource_kind", "resource_id")
    }
    state, _ = DiditResourceState.objects.get_or_create(
        **lookup,
        defaults={
            "provider_status": event.provider_status,
            "provider_created_at": event.provider_created_at,
            "last_event": event,
        },
    )
    state = DiditResourceState.objects.select_for_update().get(pk=state.pk)
    # Do not roll back entity/transaction state on late deliveries. Session grants
    # use the fresh API decision below, never this envelope's status.
    if event.provider_created_at >= state.provider_created_at:
        if event.provider_status:
            state.provider_status = event.provider_status
        state.provider_created_at = event.provider_created_at
        state.last_event = event
        state.save()


def process_didit_webhook_event(event_id):
    with transaction.atomic():
        event = (
            DiditWebhookEvent.objects.select_for_update(skip_locked=True)
            .filter(
                pk=event_id,
                processed_at__isnull=True,
                exhausted=False,
                next_attempt_at__lte=timezone.now(),
            )
            .first()
        )
        if event is None:
            return False
        event.attempts += 1
        try:
            # Receipt completion and all business effects commit together. A worker
            # crash rolls them back, leaving the inbox row available for recovery.
            with transaction.atomic():
                if event.resource_kind == "session":
                    item = VerificationSubmission.objects.filter(
                        provider="didit", provider_reference=event.resource_id
                    ).first()
                    if item is None:
                        raise ValidationError("Session not yet available")
                    refresh(item)
                _update_resource(event)
        except Exception as exc:
            event.last_error = (
                "provider_unavailable"
                if isinstance(exc, ValidationError)
                else "processing_failed"
            )
            event.exhausted = event.attempts >= MAX_ATTEMPTS
            event.next_attempt_at = timezone.now() + timedelta(
                seconds=min(30 * 2 ** (event.attempts - 1), 3600)
            )
            # Never log exception messages, raw bodies, decisions, CPF or media URLs.
            logger.warning(
                "didit_webhook_retry event=%s code=%s exhausted=%s",
                event.pk,
                event.last_error,
                event.exhausted,
            )
        else:
            event.processed_at = timezone.now()
            event.last_error = ""
        event.save(
            update_fields=(
                "attempts",
                "next_attempt_at",
                "processed_at",
                "last_error",
                "exhausted",
                "updated_at",
            )
        )
        return event.processed_at is not None


@shared_task
def drain_didit_webhook_events(limit=50):
    ids = list(
        DiditWebhookEvent.objects.filter(
            processed_at__isnull=True,
            exhausted=False,
            next_attempt_at__lte=timezone.now(),
        )
        .order_by("next_attempt_at", "created_at")
        .values_list("pk", flat=True)[:limit]
    )
    return sum(process_didit_webhook_event(event_id) for event_id in ids)
