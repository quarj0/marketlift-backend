"""Google OpenID Connect authorization-code flow for marketplace customers."""

import hashlib
import hmac
import secrets
import time
from base64 import urlsafe_b64encode
from urllib.parse import unquote, urlencode, urlsplit

import httpx
import requests
from django.conf import settings
from django.core.cache import cache
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone
from google.auth.transport.requests import Request
from google.oauth2 import id_token

from accounts.models import GoogleIdentity, User
from marketlift.markets.service import normalize_enabled_country_code
from platform_settings.models import PlatformConfiguration

FLOW_KEY = "google_oauth"
FLOW_TTL = 600
AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"


class GoogleAuthError(Exception):
    def __init__(self, code="failed"):
        self.code = code
        super().__init__(code)


def configured():
    if not all(
        (
            settings.GOOGLE_OAUTH_CLIENT_ID,
            settings.GOOGLE_OAUTH_CLIENT_SECRET,
            settings.GOOGLE_OAUTH_REDIRECT_URI,
        )
    ):
        return False
    try:
        uri = urlsplit(settings.GOOGLE_OAUTH_REDIRECT_URI)
        frontend = urlsplit(settings.MARKETLIFT_FRONTEND_URL)
        for url in (uri, frontend):
            if (
                not url.hostname
                or url.username
                or url.password
                or url.query
                or url.fragment
            ):
                return False
            if url.scheme != "https" and not (
                not settings.IS_PRODUCTION
                and url.scheme == "http"
                and url.hostname in {"localhost", "127.0.0.1", "::1"}
            ):
                return False
        return uri.path == "/api/v1/auth/google/callback/"
    except ValueError:
        return False


def safe_return_to(value):
    if not isinstance(value, str) or len(value) > 2000:
        return "/account"
    # Reject browser URL normalization tricks as well as protocol-relative URLs.
    decoded = unquote(value)
    if (
        not decoded.startswith("/")
        or decoded.startswith("//")
        or "\\" in decoded
        or any(ord(char) < 32 or ord(char) == 127 for char in decoded)
    ):
        return "/account"
    return value


def start_flow(*, session, country_code, return_to, terms):
    if not configured():
        raise GoogleAuthError("unavailable")
    if terms is not True:
        raise GoogleAuthError("terms_required")
    country_code = normalize_enabled_country_code(country_code)
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    session[FLOW_KEY] = {
        "state": state,
        "nonce": nonce,
        "verifier": verifier,
        "issued_at": int(time.time()),
        "country_code": country_code,
        "return_to": safe_return_to(return_to),
        "terms": True,
    }
    challenge = (
        urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return (
        AUTHORIZE_URL
        + "?"
        + urlencode(
            {
                "client_id": settings.GOOGLE_OAUTH_CLIENT_ID,
                "redirect_uri": settings.GOOGLE_OAUTH_REDIRECT_URI,
                "response_type": "code",
                "scope": "openid email profile",
                "state": state,
                "nonce": nonce,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "prompt": "select_account",
            }
        )
    )


def consume_flow(*, session, state):
    flow = session.get(FLOW_KEY)
    if (
        not isinstance(flow, dict)
        or not isinstance(state, str)
        or not hmac.compare_digest(flow.get("state", "").encode(), state.encode())
        or not 0 <= time.time() - flow.get("issued_at", 0) <= FLOW_TTL
    ):
        raise GoogleAuthError("expired")
    session.pop(FLOW_KEY, None)
    # Atomic claim also prevents two concurrent callbacks consuming one flow.
    try:
        claimed = cache.add(
            "ml:google:used:" + hashlib.sha256(state.encode()).hexdigest(),
            True,
            timeout=FLOW_TTL,
        )
    except Exception as exc:
        raise GoogleAuthError("unavailable") from exc
    if not claimed:
        raise GoogleAuthError("expired")
    return flow


def exchange_code(*, code, flow):
    if not configured() or not isinstance(code, str) or not code or len(code) > 4096:
        raise GoogleAuthError()
    try:
        response = httpx.post(
            TOKEN_URL,
            data={
                "client_id": settings.GOOGLE_OAUTH_CLIENT_ID,
                "client_secret": settings.GOOGLE_OAUTH_CLIENT_SECRET,
                "redirect_uri": settings.GOOGLE_OAUTH_REDIRECT_URI,
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": flow["verifier"],
            },
            timeout=10,
            follow_redirects=False,
        )
        response.raise_for_status()
        token = response.json().get("id_token")
        if not isinstance(token, str) or not token:
            raise GoogleAuthError()
        with requests.Session() as transport_session:
            transport = Request(session=transport_session)

            def bounded_request(*args, **kwargs):
                kwargs["timeout"] = 10
                return transport(*args, **kwargs)

            claims = id_token.verify_oauth2_token(
                token, bounded_request, audience=settings.GOOGLE_OAUTH_CLIENT_ID
            )
        # The SDK verifies Google's signature, issuer, expiry and audience.
        if (
            not isinstance(claims.get("nonce"), str)
            or not hmac.compare_digest(claims["nonce"], flow["nonce"])
            or claims.get("email_verified") is not True
            or not isinstance(claims.get("sub"), str)
            or not 1 <= len(claims["sub"]) <= 255
            or (claims.get("azp") and claims["azp"] != settings.GOOGLE_OAUTH_CLIENT_ID)
        ):
            raise GoogleAuthError()
        email = claims.get("email")
        if not isinstance(email, str) or len(email) > 254:
            raise GoogleAuthError()
        validate_email(email)
        return claims
    except GoogleAuthError:
        raise
    except Exception as exc:
        # Never expose provider responses, tokens or client secrets in logs/errors.
        raise GoogleAuthError() from exc


def _ensure_customer(user):
    # Staff and superusers are also regular marketplace users. Marketplace
    # sign-in never grants administrator permissions; the dedicated admin
    # console's MFA session remains required for staff GraphQL actions.
    if not user.is_active or user.suspended_at or user.deactivated_at:
        raise GoogleAuthError("account_unavailable")


def authoritative_email(claims):
    return claims["email"].strip().lower().endswith("@gmail.com") or bool(
        claims.get("hd")
    )


@transaction.atomic
def resolve_customer(*, claims, flow):
    identity = GoogleIdentity.objects.filter(subject=claims["sub"]).first()
    if identity:
        user = User.objects.select_for_update().get(pk=identity.user_id)
        _ensure_customer(user)
        return user, False, not bool(user.email_verified_at)

    email = claims["email"].strip().lower()
    matches = list(User.objects.select_for_update().filter(email__iexact=email)[:2])
    if matches:
        user = matches[0]
        _ensure_customer(user)
        # Google is authoritative for Gmail and verified Workspace domains only.
        # Third-party addresses can have changed owners since Google verified them.
        if len(matches) != 1 or GoogleIdentity.objects.filter(user=user).exists():
            raise GoogleAuthError("existing_account")
        if authoritative_email(claims) and user.email_verified_at:
            GoogleIdentity.objects.create(user=user, subject=claims["sub"])
            return user, False, False
        # Never bind an unverified account that may already contain an attacker's
        # password. A verified existing account can link after proving inbox access.
        if not user.email_verified_at and user.has_usable_password():
            raise GoogleAuthError("existing_account")
        return user, False, True

    if not PlatformConfiguration.load().allow_new_registrations:
        raise GoogleAuthError("registration_closed")
    if flow.get("terms") is not True:
        raise GoogleAuthError("terms_required")
    country_code = normalize_enabled_country_code(flow["country_code"])
    name = claims.get("name")
    full_name = name.strip()[:160] if isinstance(name, str) else ""
    if not full_name:
        full_name = email.split("@", 1)[0][:160]
    user = User.objects.create_user(
        email=email,
        full_name=full_name,
        password=None,
        country_code=country_code,
        is_active=True,
        email_verified_at=timezone.now() if authoritative_email(claims) else None,
        terms_accepted_at=timezone.now(),
    )
    if user.email_verified_at:
        GoogleIdentity.objects.create(user=user, subject=claims["sub"])
    # Defer non-authoritative subject binding until the inbox code succeeds.
    # Otherwise a stale Google email could pre-hijack a future password account.
    return user, True, not bool(user.email_verified_at)
