"""Staff roles must remain separate from marketplace and admin sessions."""
from types import SimpleNamespace

from django.test import SimpleTestCase

from marketlift.graphql.auth import require_staff


class AdminSessionScopeTests(SimpleTestCase):
    def fake_info(self, surface, session):
        user = SimpleNamespace(
            is_authenticated=True, is_active=True,
            is_staff=True, is_superuser=False, admin_role="admin",
        )
        request = SimpleNamespace(
            user=user, marketlift_session_surface=surface, session=session,
        )
        return SimpleNamespace(context=SimpleNamespace(request=request))

    def test_marketplace_login_never_authorizes_admin_graphql(self):
        with self.assertRaises(Exception) as error:
            require_staff(self.fake_info("marketplace", {"marketlift_admin_mfa_verified": True}))
        self.assertEqual(error.exception.extensions.get("code"), "ADMIN_SESSION_REQUIRED")

    def test_admin_origin_without_mfa_cannot_access_staff_graphql(self):
        with self.assertRaises(Exception) as error:
            require_staff(self.fake_info("admin", {}))
        self.assertEqual(error.exception.extensions.get("code"), "ADMIN_SESSION_REQUIRED")

    def test_valid_admin_mfa_session_retains_staff_permission(self):
        info = self.fake_info("admin", {"marketlift_admin_mfa_verified": True})
        self.assertTrue(require_staff(info).is_staff)
