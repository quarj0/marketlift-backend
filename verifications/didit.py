"""Didit v3 transport. No identity data, media or provider error bodies are logged.

References: docs.didit.me/standalone-apis/database-validation,
sessions-api/create-session, sessions-api/retrieve-session, integration/webhooks.
"""

from __future__ import annotations

from urllib.parse import urlsplit
from uuid import UUID

import httpx
from django.conf import settings
from django.core.exceptions import ValidationError


class DiditUnavailable(Exception):
    pass


def configured(*, payment=False):
    return bool(
        settings.DIDIT_API_KEY
        and (
            not payment
            or (settings.DIDIT_TIER2_WORKFLOW_ID and settings.DIDIT_WEBHOOK_SECRET)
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
            raise DiditUnavailable("Identity verification is not configured.")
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
        except (httpx.HTTPError, ValueError) as exc:
            raise DiditUnavailable(
                "Identity verification is temporarily unavailable. Please try again later."
            ) from exc

    def check_details(self, *, cpf, name, birth_date, attempt_id):
        first, _, last = name.partition(" ")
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
                    "id_country": "BRA",
                },
            },
        )

    def decision(self, session_id):
        try:
            session_id = str(UUID(session_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValidationError("Invalid verification session.") from exc
        return self._request("GET", f"/v3/session/{session_id}/decision/")
