import strawberry
from django.core.exceptions import ValidationError

from marketlift.graphql.auth import request_from_info, require_seller, require_staff
from marketlift.graphql.errors import (
    finality_validation_error,
    not_found_error,
    validation_error,
)
from verifications.models import VerificationSubmission
from verifications.services import (
    approve_verification,
    move_to_review,
    reject_verification,
    submit_verification,
)
from .inputs import VerificationSubmissionInput
from .mappers import verification_to_type
from .types import VerificationType


def _get(id):
    try:
        return VerificationSubmission.objects.select_related(
            "seller", "seller__user"
        ).get(pk=str(id))
    except (VerificationSubmission.DoesNotExist, ValueError, ValidationError) as exc:
        raise not_found_error("Verification", code="VERIFICATION_NOT_FOUND") from exc


@strawberry.type
class VerificationMutation:
    @strawberry.mutation
    def submit_seller_verification(
        self, info: strawberry.Info, input: VerificationSubmissionInput
    ) -> VerificationType:
        seller = require_seller(info)
        try:
            from verifications.didit_services import available, submit_details

            legal_name = input.legal_name or ""
            if input.first_name is not None or input.last_name is not None:
                if (
                    not (input.first_name or "").strip()
                    or not (input.last_name or "").strip()
                ):
                    raise ValidationError(
                        "Enter your first name and last name (surname)."
                    )
                legal_name = " ".join(
                    (input.first_name.strip(), input.last_name.strip())
                )
            if available(seller):
                country = seller.country_code
                accepted_identity = (
                    ("cpf",) if country == "BR" else ("national_id",)
                )
                if input.country_code not in (None, country) or input.identity_type not in (None, *accepted_identity):
                    raise ValidationError("Use the identity document required for your seller market.")
                item = submit_details(
                    seller=seller,
                    cpf=input.identity_number or input.cpf or "",
                    legal_name=legal_name,
                    first_name=input.first_name,
                    last_name=input.last_name,
                    birth_date=input.birth_date,
                    consent=input.consent,
                )
                return verification_to_type(item)
            item = submit_verification(
                seller=seller,
                identity_number=input.identity_number,
                identity_type=input.identity_type,
                country_code=input.country_code,
                cpf=input.cpf,
                legal_name=legal_name,
                birth_date=input.birth_date,
                document_type=input.document_type or "",
                document_front_url=input.document_front_url or "",
                document_back_url=input.document_back_url or "",
                selfie_url=input.selfie_url or "",
                request=request_from_info(info),
            )
        except ValidationError as exc:
            raise validation_error(exc, code="VERIFICATION_VALIDATION_ERROR") from exc
        return verification_to_type(item)

    @strawberry.mutation
    def start_payment_identity_verification(
        self, info: strawberry.Info, consent: bool
    ) -> VerificationType:
        from verifications.didit_services import start_payment_verification

        try:
            item = start_payment_verification(
                seller=require_seller(info), consent=consent
            )
        except ValidationError as exc:
            raise validation_error(exc, code="VERIFICATION_VALIDATION_ERROR") from exc
        return verification_to_type(item)

    @strawberry.mutation
    def refresh_seller_verification(
        self, info: strawberry.Info, id: strawberry.ID
    ) -> VerificationType:
        from verifications.didit_services import refresh

        seller = require_seller(info)
        try:
            item = VerificationSubmission.objects.get(
                pk=str(id), seller=seller, provider="didit"
            )
        except (
            VerificationSubmission.DoesNotExist,
            ValueError,
            ValidationError,
        ) as exc:
            raise not_found_error("Verification") from exc
        # Limit provider reads independently from billable verification attempts.
        from django.core.cache import cache

        key = f"didit:refresh:{item.pk}"
        if cache.add(key, True, timeout=10):
            try:
                item = refresh(item)
            except ValidationError as exc:
                cache.delete(key)
                raise validation_error(
                    exc, code="VERIFICATION_REFRESH_UNAVAILABLE"
                ) from exc
        return verification_to_type(item)

    @strawberry.mutation
    def refresh_didit_verification(
        self, info: strawberry.Info, id: strawberry.ID
    ) -> VerificationType:
        from verifications.didit_services import refresh

        require_staff(info, roles={"admin", "moderator"})
        try:
            item = refresh(_get(id), for_admin=True)
        except ValidationError as exc:
            raise validation_error(
                exc, code="VERIFICATION_REFRESH_UNAVAILABLE"
            ) from exc
        return verification_to_type(item)

    @strawberry.mutation
    def move_verification_to_review(
        self, info: strawberry.Info, id: strawberry.ID, note: str = ""
    ) -> VerificationType:
        actor = require_staff(info, roles={"admin", "moderator"})
        try:
            item = move_to_review(
                verification=_get(id),
                actor=actor,
                note=note,
                request=request_from_info(info),
            )
        except ValidationError as exc:
            raise finality_validation_error(
                exc,
                final_code="VERIFICATION_FINAL",
                default_code="VERIFICATION_VALIDATION_ERROR",
            ) from exc
        return verification_to_type(item)

    @strawberry.mutation
    def approve_verification(
        self, info: strawberry.Info, id: strawberry.ID, note: str = ""
    ) -> VerificationType:
        actor = require_staff(info, roles={"admin", "moderator"})
        try:
            item = approve_verification(
                verification=_get(id),
                actor=actor,
                note=note,
                request=request_from_info(info),
            )
        except ValidationError as exc:
            raise finality_validation_error(
                exc,
                final_code="VERIFICATION_FINAL",
                default_code="VERIFICATION_VALIDATION_ERROR",
            ) from exc
        return verification_to_type(item)

    @strawberry.mutation
    def reject_verification(
        self, info: strawberry.Info, id: strawberry.ID, note: str
    ) -> VerificationType:
        actor = require_staff(info, roles={"admin", "moderator"})
        try:
            item = reject_verification(
                verification=_get(id),
                actor=actor,
                note=note,
                request=request_from_info(info),
            )
        except ValidationError as exc:
            raise finality_validation_error(
                exc,
                final_code="VERIFICATION_FINAL",
                default_code="VERIFICATION_VALIDATION_ERROR",
            ) from exc
        return verification_to_type(item)
