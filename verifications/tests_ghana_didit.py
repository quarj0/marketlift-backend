"""Ghana uses Didit hosted checks but must not claim NIA registry verification."""
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase, SimpleTestCase, override_settings
from django.utils import timezone

from sellers.models import SellerProfile
from verifications.didit import DiditClient
from verifications.didit_services import submit_details, start_payment_verification, refresh
from verifications.models import VerificationSubmission, VerifiedIdentityClaim


@override_settings(
    MARKETLIFT_MARKET_CODE="GH",
    MARKETLIFT_ENABLED_MARKET_CODES=["GH"],
    MARKETLIFT_IDENTITY_VERIFICATION_ENABLED=True,
    DIDIT_API_KEY="didit-test-placeholder",
    DIDIT_WEBHOOK_SECRET="test-webhook-secret",
    DIDIT_TIER2_WORKFLOW_ID="br-workflow",
    DIDIT_GH_WORKFLOW_ID="gh-workflow",
    DIDIT_ENVIRONMENT="live",
    MARKETLIFT_ENV="development",
    IS_PRODUCTION=False,
)
class GhanaDiditTest(TestCase):
    def setUp(self):
        from platform_settings.models import Market
        from marketlift.markets.service import invalidate_market_cache

        # Markets are now controlled by the DB-backed catalog, not just
        # override_settings. Enable Ghana only inside this isolated test case.
        self.assertEqual(
            Market.objects.filter(code="GH").update(
                is_enabled=True, identity_provider="didit"
            ),
            1,
        )
        invalidate_market_cache()
        self.addCleanup(invalidate_market_cache)
        self.user = get_user_model().objects.create_user(
            email="ghana-didit-test@example.com",
            full_name="Example Seller",
            email_verified_at=timezone.now(), country_code="GH",
        )
        self.seller = SellerProfile.objects.create(
            user=self.user, country_code="GH", display_name="Seller",
        )

    def test_ghana_seller_details_never_become_provider_verified_automatically(self):
        with patch("verifications.didit_services.available", return_value=True):
            attempt = submit_details(
                seller=self.seller, cpf="GHA-123456789-0",
                legal_name="Example Seller",
                first_name="Example", last_name="Seller",
                birth_date=date(1990, 2, 3), consent=True,
            )
        self.assertEqual(attempt.identity_country_code, "GH")
        self.assertEqual(attempt.identity_type, "national_id")
        self.assertEqual(attempt.status, VerificationSubmission.Status.PENDING)
        self.assertNotIn("GHA1234567890", str(attempt.__dict__))
        self.assertFalse(VerifiedIdentityClaim.objects.exists())
        self.seller.refresh_from_db()
        self.assertFalse(self.seller.payment_verified)

    def test_ghana_tier_two_launches_country_specific_hosted_session(self):
        with patch("verifications.didit_services.available", return_value=True):
            one = submit_details(
                seller=self.seller, cpf="GHA-123456789-0",
                legal_name="Example Seller", first_name="Example",
                last_name="Seller", birth_date=date(1990, 2, 3), consent=True,
            )
            with patch("verifications.didit_services.DiditClient") as client:
                client.return_value.create_session.return_value = {
                    "session_id": str(uuid4()),
                    "url": "https://verify.didit.me/session/test",
                }
                two = start_payment_verification(seller=self.seller, consent=True)
        self.assertEqual(two.workflow_id, "gh-workflow")
        self.assertEqual(two.identity_country_code, "GH")
        self.assertEqual(two.status, VerificationSubmission.Status.PENDING)
        payload = client.return_value.create_session.call_args.args[0]
        self.assertEqual(payload.identity_country_code, "GH")
        self.assertEqual(one.identity_digest, two.identity_digest)

        report = {
            "session_id": two.provider_reference,
            "vendor_data": str(two.pk),
            "workflow_id": two.workflow_id,
            "status": "Approved",
            "id_verifications": [{
                "status": "Approved",
                "verification_method": "document",
                "document_type": "Identity Card",
                "issuing_state": "GHA",
                "personal_number": "GHA-123456789-0",
                "first_name": "Example", "last_name": "Seller",
                "date_of_birth": "1990-02-03",
            }],
            "liveness_checks": [{"status": "Approved"}],
            "face_matches": [{"status": "Approved"}],
        }
        with patch("verifications.didit_services.DiditClient") as transport:
            transport.return_value.decision.return_value = report
            final = refresh(two)
        self.assertEqual(final.status, VerificationSubmission.Status.REVIEW)
        self.assertFalse(final.automated_checks["nia_authoritative_biometric_match"])
        self.assertFalse(VerifiedIdentityClaim.objects.exists())
        self.seller.refresh_from_db()
        self.assertFalse(self.seller.verified)
        self.assertFalse(self.seller.payment_verified)

    @override_settings(
        MARKETLIFT_ENV="production",
        MARKETLIFT_GH_IDENTITY_LIVE_ENABLED=False,
    )
    def test_ghana_prod_gate_disables_verification_buttons_not_just_mutations(self):
        self.client.force_login(self.user)
        with patch("verifications.didit_services.available", return_value=True):
            result = self.client.post(
                "/graphql/",
                data='{"query":"query { sellerVerificationOverview { detailsAvailable paymentsAvailable paymentIdentityVerified } }"}',
                content_type="application/json",
            ).json()
        self.assertNotIn("errors", result)
        overview = result["data"]["sellerVerificationOverview"]
        self.assertFalse(overview["detailsAvailable"])
        self.assertFalse(overview["paymentsAvailable"])
        self.assertFalse(overview["paymentIdentityVerified"])

    def test_consent_is_required_before_gh_hosted_flow(self):
        with patch("verifications.didit_services.available", return_value=True):
            with self.assertRaises(ValidationError):
                submit_details(
                    seller=self.seller, cpf="GHA-123456789-0",
                    legal_name="Example Seller", birth_date=date(1990, 1, 1),
                    consent=False,
                )


@override_settings(MARKETLIFT_FRONTEND_URL="https://dev.marketlift.com.br")
class DiditGhanaSessionRequestTest(SimpleTestCase):
    def test_ghana_uses_ghana_identity_document_country(self):
        attempt = SimpleNamespace(
            id=uuid4(), workflow_id="gh-test",
            first_name="Example", last_name="Seller",
            legal_name="Example Seller", birth_date=date(1990, 2, 3),
            identity_country_code="GH",
        )
        client = DiditClient()
        with patch.object(client, "_request", return_value={"session_id": "test"} ) as mocked:
            client.create_session(attempt)
        body = mocked.call_args.kwargs["json"]
        self.assertEqual(body["expected_details"]["id_country"], "GHA")
        self.assertEqual(body["workflow_id"], "gh-test")
