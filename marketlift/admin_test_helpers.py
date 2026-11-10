"""Test-only admin sessions for fixtures that deliberately call staff GraphQL."""
from types import SimpleNamespace

from django.conf import settings


def admin_info(user):
    """Construct a verified admin-surface request for direct resolver tests."""
    request = SimpleNamespace(
        user=user,
        marketlift_session_surface="admin",
        session={"marketlift_admin_mfa_verified": True},
    )
    return SimpleNamespace(context=request)


def enable_admin_client_session(client, user):
    """Create an authenticated, MFA-completed admin cookie for HTTP tests.

    This only simulates completion of the real administrator login challenge in
    controlled Django tests. It does not relax the production session boundary.
    """
    client.force_login(user)
    session = client.session
    session["marketlift_admin_mfa_verified"] = True
    session.save()
    client.cookies[settings.MARKETLIFT_ADMIN_SESSION_COOKIE_NAME] = session.session_key
