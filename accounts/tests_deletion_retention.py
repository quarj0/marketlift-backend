"""Privacy deletion requests must never be confused with account deactivation.

Tests intentionally avoid calling third-party providers. They verify internal
access restrictions, request persistence and non-destructive retention triage.
"""
import json
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.deletion import (
    request_account_deletion, review_due_account_deletions,
)
from accounts.models import AccountDeletionRequest, AccountSettings, User
from accounts.services import reactivate_account
from sellers.models import SellerProfile


@override_settings(MARKETLIFT_ACCOUNT_DELETION_REVIEW_DAYS=0)
class AccountDeletionRequestTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="erasure-request@example.com",
            full_name="Privacy Example",
            password="ExampleStrongPassword123!",
            country_code="GH",
            is_active=True,
            email_verified_at=timezone.now(),
            bio="Personal profile biography",
            avatar_url="https://example.com/private-avatar.jpg",
        )
        self.settings = AccountSettings.objects.create(
            user=self.user, marketing_emails=True, show_phone_to_sellers=True
        )
        self.seller = SellerProfile.objects.create(
            user=self.user, display_name="Test Shop", country_code="GH",
            public_phone="0240000000", store_address="Old address",
            public_location={"city": "Kumasi"},
        )

    def _request(self):
        return request_account_deletion(
            user=self.user, confirmation="DELETE",
            current_password="ExampleStrongPassword123!",
        )

    def test_requires_explicit_confirmation_and_correct_current_password(self):
        with self.assertRaises(ValidationError):
            request_account_deletion(
                user=self.user, confirmation="delete",
                current_password="ExampleStrongPassword123!",
            )
        with self.assertRaises(ValidationError):
            request_account_deletion(
                user=self.user, confirmation="DELETE", current_password="wrong",
            )
        self.assertFalse(AccountDeletionRequest.objects.exists())
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)

    def test_request_is_distinct_from_temporary_deactivation(self):
        row = self._request()
        self.user.refresh_from_db()
        self.seller.refresh_from_db()
        self.settings.refresh_from_db()

        self.assertFalse(self.user.is_active)
        self.assertIsNotNone(self.user.deactivated_at)
        self.assertEqual(self.user.deactivation_reason, "Account deletion requested")
        self.assertEqual(self.user.avatar_url, "")
        self.assertEqual(self.user.bio, "")
        self.assertTrue(self.seller.is_suspended)
        self.assertEqual(self.seller.public_phone, "")
        self.assertEqual(self.seller.store_address, "")
        self.assertFalse(self.settings.marketing_emails)
        self.assertFalse(self.settings.show_phone_to_sellers)
        self.assertEqual(row.status, AccountDeletionRequest.Status.REQUESTED)
        # Real email and financial linkage are held for lawful privacy review;
        # calling this a hard delete would be false.
        self.assertEqual(self.user.email, "erasure-request@example.com")

    def test_reactivation_is_blocked_by_outstanding_deletion(self):
        self._request()
        staff = User.objects.create_superuser(
            email="privacy-admin@example.com",
            full_name="Support", password="ExampleStrongPassword123!",
        )
        with self.assertRaisesMessage(ValidationError, "deletion request"):
            reactivate_account(
                user=self.user, actor=staff,
                reason="Attempted restoration",
            )

    def test_timed_review_only_classifies_and_never_erases(self):
        row = self._request()
        result = review_due_account_deletions()
        self.assertEqual(result["reviewed"], 1)
        row.refresh_from_db()
        self.assertEqual(row.status, AccountDeletionRequest.Status.REVIEW_REQUIRED)
        self.assertIsNotNone(row.review_started_at)
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())
        self.assertTrue(SellerProfile.objects.filter(pk=self.seller.pk).exists())
        self.assertEqual(review_due_account_deletions()["reviewed"], 0)

    def test_passwordless_google_account_can_request_via_authenticated_session(self):
        user = User.objects.create_user(
            email="google-only@example.com",
            full_name="Google Example", password=None,
            country_code="GH", email_verified_at=timezone.now(),
        )
        row = request_account_deletion(
            user=user, confirmation="DELETE", current_password=""
        )
        self.assertEqual(row.user_id, user.pk)

    def test_admin_account_cannot_self_delete(self):
        user = User.objects.create_superuser(
            email="owner-admin@example.com",
            full_name="Admin", password="ExampleStrongPassword123!",
        )
        with self.assertRaises(ValidationError):
            request_account_deletion(
                user=user, confirmation="DELETE",
                current_password="ExampleStrongPassword123!",
            )

    def test_mutation_revokes_browser_session(self):
        self.client.force_login(self.user)
        response = self.client.post(
            "/graphql/",
            data=json.dumps({
                "query": "mutation($c:String!,$p:String!){requestMyAccountDeletion(confirmation:$c,currentPassword:$p)}",
                "variables": {"c": "DELETE", "p": "ExampleStrongPassword123!"},
            }),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertNotIn("errors", payload)
        self.assertTrue(payload["data"]["requestMyAccountDeletion"])
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_password_reset_does_not_email_deleted_account(self):
        from accounts.auth_services import request_password_reset

        self._request()
        with patch("accounts.auth_services.send_mail") as send:
            output = request_password_reset(identifier=self.user.email)
        self.assertTrue(output["success"])
        send.assert_not_called()

    def test_deletion_queues_provider_subscription_cancellation_on_commit(self):
        with patch("accounts.tasks.stop_recurring_billing_for_deletion.delay") as enqueue:
            with self.captureOnCommitCallbacks(execute=True):
                row = self._request()
        enqueue.assert_called_once_with(str(row.pk))

    def test_queued_email_and_push_stay_disabled_after_erasure_request(self):
        from notifications.models import Notification
        from notifications.tasks import _email_enabled
        from notifications.services import push_enabled_for_notification

        notification = Notification.objects.create(
            user=self.user, notification_type="payment",
            title="Payment update", body="Existing queued item",
        )
        self._request()
        self.user.refresh_from_db()
        notification.refresh_from_db()
        self.assertFalse(_email_enabled(notification))
        self.assertFalse(push_enabled_for_notification(notification))
