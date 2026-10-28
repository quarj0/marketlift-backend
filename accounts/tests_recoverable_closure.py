"""Owner deletion is recoverable; only an explicit erasure request can start purge review."""
import json
import re
from unittest.mock import patch

from django.contrib.auth import authenticate
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from accounts.deletion import request_account_deletion, review_due_account_deletions
from accounts.models import (
    AccountDeletionRequest, AccountRecoveryChallenge, User,
)
from accounts.recovery import (
    CLOSED_BY_OWNER, close_account, request_account_recovery,
    confirm_account_recovery,
)
from sellers.models import SellerProfile
from accounts.services import reactivate_account
from datetime import timedelta


class RecoverableClosureTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="ghana-closure@example.com", phone="+233241000123",
            full_name="Ghana Seller", password="ValidStrongPassword123!",
            country_code="GH", bio="Keep this profile content",
            email_verified_at=timezone.now(),
        )
        self.seller = SellerProfile.objects.create(
            user=self.user, display_name="Seller GH",
            country_code="GH", bio="Keep storefront content",
            public_phone="+233241000123",
        )

    def close(self, user=None):
        return close_account(
            user=user or self.user, confirmation="DELETE",
            current_password="ValidStrongPassword123!",
        )

    def test_closure_preserves_details_and_is_not_an_erasure_request(self):
        self.close()
        self.user.refresh_from_db()
        self.seller.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertEqual(self.user.deactivation_reason, CLOSED_BY_OWNER)
        self.assertEqual(self.user.phone, "+233241000123")
        self.assertEqual(self.user.bio, "Keep this profile content")
        self.assertEqual(self.seller.bio, "Keep storefront content")
        self.assertFalse(self.seller.is_suspended)
        self.assertFalse(AccountDeletionRequest.objects.exists())
        self.assertIsNone(authenticate(
            email=self.user.email, password="ValidStrongPassword123!",
        ))

    def test_closure_requires_password_and_explicit_confirmation(self):
        with self.assertRaises(ValidationError):
            close_account(user=self.user, confirmation="delete",
                          current_password="ValidStrongPassword123!")
        with self.assertRaises(ValidationError):
            close_account(user=self.user, confirmation="DELETE",
                          current_password="wrong")
        self.assertTrue(User.objects.get(pk=self.user.pk).is_active)

    def test_restore_uses_one_time_verified_email_code(self):
        self.close()
        with patch("accounts.recovery.send_mail") as mail:
            assert request_account_recovery(identifier=self.user.email)["success"]
        self.assertEqual(mail.call_count, 1)
        code = re.search(r"\b[0-9]{6}\b", mail.call_args.args[1]).group(0)
        self.assertTrue(confirm_account_recovery(
            identifier=self.user.email, code=code,
        ))
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertIsNone(self.user.deactivated_at)
        self.assertEqual(self.user.deactivation_reason, "")
        self.assertEqual(self.user.pk, self.seller.user_id)
        self.assertEqual(self.user.bio, "Keep this profile content")
        with self.assertRaises(ValidationError):
            confirm_account_recovery(identifier=self.user.email, code=code)

    def test_failed_codes_consume_attempts_and_eventually_lock_code(self):
        self.close()
        with patch("accounts.recovery.send_mail") as mail:
            request_account_recovery(identifier=self.user.email)
        good = re.search(r"\b[0-9]{6}\b", mail.call_args.args[1]).group(0)
        bad = "000000" if good != "000000" else "999999"
        for _ in range(5):
            with self.assertRaises(ValidationError):
                confirm_account_recovery(identifier=self.user.email, code=bad)
        challenge = AccountRecoveryChallenge.objects.get(user=self.user)
        self.assertEqual(challenge.attempts, 5)
        self.assertIsNotNone(challenge.consumed_at)
        with self.assertRaises(ValidationError):
            confirm_account_recovery(identifier=self.user.email, code=good)
        self.assertFalse(User.objects.get(pk=self.user.pk).is_active)

    def test_unknown_active_and_unverified_accounts_get_generic_recovery_result(self):
        with patch("accounts.recovery.send_mail") as mail:
            self.assertEqual(request_account_recovery(identifier=self.user.email),
                             {"success": True})
            self.assertEqual(request_account_recovery(identifier="missing@example.com"),
                             {"success": True})
        mail.assert_not_called()
        self.assertFalse(AccountRecoveryChallenge.objects.exists())

    def test_erasure_request_is_distinct_and_blocks_recovery(self):
        request_account_deletion(
            user=self.user, confirmation="DELETE",
            current_password="ValidStrongPassword123!",
        )
        self.assertTrue(AccountDeletionRequest.objects.filter(user=self.user).exists())
        with patch("accounts.recovery.send_mail") as mail:
            request_account_recovery(identifier=self.user.email)
        mail.assert_not_called()
        with self.assertRaises(ValidationError):
            confirm_account_recovery(identifier=self.user.email, code="123456")

    def test_passwordless_google_customer_can_close_and_recover(self):
        user = User.objects.create_user(
            email="google-gh@example.com", password=None,
            country_code="GH", full_name="Google User",
            email_verified_at=timezone.now(),
        )
        self.assertTrue(close_account(user=user, confirmation="DELETE"))
        with patch("accounts.recovery.send_mail") as mail:
            request_account_recovery(identifier=user.email)
        code = re.search(r"\b[0-9]{6}\b", mail.call_args.args[1]).group(0)
        self.assertTrue(confirm_account_recovery(identifier=user.email, code=code))

    def test_staff_cannot_restore_closed_account_without_owner_email_proof(self):
        self.close()
        admin = User.objects.create_superuser(
            email="verified-staff@example.com", full_name="Staff",
            password="ValidStrongPassword123!",
        )
        self.user.refresh_from_db()
        with self.assertRaisesMessage(ValidationError, "verified email recovery"):
            reactivate_account(user=self.user, actor=admin, reason="Support request")
        self.assertFalse(User.objects.get(pk=self.user.pk).is_active)

    def test_expired_code_and_suspension_cannot_restore_account(self):
        self.close()
        with patch("accounts.recovery.send_mail") as mail:
            request_account_recovery(identifier=self.user.email)
        code = re.search(r"\\b[0-9]{6}\\b", mail.call_args.args[1]).group(0)
        AccountRecoveryChallenge.objects.filter(user=self.user).update(
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        with self.assertRaises(ValidationError):
            confirm_account_recovery(identifier=self.user.email, code=code)
        self.user.refresh_from_db()
        self.user.suspended_at = timezone.now()
        self.user.save(update_fields=("suspended_at", "updated_at"))
        with patch("accounts.recovery.send_mail") as mail:
            request_account_recovery(identifier=self.user.email)
        mail.assert_not_called()
        self.assertFalse(User.objects.get(pk=self.user.pk).is_active)

    def test_erasure_review_never_automatically_reviews_closed_account(self):
        self.close()
        self.assertEqual(review_due_account_deletions()["reviewed"], 0)
        self.assertFalse(AccountDeletionRequest.objects.exists())

    def test_closure_queues_billing_cancellation_only_after_commit(self):
        with patch("accounts.tasks.stop_recurring_billing_for_closed_account.delay") as enqueue:
            with self.captureOnCommitCallbacks(execute=True):
                self.close()
        enqueue.assert_called_once_with(str(self.user.pk))

    def test_owner_closure_graphql_signs_out_browser(self):
        self.client.force_login(self.user)
        response = self.client.post(
            "/graphql/",
            data=json.dumps({
                "query": 'mutation { closeMyAccount(confirmation:"DELETE", currentPassword:"ValidStrongPassword123!") }'
            }), content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertNotIn("errors", body)
        self.assertTrue(body["data"]["closeMyAccount"])
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_recovery_http_is_enumeration_safe(self):
        response = self.client.post(
            "/api/v1/auth/account-recovery/request/",
            data=json.dumps({"email": "missing@example.com"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["success"])
        response = self.client.post(
            "/api/v1/auth/account-recovery/confirm/",
            data=json.dumps({"email": "missing@example.com", "code": "123456"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
