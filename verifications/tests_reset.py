from datetime import date
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from audit.models import AuditEvent
from categories.models import Category
from listings.models import Listing
from notifications.models import Notification
from sellers.models import SellerProfile
from verifications.models import (
    DiditWebhookEvent,
    VerificationSubmission as V,
    VerifiedIdentityClaim,
)


@override_settings(MARKETLIFT_ENV="staging", DIDIT_ENVIRONMENT="sandbox")
class ResetTestVerificationTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            email="reset@example.invalid", password="test-only"
        )
        self.seller = SellerProfile.objects.create(
            user=self.user,
            verified_at=timezone.now(),
            payment_verified_at=timezone.now(),
        )
        self.reference = str(uuid4())
        self.submission = V.objects.create(
            seller=self.seller,
            tier=1,
            provider="didit",
            status=V.Status.VERIFIED,
            legal_name="Test Seller",
            birth_date=date(1990, 1, 1),
            identity_digest="test-digest",
            provider_reference=self.reference,
        )
        VerifiedIdentityClaim.objects.create(
            seller=self.seller, identity_digest="test-digest"
        )
        self.receipt = DiditWebhookEvent.objects.create(
            deduplication_key="test-receipt",
            environment="sandbox",
            webhook_type="status.updated",
            resource_kind="session",
            resource_id=self.reference,
            provider_created_at=1,
        )
        cat = Category.objects.create(slug="reset-fixture", name="Reset fixture")
        self.listing = Listing.objects.create(
            seller=self.seller,
            category=cat,
            title="Preserve this listing",
            description="Preserve commerce data",
            price=10,
            city="São Paulo",
        )
        self.payment_notice = Notification.objects.create(
            user=self.user, notification_type="payment", title="Payment", body="Keep"
        )
        self.verification_notice = Notification.objects.create(
            user=self.user,
            notification_type="verification",
            title="Verification",
            body="Old status",
        )

    def run_reset(self, apply=False):
        args = ["--email", self.user.email] + (["--apply"] if apply else [])
        call_command("reset_test_verification", *args, stdout=StringIO())

    def test_preview_does_not_change_verification(self):
        self.run_reset()
        self.assertTrue(V.objects.filter(pk=self.submission.pk).exists())
        self.assertTrue(
            VerifiedIdentityClaim.objects.filter(seller=self.seller).exists()
        )

    def test_applied_reset_is_scoped_and_old_retries_cannot_restore_it(self):
        other = get_user_model().objects.create_user(
            email="other-reset@example.invalid", password="test"
        )
        other_seller = SellerProfile.objects.create(
            user=other, verified_at=timezone.now()
        )
        VerifiedIdentityClaim.objects.create(
            seller=other_seller, identity_digest="another-digest"
        )
        self.run_reset(apply=True)
        self.seller.refresh_from_db()
        self.receipt.refresh_from_db()
        self.assertIsNone(self.seller.verified_at)
        self.assertIsNone(self.seller.payment_verified_at)
        self.assertFalse(V.objects.filter(seller=self.seller).exists())
        self.assertFalse(
            VerifiedIdentityClaim.objects.filter(seller=self.seller).exists()
        )
        self.assertTrue(
            VerifiedIdentityClaim.objects.filter(seller=other_seller).exists()
        )
        self.assertTrue(self.receipt.exhausted)
        self.assertEqual(self.receipt.last_error, "dev_reset")
        self.assertTrue(Listing.objects.filter(pk=self.listing.pk).exists())
        self.assertTrue(Notification.objects.filter(pk=self.payment_notice.pk).exists())
        self.assertFalse(
            Notification.objects.filter(pk=self.verification_notice.pk).exists()
        )
        self.assertTrue(get_user_model().objects.filter(pk=self.user.pk).exists())
        self.assertEqual(
            AuditEvent.objects.filter(action="verification.dev_reset").count(), 1
        )
        self.run_reset(apply=True)
        self.assertEqual(
            AuditEvent.objects.filter(action="verification.dev_reset").count(), 1
        )

    def test_audit_failure_rolls_back_the_reset(self):
        with patch(
            "verifications.management.commands.reset_test_verification.record_audit_event",
            side_effect=RuntimeError("audit unavailable"),
        ):
            with self.assertRaises(RuntimeError):
                self.run_reset(apply=True)
        self.assertTrue(V.objects.filter(pk=self.submission.pk).exists())
        self.assertTrue(
            VerifiedIdentityClaim.objects.filter(seller=self.seller).exists()
        )

    def test_production_and_live_provider_are_rejected(self):
        for env, mode in [
            ("production", "sandbox"),
            ("prod", "sandbox"),
            ("staging", "live"),
        ]:
            with (
                self.subTest(env=env, mode=mode),
                override_settings(MARKETLIFT_ENV=env, DIDIT_ENVIRONMENT=mode),
            ):
                with self.assertRaises(CommandError):
                    self.run_reset(apply=True)
        self.assertTrue(V.objects.filter(pk=self.submission.pk).exists())
