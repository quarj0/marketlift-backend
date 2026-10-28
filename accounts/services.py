from django.contrib.auth import update_session_auth_hash
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from audit.services import record_audit_event
from uploads.models import UploadAsset
from uploads.services import claim_upload
from marketlift.location.validators import validate_location_strings
from marketlift.markets.service import (
    normalize_enabled_country_code,
    profile_for_country_code,
)

from .models import AccountSettings, User


@transaction.atomic
def suspend_account(*, user, actor, reason: str, request=None):
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError({"reason": "A suspension reason is required."})
    if user.is_superuser:
        raise ValidationError(
            "A superuser account cannot be suspended through this action."
        )
    if not user.is_active and user.suspended_at:
        return user

    user.is_active = False
    user.suspended_at = timezone.now()
    user.suspension_reason = reason
    user.save(
        update_fields=("is_active", "suspended_at", "suspension_reason", "updated_at")
    )
    record_audit_event(
        actor=actor,
        action="account.suspended",
        target=user,
        target_type="user",
        target_label=user.full_name or user.email,
        metadata={"reason": reason},
        request=request,
    )
    return user


@transaction.atomic
def reactivate_account(*, user, actor, reason: str, request=None):
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError({"reason": "A reactivation reason is required."})
    from .models import AccountDeletionRequest
    from .recovery import CLOSED_BY_OWNER
    if user.deactivation_reason == CLOSED_BY_OWNER:
        raise ValidationError(
            "This account was closed by its owner. Use verified email recovery."
        )
    if AccountDeletionRequest.objects.filter(user=user).exists():
        raise ValidationError(
            "This account has an outstanding deletion request; "
            "support must resolve the privacy request before any reactivation."
        )
    if user.is_active and user.suspended_at is None and user.deactivated_at is None:
        return user
    if user.suspended_at is None and user.deactivated_at is None:
        # A new account awaiting its first inbox verification must not be
        # activated via the support/admin recovery path.
        raise ValidationError(
            "This account is awaiting email verification, not reactivation."
        )
    if not user.email_verified_at:
        # Even a pending registration that was subsequently suspended must
        # complete inbox ownership proof before any account can be restored.
        raise ValidationError(
            "Verify the account email before restoring account access."
        )

    previous_reason = user.suspension_reason
    user.is_active = True
    user.suspended_at = None
    user.suspension_reason = ""
    user.deactivated_at = None
    user.deactivation_reason = ""
    user.save(
        update_fields=(
            "is_active",
            "suspended_at",
            "suspension_reason",
            "deactivated_at",
            "deactivation_reason",
            "updated_at",
        )
    )
    record_audit_event(
        actor=actor,
        action="account.reactivated",
        target=user,
        target_type="user",
        target_label=user.full_name or user.email,
        metadata={"reason": reason, "previous_suspension_reason": previous_reason},
        request=request,
    )
    return user


def get_account_settings(user):
    profile = profile_for_country_code(user.country_code)
    return AccountSettings.objects.get_or_create(
        user=user,
        defaults={"language": profile.locale, "currency": profile.currency},
    )[0]


def _absolute_profile_asset_url(path: str, *, request=None) -> str:
    value = str(path or "").strip()
    if value.startswith(("https://", "http://")):
        return value
    if request is None:
        raise ValidationError(
            {"avatar": "A request context is required to attach this profile image."}
        )
    # Upload assets deliberately expose provider-neutral API paths. User.avatar_url
    # is a URLField, so persist the absolute API URL instead of the relative path.
    # Host validation and the trusted proxy scheme are handled by Django settings.
    return request.build_absolute_uri(value)


@transaction.atomic
def update_profile(*, user, data, avatar_upload=None, request=None):
    allowed = (
        "full_name",
        "email",
        "phone",
        "bio",
        "country_code",
        "state",
        "state_code",
        "city",
        "district",
    )
    email_changed = False

    if "email" in data and data["email"] is not None:
        email = User.objects.normalize_email(str(data["email"]).strip())
        if not email:
            raise ValidationError({"email": "Email is required."})
        if email.lower() != user.email.lower():
            if User.objects.filter(email__iexact=email).exclude(pk=user.pk).exists():
                raise ValidationError({"email": "Email is already in use."})
            data["email"] = email
            user.email_verified_at = None
            email_changed = True

    # Phone is optional, so a supplied blank/null value means "clear this field".
    # This is deliberately different from an omitted key, which means "leave it
    # unchanged" and is the normal PATCH/partial-update contract.
    if "phone" in data:
        raw_phone = data["phone"]
        phone = str(raw_phone).strip() if raw_phone is not None else ""
        phone = phone or None
        if phone != user.phone:
            if phone and User.objects.filter(phone=phone).exclude(pk=user.pk).exists():
                raise ValidationError({"phone": "Phone number is already in use."})
            user.phone_verified_at = None
        data["phone"] = phone

    country_changed = False
    if "country_code" in data and data["country_code"] is not None:
        data["country_code"] = normalize_enabled_country_code(data["country_code"])
        country_changed = data["country_code"] != user.country_code
        if country_changed and hasattr(user, "seller_profile"):
            # Seller inventory, payouts and KYC belong to the original market.
            # Re-labelling only the user would silently split that account
            # from its seller/payment country and weaken payment controls.
            raise ValidationError({
                "countryCode": (
                    "Your seller market is already assigned. Contact support "
                    "to transfer your seller account to another country."
                )
            })

    location_keys = {"country_code", "state", "state_code", "city", "district"}
    if location_keys.intersection(data):
        country_code = data.get("country_code", user.country_code)
        state = data.get("state", user.state)
        state_code = data.get("state_code", user.state_code)
        city = data.get("city", user.city)
        district = data.get("district", user.district)
        # Empty location remains valid on a buyer account. Once city/state values are
        # supplied, reuse the same country-aware validation used by listings.
        if any(
            str(value or "").strip() for value in (state, state_code, city, district)
        ):
            location = validate_location_strings(
                country_code=country_code,
                state=state,
                state_code=state_code,
                city=city,
                district=district,
            )
            data.update(location)
        else:
            data["country_code"] = country_code
            data["state"] = ""
            data["state_code"] = ""
            data["city"] = ""
            data["district"] = ""

    if "full_name" in data:
        data["full_name"] = str(data["full_name"] or "").strip()
        if not data["full_name"]:
            raise ValidationError({"fullName": "Full name is required."})

    for key in allowed:
        if key not in data:
            continue
        # phone=None is a valid explicit clear. Other optional text fields are
        # represented by empty strings, while required fields reject emptiness above.
        if data[key] is not None or key == "phone":
            setattr(user, key, data[key])

    if avatar_upload is not None:
        asset = claim_upload(
            asset=avatar_upload, user=user, purpose=UploadAsset.Purpose.AVATAR
        )
        user.avatar_url = _absolute_profile_asset_url(
            asset.preferred_image_url("thumbnail"), request=request
        )

    user.full_clean(exclude=("password",))
    user.save()

    if country_changed:
        # Currency is read-only in account settings; keep it aligned with
        # the successfully saved country rather than the old registration.
        account_settings = AccountSettings.objects.filter(user=user).first()
        if account_settings:
            account_settings.currency = profile_for_country_code(user.country_code).currency
            account_settings.save(update_fields=("currency", "updated_at"))

    if email_changed:
        from .auth_services import create_email_verification

        transaction.on_commit(lambda: create_email_verification(user=user))

    record_audit_event(
        actor=user,
        action="account.profile_updated",
        target=user,
        target_type="user",
        target_label=user.full_name or user.email,
        metadata={"emailChanged": email_changed},
        request=request,
    )
    return user


def change_password(*, request, user, current_password, new_password):
    from django.contrib.auth.password_validation import validate_password

    if not user.check_password(current_password):
        raise ValidationError({"currentPassword": "Current password is incorrect."})
    validate_password(new_password, user)
    user.set_password(new_password)
    user.save(update_fields=("password", "updated_at"))
    if request is not None:
        update_session_auth_hash(request, user)
    record_audit_event(
        actor=user,
        action="account.password_changed",
        target=user,
        target_type="user",
        target_label=user.full_name or user.email,
        request=request,
    )
    return True


@transaction.atomic
def deactivate_account(*, user, reason="", request=None):
    if user.is_superuser:
        raise ValidationError(
            "A superuser account cannot self-deactivate through this action."
        )
    user.is_active = False
    user.deactivated_at = timezone.now()
    user.deactivation_reason = (reason or "").strip()
    user.save(
        update_fields=(
            "is_active",
            "deactivated_at",
            "deactivation_reason",
            "updated_at",
        )
    )
    record_audit_event(
        actor=user,
        action="account.deactivated",
        target=user,
        target_type="user",
        target_label=user.full_name or user.email,
        metadata={"reason": user.deactivation_reason},
        request=request,
    )
    return True
