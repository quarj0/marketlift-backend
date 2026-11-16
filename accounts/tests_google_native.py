import json
import re
import time
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.core import mail
from django.core.cache import cache
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from google.auth import crypt, jwt

from accounts import google_native
from accounts.google_auth import GoogleAuthError
from accounts.models import GoogleIdentity, User
from accounts.tests_google_auth import GOOGLE_SETTINGS, claims
from platform_settings.models import PlatformConfiguration

ANDROID_ID = "android-client.apps.googleusercontent.com"
SETTINGS = {
    **GOOGLE_SETTINGS,
    "GOOGLE_OAUTH_ANDROID_CLIENT_IDS": [ANDROID_ID],
    "EMAIL_BACKEND": "django.core.mail.backends.locmem.EmailBackend",
}
ENDPOINT = "/api/v1/auth/google/native/"


@override_settings(**SETTINGS)
class NativeGoogleTokenTests(SimpleTestCase):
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
        cls.signer = crypt.RSASigner.from_string(private, key_id="native-test-key")

    def setUp(self):
        cache.clear()

    def token(self, **overrides):
        now = int(time.time())
        payload = {
            **claims(),
            "iss": "https://accounts.google.com",
            "aud": GOOGLE_SETTINGS["GOOGLE_OAUTH_CLIENT_ID"],
            "azp": ANDROID_ID,
            "iat": now,
            "exp": now + 300,
            **overrides,
        }
        return jwt.encode(self.signer, payload).decode()

    def verify(self, token):
        with patch(
            "google.auth.transport.requests.Request.__call__",
            return_value=Mock(
                status=200, data=json.dumps({"native-test-key": self.public}).encode()
            ),
        ):
            return google_native.verify_token(token)

    def test_real_signature_and_android_presenter_accepted(self):
        self.assertEqual(self.verify(self.token())["sub"], "google-subject-1")

    def test_web_presenter_accepted_for_server_audience(self):
        self.assertEqual(
            self.verify(self.token(azp=GOOGLE_SETTINGS["GOOGLE_OAUTH_CLIENT_ID"]))[
                "email"
            ],
            "buyer@gmail.com",
        )

    def test_bad_signature_claims_audience_and_presenter_rejected(self):
        for invalid in [
            dict(aud=ANDROID_ID),
            dict(aud="wrong"),
            dict(iss="https://attacker.invalid"),
            dict(exp=int(time.time()) - 5),
            dict(iat=int(time.time()) + 600),
            dict(email_verified="true"),
            dict(email_verified=False),
            dict(sub=""),
            dict(azp="unapproved-app"),
            dict(email="not-an-email"),
        ]:
            with self.subTest(invalid=invalid), self.assertRaises(GoogleAuthError):
                self.verify(self.token(**invalid))
        token = self.token()
        with (
            patch.object(self, "public", "not-a-certificate"),
            self.assertRaises(GoogleAuthError),
        ):
            self.verify(token)

    def test_google_cached_valid_token_can_sign_in_again(self):
        token = self.token()
        self.assertEqual(self.verify(token)["sub"], self.verify(token)["sub"])

    def test_certificate_fetch_failure_fails_closed(self):
        with (
            patch(
                "google.auth.transport.requests.Request.__call__",
                side_effect=ConnectionError,
            ),
            self.assertRaises(GoogleAuthError),
        ):
            google_native.verify_token(self.token())

    def test_disabled_and_malformed_requests(self):
        with (
            override_settings(GOOGLE_OAUTH_ANDROID_CLIENT_IDS=[]),
            self.assertRaises(GoogleAuthError),
        ):
            self.verify(self.token())
        for value in [None, {}, "", "x" * 16385, "malformed"]:
            with (
                self.subTest(value_type=type(value).__name__),
                self.assertRaises(GoogleAuthError),
            ):
                self.verify(value)


@override_settings(**SETTINGS)
class NativeGoogleApiTests(TestCase):
    def setUp(self):
        cache.clear()

    def post(self, **overrides):
        return self.client.post(
            ENDPOINT,
            {
                "idToken": "opaque-google-token",
                "countryCode": "BR",
                "terms": True,
                **overrides,
            },
            content_type="application/json",
        )

    def test_status_only_returns_public_server_configuration(self):
        self.assertEqual(
            self.client.get(ENDPOINT).json(),
            {
                "enabled": True,
                "serverClientId": GOOGLE_SETTINGS["GOOGLE_OAUTH_CLIENT_ID"],
            },
        )
        with override_settings(GOOGLE_OAUTH_ANDROID_CLIENT_IDS=[]):
            self.assertEqual(
                self.client.get(ENDPOINT).json(),
                {"enabled": False, "serverClientId": None},
            )
            self.assertEqual(self.post().status_code, 503)

    @patch("accounts.google_native.verify_token", return_value=claims())
    def test_new_gmail_user_gets_normal_marketlift_session(self, verify):
        response = self.post()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["authenticated"])
        self.assertNotIn("idToken", response.content.decode())
        user = User.objects.get(email="buyer@gmail.com")
        self.assertFalse(user.has_usable_password())
        self.assertEqual(
            GoogleIdentity.objects.get(user=user).subject, "google-subject-1"
        )
        self.assertEqual(self.client.session["_auth_user_id"], str(user.pk))
        self.assertTrue(
            self.client.get("/api/v1/auth/session/").json()["authenticated"]
        )

    @patch("accounts.google_native.verify_token", return_value=claims())
    def test_existing_verified_customer_is_linked_without_duplicate(self, verify):
        user = User.objects.create_user(
            email="buyer@gmail.com",
            full_name="Buyer",
            password="StrongPassword123!",
            email_verified_at=timezone.now(),
        )
        response = self.post()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["user"]["id"], str(user.pk))
        self.assertEqual(User.objects.filter(email="buyer@gmail.com").count(), 1)

    @patch(
        "accounts.google_native.verify_token",
        return_value=claims(email="buyer@example.test"),
    )
    def test_third_party_email_needs_inbox_code_before_binding_and_login(self, verify):
        response = self.post()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["requiresVerification"])
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(GoogleIdentity.objects.exists())
        code = re.search(r"\b\d{6}\b", mail.outbox[-1].body).group()
        verified = self.client.post(
            "/api/v1/auth/verify-email/",
            {"userId": response.json()["id"], "code": code},
            content_type="application/json",
        )
        self.assertEqual(verified.status_code, 200, verified.content)
        self.assertTrue(GoogleIdentity.objects.exists())
        self.assertIn("_auth_user_id", self.client.session)

    @patch("accounts.google_native.verify_token", return_value=claims())
    def test_unverified_password_account_is_not_taken_over(self, verify):
        user = User.objects.create_user(
            email="buyer@gmail.com", full_name="Buyer", password="StrongPassword123!"
        )
        self.assertEqual(self.post().status_code, 400)
        self.assertFalse(GoogleIdentity.objects.filter(user=user).exists())
        self.assertNotIn("_auth_user_id", self.client.session)

    @patch("accounts.google_native.verify_token", return_value=claims())
    def test_suspended_account_and_closed_registration_rejected(self, verify):
        user = User.objects.create_user(
            email="buyer@gmail.com",
            full_name="Buyer",
            password=None,
            suspended_at=timezone.now(),
        )
        self.assertEqual(self.post().status_code, 400)
        user.delete()
        config = PlatformConfiguration.load()
        config.allow_new_registrations = False
        config.save()
        self.assertEqual(self.post().status_code, 400)
        self.assertFalse(GoogleIdentity.objects.exists())

    @patch("accounts.google_native.verify_token")
    def test_terms_country_and_admin_surface_checked_before_token(self, verify):
        for terms in [False, "true", None]:
            self.assertEqual(self.post(terms=terms).status_code, 400)
        self.assertEqual(self.post(countryCode="XX").status_code, 400)
        response = self.client.post(
            ENDPOINT,
            {"terms": True, "idToken": "opaque"},
            content_type="application/json",
            HTTP_ORIGIN="https://dash-dev.marketlift.com.br",
        )
        self.assertEqual(response.status_code, 403)
        verify.assert_not_called()

    @patch("accounts.google_native.verify_token", side_effect=GoogleAuthError())
    def test_provider_failure_has_no_token_or_internal_error_in_response(self, verify):
        response = self.post()
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("opaque-google-token", response.content.decode())
        self.assertNotIn("_auth_user_id", self.client.session)

    @patch("accounts.google_native.verify_token", return_value=claims())
    def test_native_endpoint_requires_csrf_for_signed_out_clients(self, verify):
        client = Client(enforce_csrf_checks=True)
        payload = {"terms": True, "countryCode": "BR", "idToken": "opaque"}
        self.assertEqual(
            client.post(ENDPOINT, payload, content_type="application/json").status_code,
            403,
        )
        verify.assert_not_called()
        token = client.get("/api/v1/auth/csrf/").json()["csrfToken"]
        response = client.post(
            ENDPOINT, payload, content_type="application/json", HTTP_X_CSRFTOKEN=token
        )
        self.assertEqual(response.status_code, 200, response.content)
