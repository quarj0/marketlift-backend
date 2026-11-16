import time

from django.conf import settings
from django.contrib.auth import login
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts import google_auth, google_native
from accounts.auth_services import create_email_verification
from audit.services import record_audit_event
from marketlift.markets.service import (
    default_country_code,
    normalize_enabled_country_code,
)
from marketlift.security.rate_limit import (
    enforce_identity_rate_limit,
    enforce_rate_limit,
)
from .serializers import serialize_session_user


@method_decorator(never_cache, name="dispatch")
@method_decorator(csrf_protect, name="dispatch")
class GoogleNativeView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        enabled = google_native.configured()
        # Client IDs are public configuration; never expose the Web secret.
        return Response(
            {
                "enabled": enabled,
                "serverClientId": settings.GOOGLE_OAUTH_CLIENT_ID if enabled else None,
            }
        )

    def post(self, request):
        enforce_rate_limit(request, "auth-google-native", limit=10, window=300)
        if getattr(request, "marketlift_session_surface", "") == "admin":
            return Response({"detail": "Use administrator sign-in."}, status=403)
        try:
            if not google_native.configured():
                raise google_auth.GoogleAuthError("unavailable")
            if request.data.get("terms") is not True:
                raise google_auth.GoogleAuthError("terms_required")
            country = normalize_enabled_country_code(
                request.data.get("countryCode") or default_country_code()
            )
            claims = google_native.verify_token(request.data.get("idToken"))
            enforce_identity_rate_limit(
                "auth-google-native-subject", claims["sub"], limit=15, window=300
            )
            user, created, requires_email_code = google_auth.resolve_customer(
                claims=claims, flow={"terms": True, "country_code": country}
            )
            if requires_email_code:
                enforce_identity_rate_limit(
                    "auth-google-email", str(user.pk), limit=5, window=3600
                )
                try:
                    create_email_verification(user=user)
                except Exception as exc:
                    raise google_auth.GoogleAuthError("unavailable") from exc
                request.session["google_pending"] = {
                    "user_id": str(user.pk),
                    "issued_at": int(time.time()),
                    "subject": claims["sub"],
                }
                return Response(
                    {
                        "authenticated": False,
                        "requiresVerification": True,
                        "id": str(user.pk),
                        "user": None,
                    }
                )
            request.session.pop("google_pending", None)
            login(request, user, backend="django.contrib.auth.backends.ModelBackend")
            record_audit_event(
                actor=user,
                action=(
                    "auth.google_native_register"
                    if created
                    else "auth.google_native_login"
                ),
                target=user,
                target_type="user",
                target_label=user.full_name or user.email,
                request=request,
            )
            return Response(
                {
                    "authenticated": True,
                    "requiresVerification": False,
                    "user": serialize_session_user(user),
                }
            )
        except (
            google_auth.GoogleAuthError,
            IntegrityError,
            ValidationError,
            TypeError,
            AttributeError,
        ) as exc:
            code = (
                exc.code if isinstance(exc, google_auth.GoogleAuthError) else "failed"
            )
            return Response(
                {
                    "code": code,
                    "detail": "Google sign-in could not be completed. Try again or use email sign-in.",
                },
                status=503 if code == "unavailable" else 400,
            )
