"""Reset one sandbox account's local KYC state without deleting commerce data."""

import json

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from audit.services import record_audit_event
from notifications.models import Notification
from sellers.models import SellerProfile
from verifications.models import (
    DiditWebhookEvent,
    VerificationSubmission,
    VerifiedIdentityClaim,
)


class Command(BaseCommand):
    help = "Preview/reset one test seller's verification; refused in production or Didit live mode."

    def add_arguments(self, parser):
        parser.add_argument("--email", required=True)
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Apply the reset; default is read-only preview.",
        )

    def handle(self, *args, **options):
        environment = settings.MARKETLIFT_ENV.strip().lower()
        if environment not in {"development", "dev", "staging", "test", "testing"}:
            raise CommandError(
                "Verification reset is restricted to dev/staging/test environments."
            )
        if settings.DIDIT_ENVIRONMENT != "sandbox":
            raise CommandError("Verification reset requires DIDIT_ENVIRONMENT=sandbox.")
        try:
            seller = SellerProfile.objects.get(
                user__email__iexact=options["email"].strip()
            )
        except SellerProfile.DoesNotExist as exc:
            raise CommandError(
                "No seller account matches that email in this database."
            ) from exc
        except SellerProfile.MultipleObjectsReturned as exc:
            raise CommandError(
                "Multiple accounts match; no changes were made."
            ) from exc
        plan = {
            "environment": environment,
            "seller_id": str(seller.pk),
            "submissions": VerificationSubmission.objects.filter(seller=seller).count(),
            "identity_claims": VerifiedIdentityClaim.objects.filter(
                seller=seller
            ).count(),
            "seller_verified": seller.verified_at is not None,
            "payment_verified": seller.payment_verified_at is not None,
        }
        self.stdout.write(json.dumps(plan, sort_keys=True))
        if not options["apply"]:
            self.stdout.write(
                "Preview only. Use --apply in the DEV backend terminal to reset this account."
            )
            return

        with transaction.atomic():
            # Same seller-first order used by verification grants and refreshes.
            seller = SellerProfile.objects.select_for_update().get(pk=seller.pk)
            submissions = list(
                VerificationSubmission.objects.select_for_update().filter(seller=seller)
            )
            ids = [str(item.pk) for item in submissions]
            references = {
                item.provider_reference
                for item in submissions
                if item.provider == "didit" and item.provider_reference
            }
            claims = VerifiedIdentityClaim.objects.filter(seller=seller)
            count_claims = claims.count()
            changed = bool(
                submissions
                or count_claims
                or seller.verified_at
                or seller.payment_verified_at
            )
            if not changed:
                self.stdout.write("Already reset. No changes made.")
                return
            notifications = Notification.objects.filter(
                notification_type="verification"
            ).filter(Q(user=seller.user) | Q(data__verificationId__in=ids))
            notification_count = notifications.count()
            notifications.delete()
            VerificationSubmission.objects.filter(pk__in=ids).delete()
            claims.delete()
            seller.verified_at = None
            seller.payment_verified_at = None
            seller.save(
                update_fields=("verified_at", "payment_verified_at", "updated_at")
            )
            record_audit_event(
                actor=None,
                action="verification.dev_reset",
                target=seller,
                target_type="seller",
                target_label=str(seller.pk),
                metadata={
                    "environment": environment,
                    "submissions_removed": len(ids),
                    "claims_removed": count_claims,
                    "verification_notifications_removed": notification_count,
                },
            )
        # Webhook workers lock receipt -> seller. Retire old retries only AFTER
        # releasing the seller lock, avoiding an event/seller deadlock. Deleted
        # attempt IDs/references cannot match a new attempt or restore a grant.
        retired = DiditWebhookEvent.objects.filter(
            resource_kind="session",
            resource_id__in=references,
            processed_at__isnull=True,
            exhausted=False,
        ).update(exhausted=True, last_error="dev_reset")
        self.stdout.write(
            self.style.SUCCESS(
                f"Verification reset. Removed {len(ids)} submissions and {count_claims} claims; retired {retired} pending webhook retries."
            )
        )
        self.stdout.write(
            "Reload Verification and restart Tier 1. Didit's own records and duplicate checks are unchanged."
        )
