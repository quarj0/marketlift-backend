"""Native Google ID-token verification; browser authorization-code flow stays separate."""

import time

import requests
from django.conf import settings
from django.core.validators import validate_email
from google.auth.transport.requests import Request
from google.oauth2 import id_token

from accounts.google_auth import GoogleAuthError


def configured():
    return bool(
        settings.GOOGLE_OAUTH_CLIENT_ID and settings.GOOGLE_OAUTH_ANDROID_CLIENT_IDS
    )


def verify_token(token):
    if not configured():
        raise GoogleAuthError("unavailable")
    if not isinstance(token, str) or not 1 <= len(token) <= 16384:
        raise GoogleAuthError()
    try:
        with requests.Session() as transport_session:
            transport = Request(session=transport_session)

            def bounded_request(*args, **kwargs):
                kwargs["timeout"] = 10
                return transport(*args, **kwargs)

            claims = id_token.verify_oauth2_token(
                token, bounded_request, audience=settings.GOOGLE_OAUTH_CLIENT_ID
            )
        # The SDK verifies signature, issuer, audience, iat and exp. Android
        # tokens target the Web/server client ID; azp can identify the Android
        # presenter. Never trust an unverified client-supplied profile or email.
        presenters = {
            settings.GOOGLE_OAUTH_CLIENT_ID,
            *settings.GOOGLE_OAUTH_ANDROID_CLIENT_IDS,
        }
        if (
            claims.get("email_verified") is not True
            or not isinstance(claims.get("sub"), str)
            or not 1 <= len(claims["sub"]) <= 255
            or (claims.get("azp") is not None and claims["azp"] not in presenters)
            or not isinstance(claims.get("exp"), (int, float))
        ):
            raise GoogleAuthError()
        email = claims.get("email")
        if not isinstance(email, str) or len(email) > 254:
            raise GoogleAuthError()
        validate_email(email)
        if claims["exp"] <= time.time():
            raise GoogleAuthError()
        # Google may return the same still-valid ID token when a customer signs
        # in again. Validate it on every exchange; do not persist Google tokens
        # or reject legitimate account-chooser results merely because they were
        # previously used. The endpoint retains CSRF and rate-limit protection.
        return claims
    except GoogleAuthError:
        raise
    except Exception as exc:
        raise GoogleAuthError() from exc
