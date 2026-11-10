"""Voluntary deactivation is not deletion or an unverified registration."""
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from accounts.graphql.mappers import admin_user_to_type
from accounts.models import User
from accounts.services import deactivate_account, reactivate_account
from marketlift.graphql.admin_pages import filter_status
from sellers.models import SellerProfile


class DeactivatedSellerAccountTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="seller-lifecycle@example.com",
            phone="+233241000001",
            full_name="Example Ghana Seller",
            password="StrongPassword123!",
            country_code="GH",
            email_verified_at=timezone.now(),
        )
        self.seller = SellerProfile.objects.create(
            user=self.user, display_name="Example Ghana Seller", country_code="GH",
        )
        self.admin = User.objects.create_superuser(
            email="account-support-admin@example.com",
            full_name="Account Support Admin",
            password="StrongPassword123!",
        )

    def test_voluntary_deactivation_is_not_pending_or_suspension(self):
        deactivate_account(user=self.user, reason="Taking a break")
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertIsNotNone(self.user.deactivated_at)
        self.assertIsNone(self.user.suspended_at)
        self.assertTrue(admin_user_to_type(self.user).deactivated)
        self.assertEqual(
            list(filter_status(User.objects.all(), "users", "deactivated")
                 .values_list("pk", flat=True)),
            [self.user.pk],
        )
        self.assertFalse(
            filter_status(User.objects.all(), "users", "pending")
            .filter(pk=self.user.pk).exists()
        )
        self.assertTrue(SellerProfile.objects.filter(pk=self.seller.pk).exists())
        # Identifiers remain reserved; an entirely new account must not
        # silently duplicate a seller's historical payments and identity.
        self.assertTrue(User.objects.filter(email=self.user.email, phone=self.user.phone).exists())

    def test_reactivation_restores_same_account_and_seller(self):
        deactivate_account(user=self.user, reason="Temporary closure")
        old_id, old_seller_id = self.user.pk, self.seller.pk
        restored = reactivate_account(
            user=self.user, actor=self.admin, reason="Owner verified through support"
        )
        self.assertEqual(restored.pk, old_id)
        self.assertEqual(restored.seller_profile.pk, old_seller_id)
        self.assertTrue(restored.is_active)
        self.assertIsNone(restored.deactivated_at)
        self.assertEqual(restored.deactivation_reason, "")
        self.assertFalse(admin_user_to_type(restored).deactivated)

    def test_unverified_pending_signup_cannot_be_restored_by_admin(self):
        pending = User.objects.create_user(
            email="pending-signup@example.com",
            phone="+233241000002",
            full_name="Unverified Customer",
            password="StrongPassword123!",
            is_active=False,
        )
        self.assertIsNone(pending.deactivated_at)
        self.assertIsNone(pending.suspended_at)
        self.assertTrue(
            filter_status(User.objects.all(), "users", "pending")
            .filter(pk=pending.pk).exists()
        )
        with self.assertRaises(ValidationError):
            reactivate_account(
                user=pending, actor=self.admin, reason="Accidental admin restore"
            )
        pending.refresh_from_db()
        self.assertFalse(pending.is_active)

        # Suspension followed by an admin restore is not a substitute for
        # proving ownership of the original registration email.
        pending.suspended_at = timezone.now()
        pending.save(update_fields=("suspended_at", "updated_at"))
        with self.assertRaises(ValidationError):
            reactivate_account(
                user=pending, actor=self.admin, reason="Still not email verified"
            )
        pending.refresh_from_db()
        self.assertFalse(pending.is_active)
