"""Didit v3 transport. No identity data, media or provider error bodies are logged.

References: docs.didit.me/standalone-apis/database-validation,
sessions-api/create-session, sessions-api/retrieve-session, integration/webhooks.
"""

from __future__ import annotations

import logging
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from django.conf import settings
from django.core.exceptions import ValidationError

logger = logging.getLogger(__name__)
UNAVAILABLE_MESSAGE = (
    "Identity verification is temporarily unavailable. Please try again later."
)


class DiditUnavailable(Exception):
    def __init__(
        self, message=UNAVAILABLE_MESSAGE, *, reason="provider_error", http_status=None
    ):
        super().__init__(message)
        self.reason = reason
        self.http_status = http_status

    @property
    def admin_message(self):
        return {
            "not_configured": "Didit is not configured for this backend. Check DIDIT_API_KEY and DIDIT_ENVIRONMENT in Coolify.",
            "authentication": "Didit rejected this backend's API key (HTTP 401). Check the key configured in Coolify.",
            "permission": "Didit denied access (HTTP 403). Check this application's API permissions, environment and account access in Didit.",
            "session_missing": "Didit could not find this verification session (HTTP 404). Check that the API key belongs to the same Didit application and Sandbox/Live mode used for the original verification.",
            "rate_limit": "Didit's request limit was reached (HTTP 429). Wait briefly before refreshing again.",
            "timeout": "The request to Didit timed out. Try refreshing again shortly; check backend connectivity if it continues.",
            "connection": "This backend could not connect to Didit. Check its outbound network and TLS connectivity.",
            "invalid_response": "Didit returned an unreadable verification result. Try again; check backend logs if it continues.",
            "request_rejected": "Didit rejected the verification refresh request. Check the sanitized HTTP status in the backend logs.",
        }.get(self.reason, UNAVAILABLE_MESSAGE)


def configured(*, payment=False, country_code="BR"):
    workflow = (
        getattr(settings, "DIDIT_GH_WORKFLOW_ID", "")
        if country_code == "GH"
        else settings.DIDIT_TIER2_WORKFLOW_ID
    )
    return bool(
        settings.DIDIT_API_KEY
        and (
            not payment
            or (workflow and settings.DIDIT_WEBHOOK_SECRET)
        )
        # Staging deliberately uses production-strength cookie/HTTPS defaults,
        # but its isolated database may use Didit's sandbox for acceptance tests.
        and (
            not settings.IS_PRODUCTION
            or settings.MARKETLIFT_ENV == "staging"
            or settings.DIDIT_ENVIRONMENT == "live"
        )
        and settings.DIDIT_ENVIRONMENT in {"sandbox", "live"}
    )


def safe_session_url(value):
    if not isinstance(value, str) or len(value) > 1000:
        return ""
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme == "https"
            and parsed.hostname == "verify.didit.me"
            and parsed.port in (None, 443)
            and not parsed.username
            and not parsed.password
        ):
            return value
    except ValueError:
        pass
    return ""


class DiditClient:
    def _request(self, method, path, **kwargs):
        if not configured():
            raise DiditUnavailable(
                "Identity verification is not configured.", reason="not_configured"
            )
        try:
            with httpx.Client(timeout=6, follow_redirects=False) as client:
                response = client.request(
                    method,
                    "https://verification.didit.me" + path,
                    headers={"x-api-key": settings.DIDIT_API_KEY},
                    **kwargs,
                )
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, dict):
                    raise ValueError("Unexpected response")
                return data
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            reason = {
                401: "authentication",
                403: "permission",
                404: "session_missing",
                429: "rate_limit",
            }.get(status, "provider_error" if status >= 500 else "request_rejected")
            self._log_failure(method, path, reason, status)
            raise DiditUnavailable(reason=reason, http_status=status) from exc
        except (httpx.HTTPError, ValueError) as exc:
            reason = (
                "timeout"
                if isinstance(exc, httpx.TimeoutException)
                else (
                    "connection"
                    if isinstance(exc, httpx.HTTPError)
                    else "invalid_response"
                )
            )
            self._log_failure(method, path, reason)
            raise DiditUnavailable(reason=reason) from exc

    @staticmethod
    def _log_failure(method, path, reason, status=None):
        operation = (
            "database_validation"
            if path == "/v3/database-validation/"
            else "create_session" if method == "POST" else "retrieve_session"
        )
        # Never log URLs/session IDs, API keys, request payloads or response bodies.
        logger.warning(
            "Didit request failed operation=%s reason=%s http_status=%s",
            operation,
            reason,
            status,
        )

    def check_details(
        self, *, cpf, name, birth_date, attempt_id, first_name="", last_name=""
    ):
        first, _, last = name.partition(" ")
        if first_name and last_name:
            first, last = first_name, last_name
        fields = {
            "issuing_state": "BRA",
            "services": '["bra_cpf"]',
            "identification_number": cpf,
            "first_name": first,
            "last_name": last,
            "date_of_birth": birth_date.isoformat(),
            "consent": "true",
            "save_api_request": "true",
            "vendor_data": str(attempt_id),
            "no_match_action": "DECLINE",
            "partial_match_action": "DECLINE",
        }
        return self._request(
            "POST",
            "/v3/database-validation/",
            files={key: (None, value) for key, value in fields.items()},
        )

    def create_session(self, attempt):
        first, _, last = attempt.legal_name.partition(" ")
        if attempt.first_name and attempt.last_name:
            first, last = attempt.first_name, attempt.last_name
        return self._request(
            "POST",
            "/v3/session/",
            json={
                "workflow_id": attempt.workflow_id,
                "vendor_data": str(attempt.id),
                "callback": settings.MARKETLIFT_FRONTEND_URL.rstrip("/")
                + "/selling/verification?verification_return=1",
                "callback_method": "both",
                "expected_details": {
                    "first_name": first,
                    "last_name": last,
                    "date_of_birth": attempt.birth_date.isoformat(),
                    "id_country": (
                        "GHA" if attempt.identity_country_code == "GH" else "BRA"
                    ),
                },
            },
        )

    def decision(self, session_id):
        try:
            session_id = str(UUID(session_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValidationError("Invalid verification session.") from exc
        return self._request("GET", f"/v3/session/{session_id}/decision/")
