from datetime import time
import re

import strawberry
from django.core.exceptions import ValidationError
from django.db import transaction
from marketlift.location.validators import validate_location_strings
from marketlift.graphql.auth import (
    request_from_info,
    require_staff,
    require_seller,
    require_user,
)
from marketlift.graphql.errors import domain_error, not_found_error, validation_error
from sellers.models import SellerProfile, SellerSettings
from marketlift.markets.service import normalize_enabled_country_code
from sellers.services import (
    follow_seller,
    restore_seller,
    suspend_seller,
    unfollow_seller,
)
from .mappers import admin_seller_to_type, seller_to_type
from .types import (
    AdminSellerType,
    SellerProfileInput,
    SellerSettingsInput,
    SellerSettingsType,
    SellerType,
)


@strawberry.type
class SellerMutation:
    @strawberry.mutation
    def activate_selling(
        self,
        info: strawberry.Info,
        seller_type: str = "individual",
        display_name: str = "",
        country_code: str | None = None,
    ) -> SellerType:
        user = require_user(info)
        from platform_settings.models import PlatformConfiguration

        if not PlatformConfiguration.load().allow_seller_activation:
            raise domain_error(
                "Seller activation is temporarily disabled.",
                code="SELLER_ACTIVATION_DISABLED",
                status=409,
            )
        if seller_type not in SellerProfile.SellerType.values:
            raise domain_error(
                "Invalid seller type.", code="INVALID_SELLER_TYPE", status=422
            )
        try:
            market_country = normalize_enabled_country_code(
                country_code or user.country_code
            )
        except ValidationError as exc:
            raise validation_error(exc, code="SELLER_VALIDATION_ERROR") from exc
        seller, created = SellerProfile.objects.get_or_create(
            user=user,
            defaults={
                "seller_type": seller_type,
                "display_name": display_name.strip(),
                "country_code": market_country,
            },
        )
        if not created:
            seller.seller_type = seller_type
            seller.display_name = display_name.strip() or seller.display_name
            seller.save(update_fields=("seller_type", "display_name", "updated_at"))
        SellerSettings.objects.get_or_create(user_profile=seller)
        return seller_to_type(seller)

    @strawberry.mutation
    @transaction.atomic
    def update_my_seller_profile(
        self, info: strawberry.Info, input: SellerProfileInput
    ) -> SellerType:
        seller = require_seller(info)
        update_fields = []
        if input.public_phone is not None:
            phone = input.public_phone.strip()
            if phone and not re.fullmatch(r"\+[1-9]\d{6,14}", phone):
                raise validation_error(
                    ValidationError(
                        {"publicPhone": "Enter a valid phone number with country code."}
                    ),
                    code="SELLER_VALIDATION_ERROR",
                )
            seller.public_phone = phone
            update_fields.append("public_phone")
        if input.bio is not None:
            if len(input.bio.strip()) > 240:
                raise validation_error(
                    ValidationError({"bio": "Bio must be 240 characters or fewer."}),
                    code="SELLER_VALIDATION_ERROR",
                )
            seller.bio = input.bio.strip()
            update_fields.append("bio")
        if input.public_location is not None:
            values = {
                key: getattr(input.public_location, key).strip()
                for key in ("state", "state_code", "city", "district")
            }
            try:
                seller.public_location = (
                    validate_location_strings(
                        country_code=seller.country_code, **values
                    )
                    if any(values.values())
                    else {}
                )
            except ValidationError as exc:
                raise validation_error(exc, code="SELLER_VALIDATION_ERROR") from exc
            update_fields.append("public_location")
        if input.display_name is not None:
            display_name = input.display_name.strip()
            if not display_name:
                raise validation_error(
                    ValidationError({"displayName": "Display name cannot be empty."}),
                    code="SELLER_VALIDATION_ERROR",
                )
            seller.display_name = display_name
            update_fields.append("display_name")
        if input.seller_type is not None:
            if input.seller_type not in SellerProfile.SellerType.values:
                raise validation_error(
                    ValidationError({"sellerType": "Invalid seller type."}),
                    code="SELLER_VALIDATION_ERROR",
                )
            seller.seller_type = input.seller_type
            update_fields.append("seller_type")
            if input.seller_type == SellerProfile.SellerType.INDIVIDUAL:
                seller.store_address = ""
                seller.opens_at = None
                seller.closes_at = None
                update_fields.extend(("store_address", "opens_at", "closes_at"))
        if input.store_address is not None:
            store_address = input.store_address.strip()
            if len(store_address) > 255:
                raise validation_error(
                    ValidationError(
                        {
                            "storeAddress": "Store address must be 255 characters or fewer."
                        }
                    ),
                    code="SELLER_VALIDATION_ERROR",
                )
            seller.store_address = store_address
            update_fields.append("store_address")
        if input.opens_at is not None or input.closes_at is not None:
            opens_at = input.opens_at.strip() if input.opens_at is not None else None
            closes_at = input.closes_at.strip() if input.closes_at is not None else None
            if bool(opens_at) != bool(closes_at):
                raise validation_error(
                    ValidationError(
                        {
                            "workingHours": "Opening and closing times must be provided together."
                        }
                    ),
                    code="SELLER_VALIDATION_ERROR",
                )
            try:
                seller.opens_at = time.fromisoformat(opens_at) if opens_at else None
                seller.closes_at = time.fromisoformat(closes_at) if closes_at else None
            except ValueError as exc:
                raise validation_error(
                    ValidationError(
                        {
                            "workingHours": "Use valid 24-hour times, for example 09:00 and 18:00."
                        }
                    ),
                    code="SELLER_VALIDATION_ERROR",
                ) from exc
            update_fields.extend(("opens_at", "closes_at"))
        if update_fields:
            update_fields.append("updated_at")
            seller.save(update_fields=tuple(update_fields))
        if input.show_phone is not None:
            preferences = SellerSettings.objects.get_or_create(user_profile=seller)[0]
            preferences.show_phone = input.show_phone
            preferences.save(update_fields=("show_phone", "updated_at"))
        return seller_to_type(seller, owner=True)

    @strawberry.mutation
    def update_my_seller_settings(
        self, info: strawberry.Info, input: SellerSettingsInput
    ) -> SellerSettingsType:
        seller = require_seller(info)
        x = SellerSettings.objects.get_or_create(user_profile=seller)[0]
        for k in (
            "new_inquiry",
            "listing_status",
            "performance",
            "auto_renew",
            "show_phone",
            "vacation",
        ):
            v = getattr(input, k)
            if v is not None:
                setattr(x, k, v)
        x.save()
        return SellerSettingsType(
            new_inquiry=x.new_inquiry,
            listing_status=x.listing_status,
            performance=x.performance,
            auto_renew=x.auto_renew,
            show_phone=x.show_phone,
            vacation=x.vacation,
        )

    @strawberry.mutation
    def follow_seller(
        self, info: strawberry.Info, seller_id: strawberry.ID
    ) -> SellerType:
        user = require_user(info)
        try:
            seller = SellerProfile.objects.select_related("user").get(
                pk=str(seller_id), is_suspended=False, user__is_active=True
            )
            return seller_to_type(follow_seller(user=user, seller=seller))
        except SellerProfile.DoesNotExist as exc:
            raise not_found_error("Seller", code="SELLER_NOT_FOUND") from exc
        except ValidationError as exc:
            raise validation_error(exc, code="SELLER_VALIDATION_ERROR") from exc

    @strawberry.mutation
    def unfollow_seller(
        self, info: strawberry.Info, seller_id: strawberry.ID
    ) -> SellerType:
        user = require_user(info)
        try:
            seller = SellerProfile.objects.select_related("user").get(pk=str(seller_id))
            return seller_to_type(unfollow_seller(user=user, seller=seller))
        except SellerProfile.DoesNotExist as exc:
            raise not_found_error("Seller", code="SELLER_NOT_FOUND") from exc

    @strawberry.mutation
    def suspend_seller(
        self, info: strawberry.Info, seller_id: strawberry.ID, reason: str
    ) -> AdminSellerType:
        actor = require_staff(info, roles={"admin", "moderator"})
        try:
            s = SellerProfile.objects.select_related("user").get(pk=str(seller_id))
            return admin_seller_to_type(
                suspend_seller(
                    seller=s,
                    actor=actor,
                    reason=reason,
                    request=request_from_info(info),
                )
            )
        except SellerProfile.DoesNotExist:
            raise not_found_error("Seller", code="SELLER_NOT_FOUND")
        except ValidationError as e:
            raise validation_error(e, code="SELLER_VALIDATION_ERROR")

    @strawberry.mutation
    def restore_seller(
        self, info: strawberry.Info, seller_id: strawberry.ID, reason: str
    ) -> AdminSellerType:
        actor = require_staff(info, roles={"admin", "moderator"})
        try:
            s = SellerProfile.objects.select_related("user").get(pk=str(seller_id))
            return admin_seller_to_type(
                restore_seller(
                    seller=s,
                    actor=actor,
                    reason=reason,
                    request=request_from_info(info),
                )
            )
        except SellerProfile.DoesNotExist:
            raise not_found_error("Seller", code="SELLER_NOT_FOUND")
        except ValidationError as e:
            raise validation_error(e, code="SELLER_VALIDATION_ERROR")
