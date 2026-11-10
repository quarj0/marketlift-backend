from __future__ import annotations

import unicodedata
from datetime import timedelta
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from audit.services import record_audit_event
from sellers.models import SellerProfile
from notifications.services import create_admin_notifications, create_notification
from .didit import DiditClient, DiditUnavailable, configured, safe_session_url
from .models import VerificationSubmission as V, VerifiedIdentityClaim
from .services import (
    cpf_digest,
    identity_digest,
    mask_cpf,
    mask_identity,
    normalize_cpf,
    normalize_identity_number,
    require_identity_verification_enabled,
)


def available(seller):
    from marketlift.markets.service import identity_provider_for_country_code

    return (
        seller.country_code in {"BR", "GH"}
        and identity_provider_for_country_code(seller.country_code) == "didit"
    )


def _sandbox_mode():
    # IS_PRODUCTION also enables staging's secure HTTP defaults. Only this
    # explicit non-production allowlist may consume mock identity results.
    return settings.DIDIT_ENVIRONMENT == "sandbox" and settings.MARKETLIFT_ENV in {
        "development",
        "dev",
        "staging",
        "test",
        "testing",
    }


def require_didit(seller, *, payment=False):
    require_identity_verification_enabled()
    didit_configured = configured(payment=payment) if seller.country_code == "BR" else (
        configured()
        and bool(settings.DIDIT_GH_WORKFLOW_ID)
        and (not payment or bool(settings.DIDIT_WEBHOOK_SECRET))
    )
    if not available(seller) or not didit_configured:
        raise ValidationError(
            "Identity verification is not available for your market yet."
        )
    if (
        seller.country_code == "GH"
        and str(getattr(settings, "MARKETLIFT_ENV", "")).lower() in {"production", "prod"}
        and not getattr(settings, "MARKETLIFT_GH_IDENTITY_LIVE_ENABLED", False)
    ):
        raise ValidationError(
            "Ghana identity verification is awaiting regulatory approval."
        )
    if seller.is_suspended:
        raise ValidationError("Selling access is suspended.")
    if not seller.user.is_active or not seller.user.email_verified_at:
        raise ValidationError(
            "Verify your account email before starting identity verification."
        )


def _new_attempt(seller, tier, **fields):
    # Lock the seller before enforcing retry limits or creating open submissions.
    with transaction.atomic():
        seller = SellerProfile.objects.select_for_update().get(pk=seller.pk)
        if seller.is_suspended:
            raise ValidationError("Selling access is suspended.")
        if V.objects.filter(
            seller=seller, tier=tier, provider="didit", status=V.Status.VERIFIED
        ).exists():
            raise ValidationError("This verification tier has already been completed.")
        if V.objects.filter(
            seller=seller, tier=tier, status__in=[V.Status.PENDING, V.Status.REVIEW]
        ).exists():
            raise ValidationError(
                "A verification is already in progress. Refresh its status before trying again."
            )
        if (
            V.objects.filter(
                seller=seller,
                tier=tier,
                submitted_at__gte=timezone.now() - timedelta(days=1),
            ).count()
            >= 3
        ):
            raise ValidationError(
                "You have reached today's verification attempt limit. Please try again tomorrow."
            )
        return V.objects.create(
            seller=seller,
            tier=tier,
            provider="didit",
            consented_at=timezone.now(),
            **fields,
        )


def _name(value):
    text = unicodedata.normalize("NFKD", str(value or ""))
    return " ".join(
        "".join(c for c in text if not unicodedata.combining(c)).casefold().split()
    )


def _identity_matches(row, attempt):
    if not isinstance(row, dict):
        return False
    try:
        identity = normalize_identity_number(
            row.get("tax_number")
            or row.get("personal_number")
            or row.get("identification_number")
            or "",
            country_code=attempt.identity_country_code,
        )
    except ValidationError:
        return False
    if attempt.first_name and row.get("first_name") and row.get("last_name"):
        name_matches = _name(row["first_name"]) == _name(attempt.first_name) and _name(
            row["last_name"]
        ) == _name(attempt.last_name)
    else:
        name_matches = _name(
            row.get("full_name")
            or " ".join([row.get("first_name") or "", row.get("last_name") or ""])
        ) == _name(attempt.legal_name)
    return (
        identity_digest(
            identity,
            country_code=attempt.identity_country_code,
            identity_type=attempt.identity_type,
        ) == attempt.identity_digest
        and str(row.get("date_of_birth") or "") == attempt.birth_date.isoformat()
        and name_matches
    )


def _rows(value):
    return (
        [row for row in value if isinstance(row, dict)]
        if isinstance(value, list)
        else []
    )


def _approved(row):
    return str(row.get("status", "")).casefold() == "approved" and not row.get(
        "warnings"
    )


def details_passed(report):
    if not isinstance(report, dict):
        return False
    if (
        not _approved(report)
        or report.get("match_type") != "full_match"
        or report.get("errors")
    ):
        return False
    for row in _rows(report.get("validations")):
        fields = row.get("validation") or {}
        if not isinstance(fields, dict):
            continue
        if (
            row.get("service_id") == "bra_cpf"
            and row.get("outcome_code") == "MATCH"
            and all(
                fields.get(k) == "full_match"
                for k in ["identification_number", "full_name", "date_of_birth"]
            )
        ):
            return True
    return False


def _payment_checks(decision, attempt):
    # Never trust the overall Approved flag: workflows can approve partial steps.
    live = _rows(decision.get("liveness_checks"))
    faces = _rows(decision.get("face_matches"))
    ids = _rows(decision.get("id_verifications"))
    databases = _rows(decision.get("database_validations"))
    liveness = bool(live) and all(_approved(row) for row in live)
    face = bool(faces) and all(_approved(row) for row in faces)
    if _sandbox_mode() and decision.get("environment") == "sandbox":
        # Hosted Sandbox decisions contain synthetic identity fields. They can
        # exercise the payment flow, but cannot prove ownership of a real CPF.
        # Require the successful test steps and retain an explicit mock marker.
        biometric_mock = any(
            _approved(report)
            and not report.get("errors")
            and any(
                row.get("service_id") in {"bra_cpf_facial", "bra_unico_idcloud"}
                and row.get("outcome_code") == "MATCH"
                for row in _rows(report.get("validations"))
            )
            for report in databases
        )
        return {
            "sandbox_hosted": True,
            "liveness": liveness,
            "sandbox_identity_ownership": (bool(ids) and face) or biometric_mock,
            "all_steps": all(
                _approved(row) and not row.get("errors")
                for row in ids + faces + databases
            ),
        }
    document = any(
        _approved(row)
        and row.get("verification_method", "document") == "document"
        and row.get("issuing_state") == ("GHA" if attempt.identity_country_code == "GH" else "BRA")
        and row.get("document_type")
        in (
            {"Identity Card", "National ID", "National Identity Card"}
            if attempt.identity_country_code == "GH"
            else {"Identity Card", "Driver's License", "Passport"}
        )
        and _identity_matches(row, attempt)
        for row in ids
    )
    # Hosted Brazilian lookup verifies a selfie against the source, not liveness.
    lookup = any(
        _approved(row)
        and row.get("issuing_state") == "BRA"
        and _identity_matches(row, attempt)
        and row.get("verification_method") == "id_lookup"
        and isinstance(row.get("id_lookup"), dict)
        and row["id_lookup"].get("outcome") == "match"
        and isinstance(row["id_lookup"].get("face_match_score"), (int, float))
        and row["id_lookup"]["face_match_score"] >= 80
        for row in ids
    )
    biometric = False
    for report in databases:
        if (
            not _approved(report)
            or report.get("errors")
            or not _identity_matches(report.get("screened_data") or {}, attempt)
        ):
            continue
        for row in _rows(report.get("validations")):
            if (
                row.get("service_id") in {"bra_cpf_facial", "bra_unico_idcloud"}
                and row.get("outcome_code") == "MATCH"
            ):
                biometric = True
    evidence = (document and face) or (lookup and face) or biometric
    # Any required supplied identity/face/database feature that is not approved
    # prevents automatic approval, including when another branch did succeed.
    all_steps = all(_approved(row) for row in ids + faces + databases)
    return {
        "liveness": liveness,
        "identity_ownership": evidence,
        "all_steps": all_steps,
    }


@transaction.atomic
def _finish(attempt_id, *, status, checks, reference=None):
    seller_id = V.objects.values_list("seller_id", flat=True).get(pk=attempt_id)
    seller = SellerProfile.objects.select_for_update().get(pk=seller_id)
    item = V.objects.select_for_update().get(pk=attempt_id)
    previous = item.status
    # A Didit face/document match must NOT be represented as an NIA
    # biometric registry result. Hold Ghana in review pending an authorized
    # source-of-truth integration. This includes Didit's synthetic sandbox.
    if status == V.Status.VERIFIED and item.identity_country_code == "GH":
        checks["nia_authoritative_biometric_match"] = False
        status = V.Status.REVIEW
    if status == V.Status.VERIFIED:
        if seller.is_suspended:
            status = V.Status.REVIEW
        elif (
            item.tier == 2
            and item.identity_country_code != "GH"
            and not V.objects.filter(
                seller=seller,
                tier=1,
                provider="didit",
                status=V.Status.VERIFIED,
                identity_digest=item.identity_digest,
            ).exists()
        ):
            status = V.Status.REVIEW
        else:
            identity_filter = Q(identity_digest=item.identity_digest)
            if item.cpf_digest:
                identity_filter |= Q(cpf_digest=item.cpf_digest)
            duplicate = (
                V.objects.filter(identity_filter, status=V.Status.VERIFIED)
                .exclude(seller=seller)
                .exists()
            )
            if not duplicate:
                try:
                    with transaction.atomic():
                        claim, _ = VerifiedIdentityClaim.objects.get_or_create(
                            identity_digest=item.identity_digest,
                            defaults={"seller": seller},
                        )
                        duplicate = claim.seller_id != seller.pk
                except IntegrityError:
                    duplicate = True
            if duplicate:
                status = V.Status.REVIEW
                checks["duplicate_identity"] = False
    item.status = status
    item.automated_checks = checks
    item.provider_result = {
        V.Status.VERIFIED: "Required identity checks passed.",
        V.Status.REVIEW: "Verification needs review. Please contact support if it remains pending.",
        V.Status.REJECTED: "Verification could not be completed. Review your details and try again.",
        V.Status.PENDING: "Complete your secure verification, then refresh its status.",
    }[status]
    if checks.get("sandbox_standalone") or checks.get("sandbox_hosted"):
        item.provider_result = (
            "Sandbox test approved. No real identity check was performed."
            if status == V.Status.VERIFIED
            else "Sandbox test did not complete successfully. No real identity check was performed."
        )
    if reference:
        item.provider_reference = reference
    item.decided_at = (
        timezone.now() if status in {V.Status.VERIFIED, V.Status.REJECTED} else None
    )
    if status != V.Status.PENDING:
        item.verification_url = ""
    item.save()
    grant = status == V.Status.VERIFIED
    # Revocations/expiry are authoritative, even after an earlier approval.
    if grant:
        seller.verified_at = seller.verified_at or timezone.now()
        if item.tier == 2:
            seller.payment_verified_at = timezone.now()
    elif previous == V.Status.VERIFIED:
        seller.payment_verified_at = None
        if item.tier == 1:
            seller.verified_at = None
            # An old Tier 2 session must not reactivate payments after its
            # prerequisite was revoked, even if a later webhook says Approved.
            V.objects.filter(seller=seller, tier=2, provider="didit").update(
                status=V.Status.REJECTED,
                verification_url="",
                automated_checks={"tier1_revoked": True},
                decided_at=timezone.now(),
                provider_result="Verify your seller details again before starting a new payment identity check.",
            )
    seller.save(update_fields=("verified_at", "payment_verified_at", "updated_at"))
    if status != previous:
        record_audit_event(
            actor=None,
            action="verification.didit_status_changed",
            target=item,
            target_type="verification",
            target_label=str(item.id),
            metadata={"tier": item.tier, "status": status},
        )
        create_notification(
            user=seller.user,
            notification_type="verification",
            title=f"Tier {item.tier} verification updated",
            body=item.provider_result,
            href="/selling/verification",
        )
        if status == V.Status.REVIEW:
            create_admin_notifications(
                notification_type="verification",
                title="Seller verification needs review",
                body=f"Tier {item.tier} requires provider review.",
                href=f"/verifications/{item.id}",
                data={"verificationId": str(item.id), "tier": item.tier},
                preference="admin_verification_queue_alerts",
            )
    return item


def submit_details(
    *, seller, cpf, legal_name, birth_date, consent, first_name=None, last_name=None
):
    require_didit(seller)
    if not consent:
        raise ValidationError("Consent is required to verify your identity details.")
    if first_name is not None or last_name is not None:
        if (
            not isinstance(first_name, str)
            or not isinstance(last_name, str)
            or not first_name.strip()
            or not last_name.strip()
        ):
            raise ValidationError("Enter your first name and last name (surname).")
        first_name = " ".join(first_name.split())
        last_name = " ".join(last_name.split())
        legal_name = f"{first_name} {last_name}"
    if (
        not isinstance(legal_name, str)
        or len(legal_name.strip().split()) < 2
        or len(legal_name.strip()) > 160
    ):
        raise ValidationError("Enter your full legal name.")
    today = timezone.localdate()
    age = (
        today.year
        - birth_date.year
        - ((today.month, today.day) < (birth_date.month, birth_date.day))
    )
    if age < 18 or age > 120:
        raise ValidationError(
            "Seller identity verification is available to adults aged 18 or older."
        )
    if seller.country_code == "GH":
        number = normalize_identity_number(cpf, country_code="GH")
        digest = identity_digest(number, country_code="GH", identity_type="national_id")
        # Ghana Card must never be persisted as a scan or printed into logs.
        # Tier 1 collects only consented details; the Didit hosted journey
        # performs the biometric check in Tier 2.
        return _new_attempt(
            seller, 1,
            legal_name=legal_name.strip(),
            first_name=first_name or "",
            last_name=last_name or "",
            birth_date=birth_date,
            identity_country_code="GH",
            identity_type="national_id",
            identity_digest=digest,
            identity_masked=mask_identity(number, country_code="GH"),
            provider_result="Details received. Continue secure identity verification.",
            automated_checks={"details_recorded": True},
        )
    cpf = normalize_cpf(cpf)
    digest = identity_digest(cpf, country_code="BR", identity_type="cpf")
    if V.objects.filter(
        seller=seller, tier=1, provider="didit", status=V.Status.VERIFIED
    ).exists():
        raise ValidationError("Your seller details have already been verified.")
    item = _new_attempt(
        seller,
        1,
        legal_name=legal_name.strip(),
        first_name=first_name or "",
        last_name=last_name or "",
        birth_date=birth_date,
        identity_country_code="BR",
        identity_type="cpf",
        identity_digest=digest,
        identity_masked=mask_cpf(cpf),
        cpf_masked=mask_cpf(cpf),
        cpf_digest=cpf_digest(cpf),
    )
    try:
        data = DiditClient().check_details(
            cpf=cpf,
            name=item.legal_name,
            first_name=item.first_name,
            last_name=item.last_name,
            birth_date=birth_date,
            attempt_id=item.id,
        )
    except DiditUnavailable:
        return _finish(
            item.id, status=V.Status.REJECTED, checks={"provider_available": False}
        )
    report = data.get("database_validation")
    if not isinstance(report, dict):
        return _finish(
            item.id, status=V.Status.REVIEW, checks={"provider_response_valid": False}
        )
    reference = data.get("request_id")
    try:
        reference = str(UUID(reference))
    except (ValueError, TypeError, AttributeError):
        return _finish(
            item.id, status=V.Status.REVIEW, checks={"provider_response_valid": False}
        )
    sandbox = _sandbox_mode()
    if sandbox:
        # Didit returns a static mock in Sandbox, not applicant-specific registry
        # evidence. Only use its declared test outcome in isolated test databases.
        # Keep live per-field identity/correlation checks separate and unchanged.
        passed = (
            _approved(report)
            and report.get("match_type") == "full_match"
            and not report.get("errors")
        )
    else:
        passed = (
            details_passed(report)
            and _identity_matches(report.get("screened_data"), item)
            and data.get("vendor_data") == str(item.id)
        )
    if passed and settings.IS_PRODUCTION and not sandbox:
        # The standalone response does not identify the application's mode.
        # Confirm it through the stored session before granting a live badge;
        # a sandbox key otherwise returns a synthetic full-match response.
        try:
            decision = DiditClient().decision(reference)
            passed = (
                decision.get("environment") == settings.DIDIT_ENVIRONMENT
                and decision.get("session_id") == reference
                and decision.get("vendor_data") == str(item.id)
                and str(decision.get("status", "")).casefold() == "approved"
                and any(
                    details_passed(row)
                    and _identity_matches(row.get("screened_data"), item)
                    for row in _rows(decision.get("database_validations"))
                )
            )
        except DiditUnavailable:
            passed = False
    # A request timeout/outage/partial result is never evidence of a match.
    status = (
        V.Status.VERIFIED
        if passed
        else (
            V.Status.REJECTED
            if str(report.get("status", "")).lower() == "declined"
            else V.Status.REVIEW
        )
    )
    checks = {"sandbox_mock_approved" if sandbox else "details_match": passed}
    if sandbox:
        checks["sandbox_standalone"] = True
    return _finish(item.id, status=status, checks=checks, reference=reference)


def start_payment_verification(*, seller, consent):
    require_didit(seller, payment=True)
    if not consent:
        raise ValidationError(
            "Consent is required for identity and biometric verification."
        )
    tier1 = V.objects.filter(
        seller=seller, tier=1, provider="didit", status=V.Status.VERIFIED
    ).first()
    if not tier1:
        if seller.country_code == "GH":
            tier1 = V.objects.filter(
                seller=seller, tier=1, provider="didit",
                status__in=[V.Status.PENDING, V.Status.REVIEW],
            ).first()
        if not tier1:
            raise ValidationError("Complete Tier 1 seller details verification first.")
    if seller.payment_verified:
        raise ValidationError("Your payment identity has already been verified.")
    pending = V.objects.filter(
        seller=seller, tier=2, provider="didit", status=V.Status.PENDING
    ).first()
    if pending and pending.verification_url:
        # Check the current provider state before handing out a possibly expired link.
        return refresh(pending)
    item = _new_attempt(
        seller,
        2,
        legal_name=tier1.legal_name,
        first_name=tier1.first_name,
        last_name=tier1.last_name,
        birth_date=tier1.birth_date,
        identity_country_code=tier1.identity_country_code,
        identity_type=tier1.identity_type,
        identity_digest=tier1.identity_digest,
        identity_masked=tier1.identity_masked,
        cpf_masked=tier1.cpf_masked,
        cpf_digest=tier1.cpf_digest,
        workflow_id=(
            settings.DIDIT_GH_WORKFLOW_ID
            if seller.country_code == "GH"
            else settings.DIDIT_TIER2_WORKFLOW_ID
        ),
    )
    try:
        data = DiditClient().create_session(item)
        reference = str(UUID(data.get("session_id")))
        url = safe_session_url(data.get("url"))
        if not url:
            raise ValueError("Unexpected session URL")
    except (DiditUnavailable, ValueError, TypeError, AttributeError):
        return _finish(
            item.id, status=V.Status.REJECTED, checks={"provider_available": False}
        )
    item.provider_reference = reference
    item.verification_url = url
    item.save(update_fields=("provider_reference", "verification_url", "updated_at"))
    return item


def refresh(item, *, for_admin=False):
    if item.provider != "didit" or not item.provider_reference:
        return item
    # Hold the row lock through retrieval so concurrent refreshes cannot apply
    # an older response after a newer provider decision.
    with transaction.atomic():
        # Seller first everywhere: Tier 1 revocation also locks Tier 2 rows.
        # Taking the attempt lock first could deadlock concurrent tier updates.
        SellerProfile.objects.select_for_update().get(pk=item.seller_id)
        item = V.objects.select_for_update().get(pk=item.pk)
        if item.automated_checks.get("tier1_revoked"):
            return item
        if item.tier == 1 and item.automated_checks.get("sandbox_standalone"):
            if not _sandbox_mode():
                raise ValidationError(
                    "This is a sandbox test result. Start a new verification in the current environment."
                )
            # Standalone sandbox request IDs are mock references, not saved
            # hosted sessions. Retain the immediate response's checked outcome.
            return item
        if item.automated_checks.get("sandbox_hosted") and not _sandbox_mode():
            raise ValidationError(
                "This is a sandbox test result. Start a new verification in the current environment."
            )
        try:
            decision = DiditClient().decision(item.provider_reference)
        except DiditUnavailable as exc:
            if item.tier == 1 and _sandbox_mode() and exc.reason == "session_missing":
                raise ValidationError(
                    "Didit does not save sandbox seller-details checks as sessions (HTTP 404). "
                    "Reset this dev test verification and submit it again to use the immediate test result."
                    if for_admin
                    else "This test verification cannot be refreshed. Contact support to reset it and try again."
                ) from exc
            raise ValidationError(exc.admin_message if for_admin else str(exc)) from exc
        if (
            decision.get("session_id") != item.provider_reference
            or decision.get("vendor_data") != str(item.pk)
            or (item.tier == 2 and decision.get("workflow_id") != item.workflow_id)
        ):
            raise ValidationError(
                "The verification response does not match this request."
            )
        if (
            settings.IS_PRODUCTION
            and decision.get("environment") != settings.DIDIT_ENVIRONMENT
        ):
            return _finish(
                item.pk, status=V.Status.REVIEW, checks={"live_environment": False}
            )
        state = str(decision.get("status", "")).casefold()
        if item.tier == 1:
            checks = {
                "details_match": any(
                    details_passed(row)
                    and _identity_matches(row.get("screened_data"), item)
                    for row in _rows(decision.get("database_validations"))
                )
            }
        else:
            checks = _payment_checks(decision, item)
        if state == "approved":
            status = V.Status.VERIFIED if all(checks.values()) else V.Status.REVIEW
        elif state in {"declined", "expired", "kyc expired", "abandoned"}:
            status = V.Status.REJECTED
        elif state == "in review":
            status = V.Status.REVIEW
        else:
            status = V.Status.PENDING
        return _finish(item.pk, status=status, checks=checks)
