import copy
import hashlib
import json
import time
from base64 import urlsafe_b64encode
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from google.auth import crypt, jwt

from accounts import google_auth
from accounts.models import GoogleIdentity, User
from accounts.auth_services import create_email_verification, verify_email_code
from django.core.exceptions import ValidationError
from platform_settings.models import PlatformConfiguration
from sellers.models import SellerProfile

GOOGLE_SETTINGS = {
    "GOOGLE_OAUTH_CLIENT_ID": "test-client.apps.googleusercontent.com",
    "GOOGLE_OAUTH_CLIENT_SECRET": "test-secret",
    "GOOGLE_OAUTH_REDIRECT_URI": "https://api-dev.marketlift.com.br/api/v1/auth/google/callback/",
    "MARKETLIFT_FRONTEND_URL": "https://dev.marketlift.com.br",
    "MARKETLIFT_ADMIN_SESSION_ORIGINS": ["https://dash-dev.marketlift.com.br"],
    "CACHES": {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
}
START = "/api/v1/auth/google/start/"
CALLBACK = "/api/v1/auth/google/callback/"


def claims(**overrides):
    return {
        "sub": "google-subject-1",
        "email": "buyer@gmail.com",
        "name": "Google Buyer",
        "email_verified": True,
        **overrides,
    }


@override_settings(**GOOGLE_SETTINGS)
class GoogleFlowTests(TestCase):
    def setUp(self):
        cache.clear()

    def start(self, **overrides):
        response = self.client.post(
            START,
            {
                "countryCode": "BR",
                "returnTo": "/selling?tab=items",
                "terms": True,
                **overrides,
            },
            content_type="application/json",
            HTTP_ORIGIN="https://dev.marketlift.com.br",
        )
        self.assertEqual(response.status_code, 200, response.content)
        return self.client.session[google_auth.FLOW_KEY]

    def callback(self, flow, **query):
        return self.client.get(
            CALLBACK, {"state": flow["state"], "code": "provider-code", **query}
        )

    def customer(self, **overrides):
        return User.objects.create_user(
            email="buyer@gmail.com",
            full_name="Existing Buyer",
            password="StrongPassword123!",
            email_verified_at=timezone.now(),
            **overrides,
        )

    def test_start_uses_pkce_nonce_and_session_bound_state(self):
        flow = self.start()
        # Starting again overwrites the pending flow instead of reusing its nonce.
        response = self.client.post(
            START, {"countryCode": "BR", "terms": True}, content_type="application/json"
        )
        current = self.client.session[google_auth.FLOW_KEY]
        self.assertNotEqual(flow["state"], current["state"])
        url = urlsplit(response.json()["authorizationUrl"])
        params = parse_qs(url.query)
        self.assertEqual(url.netloc, "accounts.google.com")
        self.assertEqual(params["scope"], ["openid email profile"])
        self.assertEqual(params["nonce"], [current["nonce"]])
        expected = (
            urlsafe_b64encode(hashlib.sha256(current["verifier"].encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        self.assertEqual(params["code_challenge"], [expected])
        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.assertNotIn(current["verifier"], response.content.decode())

    def test_start_requires_csrf_and_terms(self):
        browser = Client(enforce_csrf_checks=True)
        self.assertEqual(browser.post(START, {"terms": True}).status_code, 403)
        token = browser.get("/api/v1/auth/csrf/").json()["csrfToken"]
        response = browser.post(
            START,
            {"countryCode": "BR", "terms": True},
            content_type="application/json",
            HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.client.post(
                START, {"terms": False}, content_type="application/json"
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                START, {"terms": "true"}, content_type="application/json"
            ).status_code,
            400,
        )

    def test_unconfigured_is_hidden_and_cannot_start(self):
        with override_settings(GOOGLE_OAUTH_CLIENT_SECRET=""):
            self.assertEqual(
                self.client.get("/api/v1/auth/google/").json(), {"enabled": False}
            )
            self.assertEqual(self.client.post(START, {"terms": True}).status_code, 503)

    def test_config_rejects_insecure_production_and_incorrect_callback(self):
        self.assertTrue(google_auth.configured())
        with override_settings(
            IS_PRODUCTION=True,
            GOOGLE_OAUTH_REDIRECT_URI="http://localhost:8000/api/v1/auth/google/callback/",
        ):
            self.assertFalse(google_auth.configured())
        with override_settings(
            GOOGLE_OAUTH_REDIRECT_URI="https://api-dev.marketlift.com.br/another/"
        ):
            self.assertFalse(google_auth.configured())

    def test_admin_surface_and_unknown_country_rejected(self):
        response = self.client.post(
            START, {"terms": True}, HTTP_ORIGIN="https://dash-dev.marketlift.com.br"
        )
        self.assertEqual(response.status_code, 403)
        response = self.client.post(START, {"terms": True, "countryCode": "XX"})
        self.assertEqual(response.status_code, 400)

    def test_redirect_normalization_rejects_external_and_browser_tricks(self):
        for value in [
            "https://attacker.invalid",
            "//attacker.invalid",
            "/\\attacker.invalid",
            "/%5cattacker.invalid",
            "/%2fattacker.invalid",
            "/\n/attacker.invalid",
            "/%0a/attacker.invalid",
        ]:
            with self.subTest(value=value):
                self.assertEqual(google_auth.safe_return_to(value), "/account")
        self.assertEqual(
            google_auth.safe_return_to("/selling?tab=items"), "/selling?tab=items"
        )

    @patch("accounts.google_auth.exchange_code")
    def test_bad_state_expiry_and_missing_browser_binding_never_exchange_code(
        self, exchange
    ):
        flow = self.start()
        self.assertIn(
            "google_error=expired", self.callback(flow, state="wrong")["Location"]
        )
        self.assertIn(google_auth.FLOW_KEY, self.client.session)
        session = self.client.session
        flow["issued_at"] = int(time.time()) - 601
        session[google_auth.FLOW_KEY] = flow
        session.save()
        self.assertIn("google_error=expired", self.callback(flow)["Location"])
        self.assertIn(
            "google_error=expired",
            Client().get(CALLBACK, {"state": flow["state"], "code": "code"})[
                "Location"
            ],
        )
        exchange.assert_not_called()

    @patch("accounts.google_auth.exchange_code", return_value=claims())
    def test_new_google_customer_gets_normal_session_without_seller_badge(
        self, exchange
    ):
        flow = self.start()
        old_session = self.client.session.session_key
        response = self.callback(flow)
        self.assertEqual(
            response["Location"], "https://dev.marketlift.com.br/selling?tab=items"
        )
        self.assertEqual(response["Referrer-Policy"], "no-referrer")
        self.assertIn("no-store", response["Cache-Control"])
        user = GoogleIdentity.objects.get(subject="google-subject-1").user
        self.assertTrue(user.is_active)
        self.assertTrue(user.email_verified_at)
        self.assertTrue(user.terms_accepted_at)
        self.assertFalse(user.has_usable_password())
        self.assertIsNone(user.phone)
        self.assertFalse(SellerProfile.objects.filter(user=user).exists())
        self.assertNotEqual(old_session, self.client.session.session_key)
        session = self.client.get("/api/v1/auth/session/").json()
        self.assertEqual(session["user"]["id"], str(user.pk))
        self.assertFalse(session["user"]["isStaff"])
        self.assertNotIn(google_auth.FLOW_KEY, self.client.session)
        self.assertIn("google_error=expired", self.callback(flow)["Location"])
        self.assertEqual(exchange.call_count, 1)

    def test_flow_atomic_claim_rejects_concurrent_replay(self):
        flow = self.start()
        first, second = {google_auth.FLOW_KEY: copy.deepcopy(flow)}, {
            google_auth.FLOW_KEY: copy.deepcopy(flow)
        }
        google_auth.consume_flow(session=first, state=flow["state"])
        with self.assertRaises(google_auth.GoogleAuthError):
            google_auth.consume_flow(session=second, state=flow["state"])

    @patch("accounts.google_auth.exchange_code", return_value=claims())
    def test_provider_cancellation_does_not_create_account(self, exchange):
        flow = self.start()
        response = self.callback(flow, error="access_denied")
        self.assertIn("google_error=cancelled", response["Location"])
        self.assertEqual(User.objects.count(), 0)
        exchange.assert_not_called()

    @patch("accounts.google_auth.exchange_code", return_value=claims())
    def test_verified_gmail_links_existing_account_and_preserves_seller(self, exchange):
        user = self.customer()
        seller = SellerProfile.objects.create(user=user)
        self.callback(self.start())
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(GoogleIdentity.objects.get().user_id, user.pk)
        self.assertEqual(
            self.client.get("/api/v1/auth/session/").json()["user"]["sellerProfile"][
                "sellerId"
            ],
            str(seller.pk),
        )
        user.refresh_from_db()
        self.assertEqual(user.full_name, "Existing Buyer")

    @patch("accounts.google_auth.exchange_code", return_value=claims())
    def test_unverified_existing_account_cannot_be_linked(self, exchange):
        user = self.customer()
        user.email_verified_at = None
        user.save()
        self.assertIn(
            "google_error=existing_account", self.callback(self.start())["Location"]
        )
        self.assertFalse(GoogleIdentity.objects.exists())

    @patch(
        "accounts.google_auth.exchange_code",
        return_value=claims(email="buyer@example.com"),
    )
    def test_non_authoritative_email_requires_inbox_proof_to_link_existing_account(
        self, exchange
    ):
        user = self.customer()
        user.email = "buyer@example.com"
        user.save()
        self.assertIn("/verify?", self.callback(self.start())["Location"])
        self.assertFalse(GoogleIdentity.objects.exists())

    @patch(
        "accounts.google_auth.exchange_code",
        return_value=claims(email="buyer@example.com", hd="example.com"),
    )
    def test_verified_workspace_can_link(self, exchange):
        user = self.customer()
        user.email = "buyer@example.com"
        user.save()
        self.callback(self.start())
        self.assertEqual(GoogleIdentity.objects.get().user_id, user.pk)

    @patch("accounts.google_auth.exchange_code", return_value=claims())
    def test_suspended_deactivated_and_inactive_accounts_rejected(self, exchange):
        user = self.customer()
        for fields in [
            dict(suspended_at=timezone.now()),
            dict(deactivated_at=timezone.now()),
            dict(is_active=False),
        ]:
            with self.subTest(fields=fields):
                User.objects.filter(pk=user.pk).update(**fields)
                response = self.callback(self.start())
                self.assertIn("google_error=", response["Location"])
                self.assertFalse(GoogleIdentity.objects.exists())
                User.objects.filter(pk=user.pk).update(
                    suspended_at=None,
                    deactivated_at=None,
                    is_active=True,
                )

    @patch("accounts.google_auth.exchange_code", return_value=claims())
    def test_staff_marketplace_google_login_keeps_roles_without_admin_access(self, exchange):
        user = self.customer(is_staff=True, admin_role="admin")
        response = self.callback(self.start())
        self.assertEqual(
            response["Location"], "https://dev.marketlift.com.br/selling?tab=items"
        )
        current = self.client.get("/api/v1/auth/session/").json()["user"]
        self.assertEqual(current["id"], str(user.pk))
        self.assertTrue(current["isStaff"])

        # Being logged in as staff on the MARKETPLACE surface cannot run
        # privileged admin queries without a separate admin MFA session.
        response = self.client.post(
            "/graphql/",
            json.dumps({"query": "query { adminUsers { id } }"}),
            content_type="application/json",
            HTTP_ORIGIN="https://dev.marketlift.com.br",
        )
        self.assertIn("errors", response.json())
        self.assertIn("ADMIN_SESSION_REQUIRED", str(response.json()["errors"]))

    @patch("accounts.google_auth.exchange_code", return_value=claims())
    def test_superuser_can_use_marketplace_google_login_without_admin_session(self, exchange):
        user = self.customer(is_staff=True, is_superuser=True, admin_role="super_admin")
        self.callback(self.start())
        current = self.client.get("/api/v1/auth/session/").json()["user"]
        self.assertTrue(current["isSuperuser"])
        self.assertEqual(current["id"], str(user.pk))

    @patch("accounts.google_auth.exchange_code", return_value=claims())
    def test_registration_gate_blocks_new_users_but_allows_existing(self, exchange):
        config = PlatformConfiguration.load()
        config.allow_new_registrations = False
        config.save()
        self.assertIn(
            "google_error=registration_closed", self.callback(self.start())["Location"]
        )
        user = self.customer()
        GoogleIdentity.objects.create(user=user, subject="google-subject-1")
        self.assertEqual(
            self.callback(self.start())["Location"],
            "https://dev.marketlift.com.br/selling?tab=items",
        )

    @patch(
        "accounts.google_auth.exchange_code",
        return_value=claims(email="renamed@gmail.com"),
    )
    def test_subject_not_email_selects_linked_account(self, exchange):
        user = self.customer()
        GoogleIdentity.objects.create(user=user, subject="google-subject-1")
        self.callback(self.start())
        self.assertEqual(
            self.client.get("/api/v1/auth/session/").json()["user"]["id"], str(user.pk)
        )
        user.refresh_from_db()
        self.assertEqual(user.email, "buyer@gmail.com")

    @patch("accounts.google_auth.exchange_code", return_value=claims())
    def test_another_google_subject_cannot_replace_existing_binding(self, exchange):
        user = self.customer()
        GoogleIdentity.objects.create(user=user, subject="different-google-subject")
        self.assertIn(
            "google_error=existing_account", self.callback(self.start())["Location"]
        )
        self.assertEqual(
            GoogleIdentity.objects.get().subject, "different-google-subject"
        )

    def test_start_rate_limit(self):
        for _ in range(10):
            self.start()
        self.assertEqual(self.client.post(START, {"terms": True}).status_code, 429)


@override_settings(**GOOGLE_SETTINGS)
class GoogleTokenTests(TestCase):
    """Exercise the SDK with actual signed JWTs; no live Google credentials."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        private = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        cls.public = (
            key.public_key()
            .public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            .decode()
        )
        cls.signer = crypt.RSASigner.from_string(private, key_id="test-key")

    def exchange(self, **overrides):
        now = int(time.time())
        payload = {
            **claims(),
            "iss": "https://accounts.google.com",
            "aud": GOOGLE_SETTINGS["GOOGLE_OAUTH_CLIENT_ID"],
            "iat": now,
            "exp": now + 300,
            "nonce": "expected-nonce",
            **overrides,
        }
        token = jwt.encode(self.signer, payload).decode()
        provider = Mock()
        provider.json.return_value = {
            "id_token": token,
            "access_token": "never-persist-this",
        }
        with (
            patch("accounts.google_auth.httpx.post", return_value=provider) as post,
            patch(
                "google.auth.transport.requests.Request.__call__",
                return_value=Mock(
                    status=200, data=json.dumps({"test-key": self.public}).encode()
                ),
            ),
        ):
            result = google_auth.exchange_code(
                code="one-time-code",
                flow={"nonce": "expected-nonce", "verifier": "pkce-secret"},
            )
        self.assertEqual(post.call_args.kwargs["data"]["code_verifier"], "pkce-secret")
        self.assertEqual(
            post.call_args.kwargs["data"]["redirect_uri"],
            GOOGLE_SETTINGS["GOOGLE_OAUTH_REDIRECT_URI"],
        )
        return result

    def test_valid_google_signature_audience_issuer_and_nonce(self):
        self.assertEqual(self.exchange()["sub"], "google-subject-1")

    def test_invalid_security_claims_rejected(self):
        for overrides in [
            dict(aud="another-client"),
            dict(iss="https://attacker.invalid"),
            dict(exp=int(time.time()) - 10),
            dict(iat=int(time.time()) + 300),
            dict(nonce="wrong"),
            dict(email_verified=False),
            dict(email_verified="true"),
            dict(sub=""),
            dict(azp="another-client"),
            dict(email="not-an-email"),
        ]:
            with (
                self.subTest(overrides=overrides),
                self.assertRaises(google_auth.GoogleAuthError),
            ):
                self.exchange(**overrides)

    def test_provider_failure_and_malformed_token_fail_closed(self):
        for response in [{}, {"id_token": "malformed"}]:
            with (
                self.subTest(response=response),
                patch(
                    "accounts.google_auth.httpx.post",
                    return_value=Mock(json=Mock(return_value=response)),
                ),
                self.assertRaises(google_auth.GoogleAuthError),
            ):
                google_auth.exchange_code(
                    code="code", flow={"nonce": "nonce", "verifier": "pkce"}
                )

    def test_wrong_signing_key_rejected(self):
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public = (
            other.public_key()
            .public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            .decode()
        )
        with (
            patch.object(self, "public", public),
            self.assertRaises(google_auth.GoogleAuthError),
        ):
            self.exchange()


@override_settings(
    **GOOGLE_SETTINGS, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"
)
class GoogleThirdPartyEmailTests(TestCase):
    def setUp(self):
        cache.clear()

    @patch(
        "accounts.google_auth.exchange_code",
        return_value=claims(email="buyer@example.com"),
    )
    def test_third_party_address_requires_inbox_code_before_session(self, exchange):
        self.client.post(
            START,
            {"countryCode": "BR", "terms": True, "returnTo": "/account"},
            content_type="application/json",
        )
        flow = self.client.session[google_auth.FLOW_KEY]
        response = self.client.get(CALLBACK, {"state": flow["state"], "code": "code"})
        self.assertTrue(
            response["Location"].startswith("https://dev.marketlift.com.br/verify?")
        )
        self.assertIn("google=1", response["Location"])
        self.assertFalse(
            self.client.get("/api/v1/auth/session/").json()["authenticated"]
        )
        user = User.objects.get(email="buyer@example.com")
        self.assertFalse(GoogleIdentity.objects.exists())
        self.assertIsNone(user.email_verified_at)
        pending = self.client.get("/api/v1/auth/google/pending/").json()
        self.assertEqual(pending["id"], str(user.pk))
        self.assertEqual(Client().get("/api/v1/auth/google/pending/").status_code, 400)
        _, code = create_email_verification(user=user, send=False)
        response = self.client.post(
            "/api/v1/auth/verify-email/",
            {"userId": str(user.pk), "code": code},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(GoogleIdentity.objects.get().user_id, user.pk)
        self.assertTrue(
            self.client.get("/api/v1/auth/session/").json()["authenticated"]
        )
        self.assertEqual(
            self.client.get("/api/v1/auth/google/pending/").status_code, 400
        )

    def test_email_code_does_not_reverse_suspension(self):
        user = User.objects.create_user(
            email="suspended@example.com",
            full_name="Suspended",
            suspended_at=timezone.now(),
            is_active=False,
        )
        _, code = create_email_verification(user=user, send=False)
        with self.assertRaises(ValidationError):
            verify_email_code(user=user, code=code)
        user.refresh_from_db()
        self.assertFalse(user.is_active)

    @patch(
        "accounts.google_auth.exchange_code",
        return_value=claims(email="buyer@example.com"),
    )
    def test_unproven_google_subject_cannot_pre_hijack_an_inbox_account(self, exchange):
        self.client.post(
            START, {"countryCode": "BR", "terms": True}, content_type="application/json"
        )
        flow = self.client.session[google_auth.FLOW_KEY]
        self.client.get(CALLBACK, {"state": flow["state"], "code": "code"})
        user = User.objects.get(email="buyer@example.com")
        self.assertFalse(GoogleIdentity.objects.exists())
        # Inbox ownership is established in a different browser. This must not
        # attach the original, unproven Google subject to that account.
        owner_browser = Client()
        _, code = create_email_verification(user=user, send=False)
        response = owner_browser.post(
            "/api/v1/auth/verify-email/",
            {"userId": str(user.pk), "code": code},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(GoogleIdentity.objects.exists())
        self.client.post(
            START, {"countryCode": "BR", "terms": True}, content_type="application/json"
        )
        flow = self.client.session[google_auth.FLOW_KEY]
        response = self.client.get(CALLBACK, {"state": flow["state"], "code": "code"})
        self.assertIn("/verify?", response["Location"])
        self.assertFalse(
            self.client.get("/api/v1/auth/session/").json()["authenticated"]
        )
