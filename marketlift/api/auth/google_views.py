from urllib.parse import urlencode
import time

from django.conf import settings
from django.contrib.auth import login
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.http import HttpResponseRedirect
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts import google_auth
from accounts.auth_services import create_email_verification
from accounts.models import User
from audit.services import record_audit_event
from marketlift.security.rate_limit import (
    enforce_identity_rate_limit,
    enforce_rate_limit,
)


@method_decorator(never_cache, name="dispatch")
class GoogleStatusView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        return Response({"enabled": google_auth.configured()})


@method_decorator(never_cache, name="dispatch")
@method_decorator(csrf_protect, name="dispatch")
class GoogleStartView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        enforce_rate_limit(request, "auth-google-start", limit=10, window=300)
        if getattr(request, "marketlift_session_surface", "") == "admin":
            return Response({"detail": "Use administrator sign-in."}, status=403)
        from marketlift.markets.service import default_country_code

        try:
            url = google_auth.start_flow(
                session=request.session,
                country_code=request.data.get("countryCode") or default_country_code(),
                return_to=request.data.get("returnTo"),
                terms=request.data.get("terms"),
            )
        except google_auth.GoogleAuthError as exc:
            return Response(
                {"code": exc.code, "detail": "Google sign-in could not start."},
                status=503 if exc.code == "unavailable" else 400,
            )
        except (ValidationError, TypeError, AttributeError):
            return Response({"detail": "Choose an available country."}, status=400)
        return Response({"authorizationUrl": url})


@method_decorator(never_cache, name="dispatch")
class GooglePendingView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        pending = request.session.get("google_pending", {})
        user = None
        if 0 <= time.time() - pending.get("issued_at", 0) <= 900:
            user = User.objects.filter(
                pk=pending.get("user_id"),
                is_active=True,
                suspended_at__isnull=True,
                deactivated_at__isnull=True,
                is_staff=False,
                is_superuser=False,
            ).first()
        if not user:
            return Response({"detail": "Start Google sign-in again."}, status=400)
        return Response(
            {
                "id": str(user.pk),
                "name": user.full_name,
                "email": user.email,
                "requiresVerification": True,
            }
        )


@method_decorator(never_cache, name="dispatch")
class GoogleCallbackView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        enforce_rate_limit(request, "auth-google-callback", limit=15, window=300)
        frontend = settings.MARKETLIFT_FRONTEND_URL.rstrip("/")
        flow = None
        try:
            if getattr(request, "marketlift_session_surface", "") == "admin":
                raise google_auth.GoogleAuthError("admin_login_required")
            flow = google_auth.consume_flow(
                session=request.session, state=request.query_params.get("state")
            )
            if request.query_params.get("error"):
                raise google_auth.GoogleAuthError("cancelled")
            claims = google_auth.exchange_code(
                code=request.query_params.get("code"), flow=flow
            )
            user, created, requires_email_code = google_auth.resolve_customer(
                claims=claims, flow=flow
            )
            if requires_email_code:
                # Google cannot establish present ownership of a non-Workspace,
                # non-Gmail address. Challenge that inbox before issuing a session.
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
                response = HttpResponseRedirect(
                    frontend
                    + "/verify?"
                    + urlencode(
                        {
                            "channel": "email",
                            "google": "1",
                            "returnTo": google_auth.safe_return_to(flow["return_to"]),
                        }
                    )
                )
                response["Referrer-Policy"] = "no-referrer"
                return response
            request.session.pop("google_pending", None)
            login(request, user, backend="django.contrib.auth.backends.ModelBackend")
            record_audit_event(
                actor=user,
                action="auth.google_register" if created else "auth.google_login",
                target=user,
                target_type="user",
                target_label=user.full_name or user.email,
                request=request,
            )
            response = HttpResponseRedirect(
                frontend + google_auth.safe_return_to(flow["return_to"])
            )
        except (google_auth.GoogleAuthError, IntegrityError, ValidationError) as exc:
            # A simultaneous first login may hit a uniqueness constraint: retry
            # with a fresh authorization rather than binding the wrong account.
            code = (
                exc.code if isinstance(exc, google_auth.GoogleAuthError) else "failed"
            )
            params = {"google_error": code}
            if flow:
                params["returnTo"] = google_auth.safe_return_to(flow["return_to"])
            response = HttpResponseRedirect(frontend + "/login?" + urlencode(params))
        # Callback codes must not leak through Referer on the next navigation.
        response["Referrer-Policy"] = "no-referrer"
        return response
