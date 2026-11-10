from uuid import UUID

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from verifications.models import DiditWebhookEvent
from verifications.tasks import drain_didit_webhook_events


class Command(BaseCommand):
    help = "Drain durable Didit receipts, optionally requeue one failed receipt after fixing its cause."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=50)
        parser.add_argument(
            "--retry-event",
            type=UUID,
            help="Internal receipt UUID from Django admin (not the provider event ID).",
        )

    def handle(self, *args, **options):
        if not 1 <= options["limit"] <= 1000:
            raise CommandError("Limit must be between 1 and 1000.")
        if options["retry_event"]:
            with transaction.atomic():
                event = (
                    DiditWebhookEvent.objects.select_for_update()
                    .filter(pk=options["retry_event"], processed_at__isnull=True)
                    .first()
                )
                if event is None:
                    raise CommandError("Unprocessed receipt not found.")
                event.attempts = 0
                event.exhausted = False
                event.next_attempt_at = timezone.now()
                event.save(
                    update_fields=(
                        "attempts",
                        "exhausted",
                        "next_attempt_at",
                        "updated_at",
                    )
                )
        processed = drain_didit_webhook_events(limit=options["limit"])
        failed = DiditWebhookEvent.objects.filter(
            exhausted=True, processed_at__isnull=True
        ).count()
        self.stdout.write(
            f"Processed: {processed}; exhausted receipts requiring attention: {failed}"
        )
