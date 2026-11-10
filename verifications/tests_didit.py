import hashlib
import hmac
import json
import time
from copy import deepcopy
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import TestCase, SimpleTestCase, override_settings
from django.utils import timezone

from sellers.models import SellerProfile
from .didit import DiditClient, DiditUnavailable, safe_session_url
from .didit_services import submit_details, start_payment_verification, refresh
from .models import VerificationSubmission as V, VerifiedIdentityClaim
from .services import approve_verification
from .tasks import drain_didit_webhook_events

CPF = "52998224725"  # Public checksum test fixture, not a real applicant.
DOB = date(1992, 4, 15)


def details_report():
    return {
        "status": "Approved",
        "match_type": "full_match",
        "warnings": [],
        "screened_data": {
            "tax_number": CPF,
            "first_name": "Seller",
            "last_name": "One",
            "date_of_birth": DOB.isoformat(),
        },
        "validations": [
            {
                "service_id": "bra_cpf",
                "outcome_code": "MATCH",
                "validation": {
                    k: "full_match"
                    for k in ("identification_number", "full_name", "date_of_birth")
                },
            }
        ],
    }


@override_settings(
    MARKETLIFT_IDENTITY_VERIFICATION_ENABLED=True,
    DIDIT_API_KEY="test-only",
    DIDIT_WEBHOOK_SECRET="test-webhook-secret",
    DIDIT_TIER2_WORKFLOW_ID="workflow-test",
    DIDIT_ENVIRONMENT="live",
    IS_PRODUCTION=False,
    MARKETLIFT_IDENTITY_VERIFICATION_PROVIDER="didit",
    ALLOWED_HOSTS=["testserver"],
)
class DiditVerificationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(
            email="didit@example.invalid",
            full_name="Seller One",
            email_verified_at=timezone.now(),
        )
        self.seller = SellerProfile.objects.create(user=self.user, country_code="BR")
        self.available = patch(
            "verifications.didit_services.available", return_value=True
        )
        self.available.start()
        self.addCleanup(self.available.stop)
        self.transport = patch("verifications.didit_services.DiditClient")
        self.client_provider = self.transport.start().return_value
        self.addCleanup(self.transport.stop)
        self.client_provider.check_details.side_effect = lambda **kw: {
            "request_id": str(uuid4()),
            "vendor_data": str(kw["attempt_id"]),
            "database_validation": details_report(),
        }
        self.client_provider.create_session.return_value = {
            "session_id": str(uuid4()),
            "url": "https://verify.didit.me/session/test",
        }

    def details(self, **kwargs):
        return submit_details(
            seller=kwargs.pop("seller", self.seller),
            cpf=CPF,
            legal_name="Seller One",
            birth_date=DOB,
            consent=True,
            **kwargs,
        )

    def payment_attempt(self):
        self.details()
        return start_payment_verification(seller=self.seller, consent=True)

    def decision(self, item):
        return {
            "session_id": item.provider_reference,
            "vendor_data": str(item.id),
            "workflow_id": item.workflow_id,
            "status": "Approved",
            "id_verifications": [
                {
                    "status": "Approved",
                    "verification_method": "document",
                    "document_type": "Driver's License",
                    "issuing_state": "BRA",
                    "personal_number": CPF,
                    "full_name": "Seller One",
                    "date_of_birth": DOB.isoformat(),
                }
            ],
            "liveness_checks": [{"status": "Approved"}],
            "face_matches": [{"status": "Approved"}],
        }

    def test_tier1_only_grants_details_and_never_persists_cpf_or_media(self):
        item = self.details()
        self.assertEqual(item.status, V.Status.VERIFIED)
        self.seller.refresh_from_db()
        self.assertTrue(self.seller.verified)
        self.assertFalse(self.seller.payment_verified)
        self.assertNotIn(CPF, json.dumps(item.__dict__, default=str))
        self.assertTrue(item.consented_at)
        self.assertEqual(VerifiedIdentityClaim.objects.count(), 1)

    def test_consent_age_and_format_checked_before_billable_request(self):
        for values in [
            dict(consent=False),
            dict(birth_date=timezone.localdate()),
            dict(cpf="123"),
        ]:
            args = dict(
                seller=self.seller,
                cpf=CPF,
                legal_name="Seller One",
                birth_date=DOB,
                consent=True,
            )
            args.update(values)
            with self.assertRaises(ValidationError):
                submit_details(**args)
        self.client_provider.check_details.assert_not_called()

    def test_partial_or_missing_field_match_never_grants_badge(self):
        report = details_report()
        report["validations"][0]["validation"]["full_name"] = "partial_match"
        self.client_provider.check_details.side_effect = lambda **kw: {
            "request_id": str(uuid4()),
            "vendor_data": str(kw["attempt_id"]),
            "database_validation": report,
        }
        self.assertEqual(self.details().status, V.Status.REVIEW)
        self.seller.refresh_from_db()
        self.assertFalse(self.seller.verified)

    def test_provider_outage_does_not_approve_and_retry_is_limited(self):
        self.client_provider.check_details.side_effect = DiditUnavailable(
            "upstream details must not leak"
        )
        for _ in range(3):
            item = self.details()
            self.assertEqual(item.status, V.Status.REJECTED)
            self.assertNotIn("upstream", item.provider_result)
        with self.assertRaisesMessage(ValidationError, "attempt limit"):
            self.details()
        self.assertEqual(self.client_provider.check_details.call_count, 3)

    def test_duplicate_cpf_routes_second_seller_to_review(self):
        self.details()
        other = get_user_model().objects.create_user(
            email="second@example.invalid", email_verified_at=timezone.now()
        )
        seller = SellerProfile.objects.create(user=other)
        self.assertEqual(self.details(seller=seller).status, V.Status.REVIEW)
        seller.refresh_from_db()
        self.assertFalse(seller.verified)

    def test_tier2_requires_tier1_and_explicit_biometric_consent(self):
        with self.assertRaisesMessage(ValidationError, "Tier 1"):
            start_payment_verification(seller=self.seller, consent=True)
        self.details()
        with self.assertRaisesMessage(ValidationError, "Consent"):
            start_payment_verification(seller=self.seller, consent=False)
        self.client_provider.create_session.assert_not_called()

    @override_settings(DIDIT_ENVIRONMENT="sandbox")
    def test_signed_approved_session_grants_tier2_and_replays_are_idempotent(self):
        item = self.payment_attempt()
        self.client_provider.decision.return_value = self.decision(item)
        event = {
            "session_id": item.provider_reference,
            "timestamp": int(time.time()),
            "webhook_type": "status.updated",
            "status": "Approved",
            "environment": "sandbox",
        }
        self.assertEqual(self.webhook(event).status_code, 200)
        self.assertEqual(self.webhook(event).status_code, 200)
        self.client_provider.decision.assert_not_called()
        self.assertEqual(drain_didit_webhook_events(), 1)
        self.assertEqual(drain_didit_webhook_events(), 0)
        self.assertEqual(self.client_provider.decision.call_count, 1)
        self.assertTrue(self.seller.payment_verified)

    @override_settings(DIDIT_ENVIRONMENT="sandbox")
    def test_webhook_approval_requires_evidence_and_current_expiry_revokes_payment(
        self,
    ):
        item = self.payment_attempt()
        decision = self.decision(item)
        decision["liveness_checks"] = []
        self.client_provider.decision.return_value = decision
        event = {
            "event_id": str(uuid4()),
            "session_id": item.provider_reference,
            "timestamp": int(time.time()),
            "webhook_type": "status.updated",
            "status": "Approved",
            "environment": "sandbox",
            "decision": self.decision(item),
        }
        self.assertEqual(self.webhook(event).status_code, 200)
        self.assertEqual(drain_didit_webhook_events(), 1)
        item.refresh_from_db()
        self.assertEqual(item.status, V.Status.REVIEW)
        self.assertFalse(self.seller.payment_verified)
        self.client_provider.decision.return_value = self.decision(item)
        event["event_id"] = str(uuid4())
        event["status"] = "Declined"  # Old envelope; current API result wins.
        self.assertEqual(self.webhook(event).status_code, 200)
        self.assertEqual(drain_didit_webhook_events(), 1)
        self.assertTrue(self.seller.payment_verified)
        decision = self.decision(item)
        decision["status"] = "KYC Expired"
        self.client_provider.decision.return_value = decision
        event["event_id"] = str(uuid4())
        event["status"] = "Approved"  # Old approval cannot restore expired KYC.
        self.assertEqual(self.webhook(event).status_code, 200)
        self.assertEqual(drain_didit_webhook_events(), 1)
        self.assertFalse(self.seller.payment_verified)

    @override_settings(
        IS_PRODUCTION=True, MARKETLIFT_ENV="staging", DIDIT_ENVIRONMENT="sandbox"
    )
    def test_sandbox_hosted_mock_can_complete_without_real_cpf_identity_fields(self):
        item = self.payment_attempt()
        decision = self.decision(item)
        decision["environment"] = "sandbox"
        decision["id_verifications"] = [{"status": "Approved"}]
        self.client_provider.decision.return_value = decision
        # An existing reviewed attempt can recover without a reset or new session.
        item.status = V.Status.REVIEW
        item.save(update_fields=("status",))
        result = refresh(item)
        self.assertEqual(result.status, V.Status.VERIFIED)
        self.assertTrue(result.automated_checks["sandbox_identity_ownership"])
        self.assertNotIn("identity_ownership", result.automated_checks)
        self.assertIn("No real identity check", result.provider_result)
        with override_settings(MARKETLIFT_ENV="production", DIDIT_ENVIRONMENT="live"):
            with self.assertRaisesMessage(ValidationError, "sandbox test result"):
                refresh(item)
        decision["status"] = "Kyc Expired"
        self.assertEqual(refresh(item).status, V.Status.REJECTED)
        self.seller.refresh_from_db()
        self.assertFalse(self.seller.payment_verified)

    @override_settings(
        IS_PRODUCTION=True, MARKETLIFT_ENV="staging", DIDIT_ENVIRONMENT="sandbox"
    )
    def test_sandbox_approval_without_required_biometric_steps_is_not_enough(self):
        item = self.payment_attempt()
        for field in ("liveness_checks", "face_matches", "id_verifications"):
            with self.subTest(field=field):
                decision = self.decision(item)
                decision["environment"] = "sandbox"
                decision[field] = []
                self.client_provider.decision.return_value = decision
                self.assertEqual(refresh(item).status, V.Status.REVIEW)
        decision = self.decision(item)
        decision["environment"] = "sandbox"
        decision["id_verifications"][0]["status"] = "Declined"
        self.client_provider.decision.return_value = decision
        self.assertEqual(refresh(item).status, V.Status.REVIEW)

    @override_settings(
        IS_PRODUCTION=True, MARKETLIFT_ENV="production", DIDIT_ENVIRONMENT="live"
    )
    def test_live_static_mock_document_cannot_grant_payment_identity(self):
        self.client_provider.decision.return_value = {"environment": "live"}
        # Seed a verified prerequisite to test Tier 2 independently of Tier 1.
        V.objects.create(
            seller=self.seller,
            tier=1,
            status=V.Status.VERIFIED,
            provider="didit",
            legal_name="Seller One",
            birth_date=DOB,
        )
        item = start_payment_verification(seller=self.seller, consent=True)
        decision = self.decision(item)
        decision["environment"] = "live"
        decision["id_verifications"] = [{"status": "Approved"}]
        self.client_provider.decision.return_value = decision
        self.assertEqual(refresh(item).status, V.Status.REVIEW)

    def test_missing_liveness_face_or_cpf_identity_never_grants_tier2(self):
        item = self.payment_attempt()
        good = self.decision(item)
        for key in ["liveness_checks", "face_matches", "id_verifications"]:
            decision = deepcopy(good)
            decision[key] = []
            self.client_provider.decision.return_value = decision
            self.assertEqual(refresh(item).status, V.Status.REVIEW)
            self.assertFalse(self.seller.payment_verified)
        decision = deepcopy(good)
        decision["id_verifications"][0]["personal_number"] = "11144477735"
        self.client_provider.decision.return_value = decision
        self.assertEqual(refresh(item).status, V.Status.REVIEW)
        self.assertFalse(self.seller.payment_verified)

    def test_documentless_lookup_still_requires_face_and_live_capture(self):
        item = self.payment_attempt()
        decision = self.decision(item)
        row = decision["id_verifications"][0]
        row["verification_method"] = "id_lookup"
        row["id_lookup"] = {"outcome": "match", "face_match_score": 95}
        self.client_provider.decision.return_value = decision
        self.assertEqual(refresh(item).status, V.Status.VERIFIED)
        decision["liveness_checks"] = []
        self.assertEqual(refresh(item).status, V.Status.REVIEW)
        self.assertFalse(self.seller.payment_verified)

    def test_biometric_database_route_does_not_need_document_but_does_need_liveness(
        self,
    ):
        item = self.payment_attempt()
        decision = self.decision(item)
        decision["id_verifications"] = []
        decision["face_matches"] = []
        decision["database_validations"] = [
            {
                "status": "Approved",
                "screened_data": details_report()["screened_data"],
                "validations": [
                    {"service_id": "bra_cpf_facial", "outcome_code": "MATCH"}
                ],
            }
        ]
        self.client_provider.decision.return_value = decision
        self.assertEqual(refresh(item).status, V.Status.VERIFIED)
        decision["database_validations"][0]["validations"][0]["service_id"] = "bra_cpf"
        self.assertEqual(refresh(item).status, V.Status.REVIEW)
        self.assertFalse(self.seller.payment_verified)

    def test_workflow_session_and_ownership_must_match(self):
        item = self.payment_attempt()
        for field in ["session_id", "vendor_data", "workflow_id"]:
            decision = self.decision(item)
            decision[field] = "different"
            self.client_provider.decision.return_value = decision
            with self.assertRaises(ValidationError):
                refresh(item)
        self.assertFalse(self.seller.payment_verified)

    def test_tier2_expiry_revokes_payment_access_even_for_stale_seller_instance(self):
        item = self.payment_attempt()
        decision = self.decision(item)
        self.client_provider.decision.return_value = decision
        refresh(item)
        self.assertTrue(self.seller.payment_verified)
        decision["status"] = "Kyc Expired"
        refresh(item)
        self.assertFalse(self.seller.payment_verified)
        self.seller.refresh_from_db()
        self.assertTrue(self.seller.verified)

    def test_invalid_old_and_simple_only_webhooks_cannot_approve(self):
        item = self.payment_attempt()
        event = {
            "session_id": item.provider_reference,
            "timestamp": int(time.time()),
            "webhook_type": "status.updated",
        }
        self.assertEqual(self.webhook(event, signature="incorrect").status_code, 401)
        event["timestamp"] -= 600
        self.assertEqual(self.webhook(event).status_code, 400)
        self.client_provider.decision.assert_not_called()
        self.assertFalse(self.seller.payment_verified)

    def test_staff_cannot_bypass_provider_checks(self):
        item = self.payment_attempt()
        with self.assertRaisesMessage(ValidationError, "provider checks"):
            approve_verification(verification=item, actor=self.user, note="approve")
        self.assertFalse(self.seller.payment_verified)

    def test_other_seller_cannot_refresh_my_session_via_graphql(self):
        from marketlift.graphql.schema import schema

        item = self.payment_attempt()
        other = get_user_model().objects.create_user(email="other@example.invalid")
        SellerProfile.objects.create(user=other)
        result = schema.execute_sync(
            "mutation($id:ID!){refreshSellerVerification(id:$id){id}}",
            variable_values={"id": str(item.id)},
            context_value=SimpleNamespace(user=other),
        )
        self.assertTrue(result.errors)
        self.assertEqual(result.errors[0].extensions["code"], "VERIFICATION_NOT_FOUND")
        self.client_provider.decision.assert_not_called()

    def test_invalid_hosted_redirect_is_rejected(self):
        self.details()
        self.client_provider.create_session.return_value["url"] = (
            "https://attacker.invalid/collect"
        )
        item = start_payment_verification(seller=self.seller, consent=True)
        self.assertEqual(item.status, V.Status.REJECTED)
        self.assertFalse(item.verification_url)

    def test_tier1_revocation_invalidates_existing_tier2_session(self):
        item = self.payment_attempt()
        decision = self.decision(item)
        self.client_provider.decision.return_value = decision
        refresh(item)
        self.assertTrue(self.seller.payment_verified)
        first = V.objects.get(seller=self.seller, tier=1)
        # Model a persisted/live Tier 1 session for this revocation test.
        first.automated_checks.pop("sandbox_standalone", None)
        first.save(update_fields=("automated_checks",))
        self.client_provider.decision.return_value = {
            "session_id": first.provider_reference,
            "vendor_data": str(first.id),
            "status": "Declined",
            "database_validations": [],
        }
        refresh(first)
        self.assertFalse(self.seller.payment_verified)
        item.refresh_from_db()
        self.assertTrue(item.automated_checks["tier1_revoked"])
        self.client_provider.decision.return_value = decision
        self.assertEqual(refresh(item).status, V.Status.REJECTED)
        self.assertFalse(self.seller.payment_verified)

    def test_suspension_prevents_new_attempts_and_provider_approval(self):
        item = self.payment_attempt()
        self.seller.is_suspended = True
        self.seller.save(update_fields=("is_suspended",))
        with self.assertRaises(ValidationError):
            start_payment_verification(seller=self.seller, consent=True)
        self.client_provider.decision.return_value = self.decision(item)
        self.assertEqual(refresh(item).status, V.Status.REVIEW)
        self.assertFalse(self.seller.payment_verified)

    def test_unmatched_dob_does_not_pass_on_overall_approval(self):
        report = details_report()
        report["screened_data"]["date_of_birth"] = "1990-01-01"
        self.client_provider.check_details.side_effect = lambda **kw: {
            "request_id": str(uuid4()),
            "vendor_data": str(kw["attempt_id"]),
            "database_validation": report,
        }
        self.assertEqual(self.details().status, V.Status.REVIEW)
        self.seller.refresh_from_db()
        self.assertFalse(self.seller.verified)

    @override_settings(IS_PRODUCTION=True, DIDIT_ENVIRONMENT="live")
    def test_sandbox_result_cannot_grant_a_production_tier1_badge(self):
        self.client_provider.decision.return_value = {"environment": "sandbox"}
        self.assertEqual(self.details().status, V.Status.REVIEW)
        self.seller.refresh_from_db()
        self.assertFalse(self.seller.verified)

    def test_sandbox_result_cannot_grant_production_payment_identity(self):
        item = self.payment_attempt()
        decision = self.decision(item)
        decision["environment"] = "sandbox"
        self.client_provider.decision.return_value = decision
        with override_settings(IS_PRODUCTION=True, DIDIT_ENVIRONMENT="live"):
            self.assertEqual(refresh(item).status, V.Status.REVIEW)
        self.assertFalse(self.seller.payment_verified)

    def test_explicit_name_parts_round_trip_through_graphql_and_hosted_workflow(self):
        from marketlift.graphql.schema import schema

        result = schema.execute_sync(
            "mutation($input:VerificationSubmissionInput!){submitSellerVerification(input:$input){id legalName status}}",
            variable_values={
                "input": {
                    "firstName": " Seller ",
                    "lastName": " One ",
                    "birthDate": DOB.isoformat(),
                    "identityNumber": CPF,
                    "consent": True,
                }
            },
            context_value=SimpleNamespace(user=self.user),
        )
        self.assertIsNone(result.errors)
        self.assertEqual(result.data["submitSellerVerification"]["status"], "verified")
        first = V.objects.get(seller=self.seller)
        self.assertEqual(
            (first.first_name, first.last_name, first.legal_name),
            ("Seller", "One", "Seller One"),
        )
        self.assertEqual(
            self.client_provider.check_details.call_args.kwargs["first_name"], "Seller"
        )
        self.assertEqual(
            self.client_provider.check_details.call_args.kwargs["last_name"], "One"
        )
        second = start_payment_verification(seller=self.seller, consent=True)
        self.assertEqual((second.first_name, second.last_name), ("Seller", "One"))

    def test_explicit_compound_names_are_not_guessed_from_the_first_space(self):
        item = self.details(first_name=" Seller  Middle ", last_name=" de  One ")
        self.assertEqual(item.legal_name, "Seller Middle de One")
        self.assertEqual((item.first_name, item.last_name), ("Seller Middle", "de One"))
        self.assertEqual(
            self.client_provider.check_details.call_args.kwargs["first_name"],
            "Seller Middle",
        )
        self.assertEqual(
            self.client_provider.check_details.call_args.kwargs["last_name"], "de One"
        )
        self.assertEqual(item.status, V.Status.REVIEW)

    def test_incomplete_name_parts_cannot_make_a_provider_request(self):
        for parts in (
            {"first_name": "Seller"},
            {"first_name": "Seller", "last_name": " "},
        ):
            with (
                self.subTest(parts=parts),
                self.assertRaisesMessage(ValidationError, "surname"),
            ):
                self.details(**parts)
        self.client_provider.check_details.assert_not_called()

    def test_structured_name_matching_uses_given_and_family_names(self):
        report = details_report()
        report["screened_data"]["full_name"] = "One Seller"
        self.client_provider.check_details.side_effect = lambda **kw: {
            "request_id": str(uuid4()),
            "vendor_data": str(kw["attempt_id"]),
            "database_validation": report,
        }
        item = self.details(first_name="Seller", last_name="One")
        self.assertEqual(item.status, V.Status.VERIFIED)

    def test_swapped_given_and_family_names_do_not_match_in_live_mode(self):
        report = details_report()
        report["screened_data"].update(first_name="One", last_name="Seller")
        self.client_provider.check_details.side_effect = lambda **kw: {
            "request_id": str(uuid4()),
            "vendor_data": str(kw["attempt_id"]),
            "database_validation": report,
        }
        self.assertEqual(
            self.details(first_name="Seller", last_name="One").status, V.Status.REVIEW
        )

    def test_unverified_account_cannot_make_billable_identity_requests(self):
        self.user.email_verified_at = None
        self.user.save(update_fields=("email_verified_at",))
        with self.assertRaisesMessage(ValidationError, "account email"):
            self.details()
        self.client_provider.check_details.assert_not_called()

    def test_graphql_owner_can_complete_details_and_observe_separate_payment_gate(self):
        from marketlift.graphql.schema import schema

        context = SimpleNamespace(user=self.user)
        result = schema.execute_sync(
            "mutation($input:VerificationSubmissionInput!){submitSellerVerification(input:$input){id tier status identityMasked verificationUrl}}",
            variable_values={
                "input": {
                    "legalName": "Seller One",
                    "birthDate": DOB.isoformat(),
                    "identityNumber": CPF,
                    "identityType": "cpf",
                    "countryCode": "BR",
                    "consent": True,
                }
            },
            context_value=context,
        )
        self.assertIsNone(result.errors)
        self.assertEqual(result.data["submitSellerVerification"]["status"], "verified")
        self.assertEqual(result.data["submitSellerVerification"]["tier"], 1)
        result = schema.execute_sync(
            "{sellerVerificationOverview{tier1{tier status} tier2{id} detailsAvailable paymentsAvailable paymentIdentityVerified}}",
            context_value=context,
        )
        self.assertIsNone(result.errors)
        overview = result.data["sellerVerificationOverview"]
        self.assertEqual(overview["tier1"], {"tier": 1, "status": "verified"})
        self.assertIsNone(overview["tier2"])
        self.assertTrue(overview["detailsAvailable"])
        self.assertFalse(overview["paymentIdentityVerified"])

    @override_settings(
        IS_PRODUCTION=True, MARKETLIFT_ENV="staging", DIDIT_ENVIRONMENT="sandbox"
    )
    def test_staging_standalone_uses_immediate_result_without_session_lookup(self):
        self.client_provider.decision.side_effect = DiditUnavailable(
            reason="session_missing", http_status=404
        )
        item = self.details()
        self.assertEqual(item.status, V.Status.VERIFIED)
        self.assertTrue(item.automated_checks["sandbox_standalone"])
        self.assertEqual(refresh(item).status, V.Status.VERIFIED)
        self.client_provider.decision.assert_not_called()
        with override_settings(MARKETLIFT_ENV="production", DIDIT_ENVIRONMENT="live"):
            with self.assertRaisesMessage(ValidationError, "sandbox test result"):
                refresh(item)

    @override_settings(
        IS_PRODUCTION=True, MARKETLIFT_ENV="staging", DIDIT_ENVIRONMENT="sandbox"
    )
    def test_staging_sandbox_static_response_is_a_test_not_identity_evidence(self):
        report = {"status": "Approved", "match_type": "full_match", "match_score": 100}
        self.client_provider.check_details.side_effect = lambda **kw: {
            "request_id": str(uuid4()),
            "database_validation": report,
        }
        item = self.details()
        self.assertEqual(item.status, V.Status.VERIFIED)
        self.assertEqual(refresh(item).status, V.Status.VERIFIED)
        self.assertTrue(item.automated_checks["sandbox_mock_approved"])
        self.assertNotIn("details_match", item.automated_checks)
        self.assertIn("No real identity check", item.provider_result)
        self.client_provider.decision.assert_not_called()

    @override_settings(DIDIT_ENVIRONMENT="sandbox")
    def test_sandbox_bad_outcomes_are_not_approved(self):
        for changes in (
            {"status": "Declined"},
            {"status": "In Review"},
            {"match_type": "partial_match"},
            {"warnings": ["test warning"]},
            {"errors": [{"code": "provider_unavailable"}]},
        ):
            with self.subTest(changes=changes):
                self.client_provider.check_details.side_effect = lambda **kw: {
                    "request_id": str(uuid4()),
                    "database_validation": {
                        "status": "Approved",
                        "match_type": "full_match",
                        **changes,
                    },
                }
                item = self.details()
                self.assertNotEqual(item.status, V.Status.VERIFIED)
                self.assertFalse(item.automated_checks["sandbox_mock_approved"])
                item.delete()
        self.client_provider.decision.assert_not_called()

    @override_settings(DIDIT_ENVIRONMENT="sandbox")
    def test_legacy_sandbox_missing_session_explains_reset(self):
        item = self.details()
        item.automated_checks.pop("sandbox_standalone")
        item.save(update_fields=("automated_checks",))
        self.client_provider.decision.side_effect = DiditUnavailable(
            reason="session_missing", http_status=404
        )
        with self.assertRaisesMessage(
            ValidationError, "Reset this dev test verification"
        ):
            refresh(item, for_admin=True)

    def test_staging_accepts_its_sandbox_without_weakening_production(self):
        from verifications.didit import configured

        item = self.payment_attempt()
        decision = self.decision(item)
        decision["environment"] = "sandbox"
        self.client_provider.decision.return_value = decision
        with override_settings(
            IS_PRODUCTION=True, MARKETLIFT_ENV="staging", DIDIT_ENVIRONMENT="sandbox"
        ):
            self.assertTrue(configured(payment=True))
            self.assertEqual(refresh(item).status, V.Status.VERIFIED)
            event = {
                "session_id": item.provider_reference,
                "timestamp": int(time.time()),
                "webhook_type": "status.updated",
                "environment": "live",
            }
            self.assertEqual(self.webhook(event).status_code, 400)
        with override_settings(
            IS_PRODUCTION=True, MARKETLIFT_ENV="production", DIDIT_ENVIRONMENT="sandbox"
        ):
            self.assertFalse(configured(payment=True))

    def webhook(self, event, signature=None):
        raw = json.dumps(
            event, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        sig = (
            signature
            or hmac.new(
                b"test-webhook-secret", raw.encode(), hashlib.sha256
            ).hexdigest()
        )
        return self.client.post(
            "/api/v1/webhooks/didit/",
            data=raw,
            content_type="application/json",
            HTTP_X_SIGNATURE_V2=sig,
            HTTP_X_TIMESTAMP=str(event["timestamp"]),
        )

    @override_settings(DIDIT_ENVIRONMENT="live")
    def test_admin_refresh_gets_actionable_provider_error_but_seller_does_not(self):
        item = V.objects.create(
            seller=self.seller,
            tier=1,
            provider="didit",
            provider_reference=str(uuid4()),
            legal_name="Seller One",
            birth_date=DOB,
            status=V.Status.REVIEW,
        )
        self.client_provider.decision.side_effect = DiditUnavailable(
            reason="session_missing", http_status=404
        )
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        from marketlift.admin_test_helpers import enable_admin_client_session
        enable_admin_client_session(self.client, self.user)
        admin = self.client.post(
            "/graphql/",
            {
                "query": "mutation($id:ID!){refreshDiditVerification(id:$id){id status}}",
                "variables": {"id": str(item.pk)},
            },
            content_type="application/json",
            HTTP_X_MARKETLIFT_SURFACE="admin",
        )
        self.assertIn("HTTP 404", admin.json()["errors"][0]["message"])
        seller = self.client.post(
            "/graphql/",
            {
                "query": "mutation($id:ID!){refreshSellerVerification(id:$id){id status}}",
                "variables": {"id": str(item.pk)},
            },
            content_type="application/json",
        )
        self.assertIn("temporarily unavailable", seller.json()["errors"][0]["message"])
        self.assertNotIn("404", seller.json()["errors"][0]["message"])
        self.user.is_staff = False
        self.user.save(update_fields=["is_staff"])
        denied = self.client.post(
            "/graphql/",
            {
                "query": "mutation($id:ID!){refreshDiditVerification(id:$id){id status}}",
                "variables": {"id": str(item.pk)},
            },
            content_type="application/json",
        )
        self.assertEqual(
            denied.json()["errors"][0]["extensions"]["code"],
            "ADMIN_PERMISSION_REQUIRED",
        )
        item.refresh_from_db()
        self.assertEqual(item.status, V.Status.REVIEW)


@override_settings(DIDIT_API_KEY="test-only", IS_PRODUCTION=False)
class DiditTransportTests(SimpleTestCase):
    def test_explicit_compound_names_reach_both_didit_endpoints(self):
        with patch("verifications.didit.httpx.Client") as factory:
            client = factory.return_value.__enter__.return_value
            client.request.return_value.json.return_value = {}
            DiditClient().check_details(
                cpf=CPF,
                name="Seller Middle de One",
                first_name="Seller Middle",
                last_name="de One",
                birth_date=DOB,
                attempt_id="attempt",
            )
            fields = client.request.call_args.kwargs["files"]
            self.assertEqual(fields["first_name"], (None, "Seller Middle"))
            self.assertEqual(fields["last_name"], (None, "de One"))
            DiditClient().create_session(
                SimpleNamespace(
                    id=uuid4(),
                    legal_name="Seller Middle de One",
                    first_name="Seller Middle",
                    last_name="de One",
                    birth_date=DOB,
                    workflow_id="workflow-test",
                    identity_country_code="BR",
                )
            )
            expected = client.request.call_args.kwargs["json"]["expected_details"]
            self.assertEqual(expected["first_name"], "Seller Middle")
            self.assertEqual(expected["last_name"], "de One")

    def test_database_check_uses_verified_https_and_multipart_with_explicit_service(
        self,
    ):
        with patch("verifications.didit.httpx.Client") as factory:
            client = factory.return_value.__enter__.return_value
            client.request.return_value.json.return_value = {"request_id": "fixture"}
            DiditClient().check_details(
                cpf=CPF, name="Seller One", birth_date=DOB, attempt_id="attempt"
            )
            args, kwargs = client.request.call_args
            self.assertEqual(
                args, ("POST", "https://verification.didit.me/v3/database-validation/")
            )
            self.assertEqual(kwargs["files"]["services"], (None, '["bra_cpf"]'))
            self.assertNotIn(
                "verify", factory.call_args.kwargs
            )  # Keep default TLS verification.

    def test_provider_response_and_error_details_are_not_exposed(self):
        with patch("verifications.didit.httpx.Client") as factory:
            client = factory.return_value.__enter__.return_value
            client.request.side_effect = httpx.ConnectError("private upstream data")
            with self.assertRaisesMessage(DiditUnavailable, "temporarily unavailable"):
                DiditClient().decision(str(uuid4()))

    def test_hosted_link_allowlist_is_exact(self):
        for url in [
            "http://verify.didit.me/a",
            "https://verify.didit.me.evil.invalid",
            "https://user@verify.didit.me/a",
            "https://verify.didit.me:444/a",
            "javascript:alert(1)",
        ]:
            self.assertEqual(safe_session_url(url), "")
        self.assertEqual(
            safe_session_url("https://verify.didit.me/a"), "https://verify.didit.me/a"
        )

    def test_upstream_http_failures_are_classified_without_disclosing_payloads(self):
        for status, reason in [
            (401, "authentication"),
            (403, "permission"),
            (404, "session_missing"),
            (429, "rate_limit"),
            (503, "provider_error"),
        ]:
            with (
                self.subTest(status=status),
                patch("verifications.didit.httpx.Client") as factory,
            ):
                client = factory.return_value.__enter__.return_value
                client.request.return_value = httpx.Response(
                    status,
                    json={"private": "private provider details"},
                    request=httpx.Request(
                        "GET",
                        "https://verification.didit.me/private-session-id",
                        headers={"x-api-key": "private-key"},
                    ),
                )
                with self.assertLogs("verifications.didit", level="WARNING") as logged:
                    with self.assertRaises(DiditUnavailable) as raised:
                        DiditClient().decision(str(uuid4()))
                error = raised.exception
                self.assertEqual(error.reason, reason)
                self.assertEqual(error.http_status, status)
                self.assertIn("temporarily unavailable", str(error))
                self.assertIn(f"http_status={status}", " ".join(logged.output))
                for private in [
                    "private provider details",
                    "private-session-id",
                    "private-key",
                ]:
                    self.assertNotIn(
                        private,
                        " ".join(logged.output) + error.admin_message + str(error),
                    )

    def test_timeout_connection_and_invalid_json_have_distinct_safe_diagnostics(self):
        cases = [
            (httpx.ReadTimeout("private timeout detail"), "timeout"),
            (httpx.ConnectError("private network detail"), "connection"),
            (None, "invalid_response"),
        ]
        for cause, reason in cases:
            with (
                self.subTest(reason=reason),
                patch("verifications.didit.httpx.Client") as factory,
            ):
                client = factory.return_value.__enter__.return_value
                if cause:
                    client.request.side_effect = cause
                else:
                    client.request.return_value = httpx.Response(
                        200,
                        text="private invalid body",
                        request=httpx.Request(
                            "GET", "https://verification.didit.me/private-session-id"
                        ),
                    )
                with self.assertLogs("verifications.didit", level="WARNING") as logged:
                    with self.assertRaises(DiditUnavailable) as raised:
                        DiditClient().decision(str(uuid4()))
                self.assertEqual(raised.exception.reason, reason)
                self.assertNotIn(
                    "private",
                    " ".join(logged.output)
                    + raised.exception.admin_message
                    + str(raised.exception),
                )
