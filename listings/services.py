from __future__ import annotations

import json

from decimal import Decimal, InvalidOperation
from datetime import date

from django.conf import settings
from marketlift.markets.service import default_country_code
from django.contrib.gis.geos import Point
from django.core.exceptions import ValidationError
from django.db import transaction, models
from django.utils import timezone

from categories.models import Category, CategoryField, CategoryFieldOptionDependency
from categories.options import VEHICLE_CATEGORY_SLUGS
from subscriptions.services import get_effective_plan, lock_seller_entitlements
from uploads.models import UploadAsset
from uploads.services import claim_upload, retire_upload
from marketlift.location.tokens import decode_location_token
from marketlift.location.validators import (
    validate_coordinates,
    validate_location_strings,
)

from .models import Listing, ListingAttribute, ListingMedia

FINAL_STATUSES = {Listing.Status.REJECTED, Listing.Status.REMOVED}
PUBLISHABLE_STATUSES = {
    Listing.Status.DRAFT,
    Listing.Status.PAUSED,
    Listing.Status.EXPIRED,
}
ACTIVE_LIMIT_STATUSES = {Listing.Status.PUBLISHED, Listing.Status.UNDER_REVIEW}


def _normalize_listing_condition(value: str) -> str:
    aliases = {
        "New": Listing.Condition.NEW,
        "Like new": Listing.Condition.LIKE_NEW,
        "Brand New": Listing.Condition.NEW,
        "Refurbished": Listing.Condition.LIKE_NEW,
        "Used": Listing.Condition.USED,
    }
    candidate = (value or "").strip()
    return str(aliases.get(candidate, candidate))


def _resolve_listing_location(
    *,
    state: str = "",
    state_code: str = "",
    city: str = "",
    district: str = "",
    country_code: str | None = None,
    latitude=None,
    longitude=None,
    location_token: str | None = None,
) -> dict:
    if location_token:
        resolved = decode_location_token(location_token)
        strings = validate_location_strings(
            state=resolved["state"],
            state_code=resolved["state_code"],
            city=resolved["city"],
            district=resolved["district"],
            country_code=resolved["country_code"],
        )
        lat, lng = validate_coordinates(
            resolved["latitude"], resolved["longitude"], required=True
        )
        return {
            **strings,
            "location_point": Point(lng, lat, srid=4326),
            "location_provider": resolved["provider"],
            "location_provider_id": resolved["provider_id"],
        }

    if getattr(settings, "MARKETLIFT_REQUIRE_RESOLVED_LISTING_LOCATION", False):
        raise ValidationError(
            {"location_token": "Select one of the suggested locations."}
        )

    strings = validate_location_strings(
        state=state,
        state_code=state_code,
        city=city,
        district=district,
        country_code=country_code or default_country_code(),
    )
    lat, lng = validate_coordinates(latitude, longitude)
    return {
        **strings,
        "location_point": Point(lng, lat, srid=4326) if lat is not None else None,
        "location_provider": "",
        "location_provider_id": "",
    }


def _location_input_matches_listing(
    listing: Listing,
    *,
    state: str,
    state_code: str,
    city: str,
    district: str,
    country_code: str | None,
    latitude,
    longitude,
) -> bool:
    submitted_strings = (
        (state or "").strip(),
        (state_code or "").strip().upper(),
        (city or "").strip(),
        (district or "").strip(),
        (country_code or listing.country_code or "").strip().upper(),
    )
    stored_strings = (
        listing.state,
        listing.state_code.upper(),
        listing.city,
        listing.district,
        listing.country_code.upper(),
    )
    if submitted_strings != stored_strings:
        return False

    if latitude is None and longitude is None:
        return True
    if latitude is None or longitude is None or listing.location_point is None:
        return False
    try:
        return (
            abs(float(latitude) - listing.location_point.y) < 0.000001
            and abs(float(longitude) - listing.location_point.x) < 0.000001
        )
    except (TypeError, ValueError):
        return False


def _stored_listing_location(listing: Listing) -> dict:
    return {
        "state": listing.state,
        "state_code": listing.state_code,
        "city": listing.city,
        "district": listing.district,
        "country_code": listing.country_code,
        "location_point": listing.location_point,
        "location_provider": listing.location_provider,
        "location_provider_id": listing.location_provider_id,
    }


def _validate_scalar(field: CategoryField, value):
    if field.field_type == CategoryField.FieldType.MULTISELECT:
        if isinstance(value, str):
            value = [value]  # Legacy single-choice values.
        if not isinstance(value, list) or not 1 <= len(value) <= 12:
            raise ValidationError(
                {field.key: f"Choose at least one valid {field.label}."}
            )
        options = {
            token.casefold(): option_value
            for option_value, option_label in field.options.filter(
                active=True
            ).values_list("value", "label")
            for token in (option_value, option_label)
        }
        selected = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise ValidationError({field.key: f"Invalid choice for {field.label}."})
            canonical = options.get(item.strip().casefold())
            if canonical is None:
                raise ValidationError({field.key: f"Invalid choice for {field.label}."})
            if canonical not in selected:
                selected.append(canonical)
        return selected

    if field.field_type in {
        CategoryField.FieldType.TEXT,
        CategoryField.FieldType.TEXTAREA,
    }:
        if not isinstance(value, str):
            raise ValidationError({field.key: f"{field.label} must be text."})
        return value.strip()

    if field.field_type == CategoryField.FieldType.SELECT:
        if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
            raise ValidationError(
                {field.key: f"{field.label} must be a selected or typed value."}
            )
        candidate = str(value).strip()
        if not candidate:
            raise ValidationError({field.key: f"{field.label} cannot be empty."})
        if field.key == "year":
            try:
                max_year = date.today().year
                if field.category.slug in VEHICLE_CATEGORY_SLUGS:
                    max_year += 1
                if int(candidate) > max_year:
                    raise ValidationError(
                        {field.key: f"{field.label} cannot be in the future."}
                    )
            except ValueError:
                pass

        # Normalize a typed option label/value back to the canonical option value.
        # Example: typing "Apple" stores "apple" when that option exists.
        options = list(field.options.filter(active=True).values_list("value", "label"))
        candidate_folded = candidate.casefold()
        for option_value, option_label in options:
            if candidate_folded in {option_value.casefold(), option_label.casefold()}:
                return option_value

        if field.allow_custom_value:
            return candidate

        raise ValidationError({field.key: f"Invalid option for {field.label}."})

    if field.field_type == CategoryField.FieldType.BOOLEAN:
        if not isinstance(value, bool):
            raise ValidationError({field.key: f"{field.label} must be true or false."})
        return value

    if field.field_type == CategoryField.FieldType.NUMBER:
        if isinstance(value, bool):
            raise ValidationError({field.key: f"{field.label} must be a number."})
        try:
            number = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            raise ValidationError({field.key: f"{field.label} must be a number."})
        if field.min_value is not None and number < field.min_value:
            raise ValidationError(
                {field.key: f"{field.label} must be at least {field.min_value}."}
            )
        if field.max_value is not None and number > field.max_value:
            raise ValidationError(
                {field.key: f"{field.label} must be at most {field.max_value}."}
            )
        return number

    raise ValidationError({field.key: f"Unsupported field type: {field.field_type}."})


def validate_listing_payload(
    *, category: Category, price, condition: str, attributes: dict | None
):
    errors: dict[str, str] = {}

    if category.pricing_mode == Category.PricingMode.REQUIRED and price is None:
        errors["price"] = "Price is required for this category."

    if category.condition_enabled:
        allowed_conditions = list(
            category.condition_options or Listing.Condition.values
        )
        if category.condition_required and not condition:
            errors["condition"] = "Condition is required for this category."
        elif condition and condition not in allowed_conditions:
            errors["condition"] = (
                "Invalid condition for this category. Choose one of: "
                + ", ".join(allowed_conditions)
                + "."
            )
    elif condition:
        errors["condition"] = "Condition is disabled for this category."

    attributes = attributes or {}
    fields = list(
        category.fields.select_related("depends_on")
        .prefetch_related("options", "depends_on__options")
        .all()
    )
    known_keys = {field.key for field in fields}
    unknown = set(attributes) - known_keys
    if unknown:
        errors["attributes"] = f"Unknown category fields: {', '.join(sorted(unknown))}."

    normalized: dict[str, tuple[CategoryField, object]] = {}
    for field in fields:
        if not field.active:
            continue
        raw = attributes.get(field.key)
        if raw is None or raw == "" or raw == []:
            if field.required:
                errors[field.key] = f"{field.label} is required."
            continue
        try:
            normalized[field.key] = (field, _validate_scalar(field, raw))
        except ValidationError as exc:
            for key, messages in exc.message_dict.items():
                errors[key] = (
                    messages[0] if isinstance(messages, list) else str(messages)
                )

    # Enforce cascading relationships after scalar normalization.
    for field in fields:
        if not field.depends_on_id or field.key not in normalized:
            continue

        child_value = str(normalized[field.key][1])
        child_option = field.options.filter(active=True, value=child_value).first()

        parent_field = field.depends_on
        parent_entry = normalized.get(parent_field.key)

        if child_option is None:
            # Unknown values are still allowed through "Other / Not listed", but a
            # known catalog model cannot be paired with the wrong selected brand.
            known_option = field.options.filter(
                models.Q(value__iexact=child_value)
                | models.Q(label__iexact=child_value)
            ).first()
            if known_option is not None and parent_entry is not None:
                parent_value = str(parent_entry[1])
                parent_option = parent_field.options.filter(
                    active=True,
                    value=parent_value,
                ).first()
                if (
                    parent_option is not None
                    and not CategoryFieldOptionDependency.objects.filter(
                        option=known_option,
                        parent_option=parent_option,
                    ).exists()
                ):
                    errors[field.key] = (
                        f"{field.label} does not belong to the selected "
                        f"{parent_field.label}."
                    )
            continue
        if parent_entry is None:
            errors[field.key] = f"Choose {parent_field.label} before {field.label}."
            continue

        parent_value = str(parent_entry[1])
        parent_option = parent_field.options.filter(
            active=True, value=parent_value
        ).first()
        if parent_option is None:
            if parent_field.allow_custom_value:
                continue
            errors[field.key] = (
                f"Choose a valid {field.label} for the selected {parent_field.label}."
            )
            continue

        if not CategoryFieldOptionDependency.objects.filter(
            option=child_option, parent_option=parent_option
        ).exists():
            errors[field.key] = (
                f"Invalid combination for {parent_field.label} and {field.label}."
            )

    if errors:
        raise ValidationError(errors)
    return normalized


def _write_attributes(
    listing: Listing, normalized: dict[str, tuple[CategoryField, object]]
):
    ListingAttribute.objects.filter(listing=listing).exclude(
        key__in=normalized.keys()
    ).delete()
    for key, (field, value) in normalized.items():
        defaults = {
            "field": field,
            "label_snapshot": field.label,
            "field_type_snapshot": field.field_type,
            "text_value": None,
            "number_value": None,
            "boolean_value": None,
        }
        if field.field_type == CategoryField.FieldType.MULTISELECT:
            defaults["text_value"] = json.dumps(value, ensure_ascii=False)
        elif field.field_type == CategoryField.FieldType.NUMBER:
            defaults["number_value"] = value
        elif field.field_type == CategoryField.FieldType.BOOLEAN:
            defaults["boolean_value"] = value
        else:
            defaults["text_value"] = value
        ListingAttribute.objects.update_or_create(
            listing=listing,
            key=key,
            defaults=defaults,
        )


def _perceptual_hash_distance(left: str, right: str) -> int:
    try:
        return (int(left, 16) ^ int(right, 16)).bit_count()
    except (TypeError, ValueError):
        return 999


def _listing_max_images(category: Category) -> int:
    """Return the photo cap for a listing category.

    Vehicles need more angles/details, property needs room/area coverage, and
    ordinary marketplace goods keep the tighter default cap.
    """
    from platform_settings.services import get_platform_configuration

    root = category
    seen = set()
    while root.parent_id and root.parent_id not in seen:
        seen.add(root.pk)
        root = root.parent
    if root.slug == "vehicles":
        return 10
    if root.slug in {"properties", "property"}:
        return 7
    return get_platform_configuration().max_listing_images


def _listing_min_images(category: Category) -> int:
    """Jobs and professional services are text-first; goods keep the platform limit."""
    from platform_settings.services import get_platform_configuration

    root = category
    photo_ancestors = set()
    while root and root.pk not in photo_ancestors:
        photo_ancestors.add(root.pk)
        if root.minimum_images is not None:
            return root.minimum_images
        root = root.parent if root.parent_id else None
    root = category
    seen = set()
    while root.parent_id and root.parent_id not in seen:
        seen.add(root.pk)
        root = root.parent
    if root.slug in {"jobs", "services"}:
        return 0
    return get_platform_configuration().min_listing_images


def validate_listing_photo_count(listing: Listing) -> None:
    """Validate persisted listing photos before the listing becomes public."""
    image_count = listing.media.count()
    max_images = _listing_max_images(listing.category)
    min_images = _listing_min_images(listing.category)
    if image_count < min_images:
        raise ValidationError(
            {
                "images": (
                    f"Add at least {min_images} photos before publishing. "
                    f"You currently have {image_count}."
                )
            }
        )
    if image_count > max_images:
        raise ValidationError(
            {
                "images": (
                    f"Use no more than {max_images} photos before publishing. "
                    f"You currently have {image_count}."
                )
            }
        )


def _write_media(
    listing: Listing,
    *,
    owner,
    image_urls: list[str] | None,
    image_upload_ids: list | None,
):
    if image_urls is None and image_upload_ids is None:
        return

    current_uploads = [
        media.upload
        for media in listing.media.select_related("upload")
        if media.upload_id
    ]

    if image_upload_ids is not None:
        from platform_settings.services import get_platform_configuration

        max_images = _listing_max_images(listing.category)
        ordered_ids = [str(value) for value in image_upload_ids]
        if len(ordered_ids) > max_images:
            raise ValidationError(
                {"images": f"A listing can have at most {max_images} images."}
            )
        if len(set(ordered_ids)) != len(ordered_ids):
            raise ValidationError(
                {"images": "The same upload cannot be attached twice."}
            )
        assets = {
            str(asset.id): asset
            for asset in UploadAsset.objects.filter(id__in=ordered_ids)
        }
        if len(assets) != len(ordered_ids):
            raise ValidationError(
                {"images": "One or more image uploads were not found."}
            )
        seen_checksums = set()
        seen_hashes = []
        for asset_id in ordered_ids:
            asset = assets[asset_id]
            checksum = (asset.checksum_sha256 or "").strip()
            perceptual_hash = str(
                (asset.metadata or {}).get("perceptual_hash") or ""
            ).strip()
            if checksum and checksum in seen_checksums:
                raise ValidationError({"images": "This image is already uploaded."})
            if perceptual_hash and any(
                _perceptual_hash_distance(perceptual_hash, previous) <= 3
                for previous in seen_hashes
            ):
                raise ValidationError({"images": "This image is already uploaded."})
            if checksum:
                seen_checksums.add(checksum)
            if perceptual_hash:
                seen_hashes.append(perceptual_hash)

        current_ids = {str(item.id) for item in current_uploads}
        resolved = []
        for asset_id in ordered_ids:
            asset = assets[asset_id]
            if asset_id not in current_ids:
                asset = claim_upload(
                    asset=asset, user=owner, purpose=UploadAsset.Purpose.LISTING_IMAGE
                )
            elif asset.owner_id != owner.pk:
                raise ValidationError(
                    {"images": "A listing image belongs to another account."}
                )
            resolved.append(asset)

        listing.media.all().delete()
        ListingMedia.objects.bulk_create(
            [
                ListingMedia(
                    listing=listing,
                    upload=asset,
                    url=asset.content_url,
                    sort_order=index,
                    is_primary=index == 0,
                )
                for index, asset in enumerate(resolved)
            ]
        )
        retained_ids = {asset.id for asset in resolved}
        for old in current_uploads:
            if old.id not in retained_ids:
                retire_upload(asset=old)
        return

    # Backward-compatible external URL path while the frontend is migrated to
    # prepared upload IDs. It is intentionally separate from object storage.
    from platform_settings.services import get_platform_configuration

    max_images = _listing_max_images(listing.category)
    urls = [url for url in (image_urls or []) if url]
    if len(urls) > max_images:
        raise ValidationError(
            {"images": f"A listing can have at most {max_images} images."}
        )
    listing.media.all().delete()
    ListingMedia.objects.bulk_create(
        [
            ListingMedia(
                listing=listing, url=url, sort_order=index, is_primary=index == 0
            )
            for index, url in enumerate(urls)
        ]
    )
    for old in current_uploads:
        retire_upload(asset=old)


def _write_video(listing: Listing, *, owner, video_upload_id=None, remove_video=False):
    if video_upload_id is None and not remove_video:
        return
    previous = listing.video_upload
    if remove_video:
        listing.video_upload = None
        listing.save(update_fields=("video_upload", "updated_at"))
        if previous:
            retire_upload(asset=previous)
        return
    try:
        asset = UploadAsset.objects.get(pk=video_upload_id)
    except (UploadAsset.DoesNotExist, ValueError) as exc:
        raise ValidationError({"video": "Video upload was not found."}) from exc
    asset = claim_upload(
        asset=asset, user=owner, purpose=UploadAsset.Purpose.LISTING_VIDEO
    )
    listing.video_upload = asset
    listing.save(update_fields=("video_upload", "updated_at"))
    if previous and previous.pk != asset.pk:
        retire_upload(asset=previous)


@transaction.atomic
def create_listing(
    *,
    seller,
    category: Category,
    title: str,
    description: str,
    price=None,
    condition: str = "",
    negotiable: bool = False,
    state: str = "",
    state_code: str = "",
    city: str = "",
    district: str = "",
    country_code: str | None = None,
    latitude=None,
    longitude=None,
    location_token: str | None = None,
    attributes: dict | None = None,
    image_urls: list[str] | None = None,
    image_upload_ids: list | None = None,
    video_upload_id=None,
    remove_video: bool = False,
):
    condition = _normalize_listing_condition(condition)
    if seller.is_suspended:
        raise ValidationError("Selling access is suspended.")
    if not category.active:
        raise ValidationError("This category is not accepting listings.")

    normalized = validate_listing_payload(
        category=category,
        price=price,
        condition=condition,
        attributes=attributes,
    )
    location = _resolve_listing_location(
        state=state,
        state_code=state_code,
        city=city,
        district=district,
        country_code=country_code or seller.country_code,
        latitude=latitude,
        longitude=longitude,
        location_token=location_token,
    )
    if location["country_code"] != seller.country_code:
        raise ValidationError(
            {"countryCode": "Listing country must match the seller market."}
        )
    listing = Listing.objects.create(
        seller=seller,
        category=category,
        title=title.strip(),
        description=description.strip(),
        price=price,
        condition=condition,
        negotiable=negotiable,
        state=location["state"],
        state_code=location["state_code"],
        city=location["city"],
        district=location["district"],
        country_code=location["country_code"],
        location_point=location["location_point"],
        location_provider=location["location_provider"],
        location_provider_id=location["location_provider_id"],
    )
    _write_attributes(listing, normalized)
    _write_media(
        listing,
        owner=seller.user,
        image_urls=image_urls,
        image_upload_ids=image_upload_ids,
    )
    _write_video(
        listing,
        owner=seller.user,
        video_upload_id=video_upload_id,
        remove_video=remove_video,
    )
    return listing


@transaction.atomic
def update_listing(
    *,
    listing: Listing,
    category: Category,
    title: str,
    description: str,
    price=None,
    condition: str = "",
    negotiable: bool = False,
    state: str = "",
    state_code: str = "",
    city: str = "",
    district: str = "",
    country_code: str | None = None,
    latitude=None,
    longitude=None,
    location_token: str | None = None,
    attributes: dict | None = None,
    image_urls: list[str] | None = None,
    image_upload_ids: list | None = None,
    video_upload_id=None,
    remove_video: bool = False,
):
    previous_category = listing.category
    category_changed = category.pk != listing.category_id
    condition = _normalize_listing_condition(condition)
    if listing.seller_deleted_at is not None:
        raise ValidationError("A deleted listing cannot be edited.")
    if listing.status in FINAL_STATUSES:
        raise ValidationError("A rejected or removed listing cannot be edited.")
    if listing.seller.is_suspended:
        raise ValidationError("Selling access is suspended.")
    if not category.active:
        raise ValidationError("This category is not accepting listings.")
    if image_urls is None and image_upload_ids is None:
        retained_image_count = listing.media.count()
        max_images = _listing_max_images(category)
        if retained_image_count > max_images:
            raise ValidationError(
                {"images": f"A listing can have at most {max_images} images."}
            )

    normalized = validate_listing_payload(
        category=category,
        price=price,
        condition=condition,
        attributes=attributes,
    )
    if not location_token and _location_input_matches_listing(
        listing,
        state=state,
        state_code=state_code,
        city=city,
        district=district,
        country_code=country_code,
        latitude=latitude,
        longitude=longitude,
    ):
        location = _stored_listing_location(listing)
    else:
        location = _resolve_listing_location(
            state=state,
            state_code=state_code,
            city=city,
            district=district,
            country_code=country_code or listing.seller.country_code,
            latitude=latitude,
            longitude=longitude,
            location_token=location_token,
        )
    if location["country_code"] != listing.seller.country_code:
        raise ValidationError(
            {"countryCode": "Listing country must match the seller market."}
        )
    listing.category = category
    listing.title = title.strip()
    listing.description = description.strip()
    listing.price = price
    listing.condition = condition
    listing.negotiable = negotiable
    listing.state = location["state"]
    listing.state_code = location["state_code"]
    listing.city = location["city"]
    listing.district = location["district"]
    listing.country_code = location["country_code"]
    listing.location_point = location["location_point"]
    listing.location_provider = location["location_provider"]
    listing.location_provider_id = location["location_provider_id"]
    listing.save()
    _write_attributes(listing, normalized)
    _write_media(
        listing,
        owner=listing.seller.user,
        image_urls=image_urls,
        image_upload_ids=image_upload_ids,
    )
    _write_video(
        listing,
        owner=listing.seller.user,
        video_upload_id=video_upload_id,
        remove_video=remove_video,
    )
    if category_changed:
        # A category correction must satisfy the new category's photo rules.
        if listing.status == Listing.Status.PUBLISHED:
            validate_listing_photo_count(listing)
        # Reconfirm checkout/fulfilment against the new category's commerce policy.
        from payments.commerce_models import ListingCommerceSettings
        from audit.services import record_audit_event

        ListingCommerceSettings.objects.filter(listing=listing).update(checkout_enabled=False, updated_at=timezone.now())
        record_audit_event(
            actor=listing.seller.user, action="listing.category_changed", target=listing,
            target_type="listing", target_label=listing.title,
            metadata={"previous_category": previous_category.slug if previous_category else "", "category": category.slug},
        )
    return listing


def active_listing_quota_queryset(seller):
    """Count only listings that still occupy a seller's active plan slots."""
    return seller.listings.filter(
        status__in=ACTIVE_LIMIT_STATUSES, seller_deleted_at__isnull=True
    )


def enforce_listing_limit(seller, *, excluding_listing=None):
    plan = get_effective_plan(seller)
    if not plan:
        raise ValidationError("Seller plans have not been configured.")
    query = active_listing_quota_queryset(seller)
    if excluding_listing is not None:
        query = query.exclude(pk=excluding_listing.pk)
    if query.count() >= plan.listing_limit:
        raise ValidationError(
            f"Your {plan.name} plan allows {plan.listing_limit} active listings."
        )
    return plan


@transaction.atomic
def publish_listing(listing: Listing):
    # Keep the quota check and the state transition serialized for this one
    # seller, including Free sellers who have no paid subscription row. Re-read
    # the exact owned listing after waiting, so repeated publication remains
    # idempotent and a concurrent deletion cannot be resurrected.
    seller = lock_seller_entitlements(listing.seller_id)
    try:
        listing.refresh_from_db(
            from_queryset=Listing.objects.select_for_update(of=("self",)).filter(
                seller_id=seller.pk,
            )
        )
    except Listing.DoesNotExist as exc:
        raise ValidationError("The listing is unavailable.") from exc
    listing.seller = seller
    if listing.seller_deleted_at is not None:
        raise ValidationError("A deleted listing cannot be published.")
    if listing.seller.is_suspended:
        raise ValidationError("Selling access is suspended.")
    if listing.status == Listing.Status.PUBLISHED:
        return listing
    if listing.status not in PUBLISHABLE_STATUSES:
        raise ValidationError(
            f"Listing cannot be published from status '{listing.status}'."
        )
    if not listing.category_id or not listing.category.active:
        raise ValidationError("The listing category is unavailable.")

    # Re-validate persisted category-specific values before making the listing public.
    attributes = {item.key: item.value for item in listing.attribute_values.all()}
    validate_listing_payload(
        category=listing.category,
        price=listing.price,
        condition=listing.condition,
        attributes=attributes,
    )
    from datetime import timedelta
    from platform_settings.models import PlatformConfiguration

    config = PlatformConfiguration.load()
    validate_listing_photo_count(listing)

    if (
        settings.MARKETLIFT_IDENTITY_VERIFICATION_ENABLED
        and config.seller_verification_required
        and not listing.seller.verified
    ):
        raise ValidationError(
            "Seller verification is required before publishing listings."
        )

    enforce_listing_limit(listing.seller, excluding_listing=listing)

    now = timezone.now()
    listing.status = Listing.Status.PUBLISHED
    listing.published_at = now
    listing.paused_at = None
    listing.expired_at = None
    listing.expires_at = now + timedelta(days=config.default_listing_duration_days)
    listing.save(
        update_fields=(
            "status",
            "published_at",
            "paused_at",
            "expired_at",
            "expires_at",
            "updated_at",
        )
    )
    return listing


@transaction.atomic
def pause_listing(listing: Listing):
    if listing.status != Listing.Status.PUBLISHED:
        raise ValidationError("Only a published listing can be paused.")
    listing.status = Listing.Status.PAUSED
    listing.paused_at = timezone.now()
    listing.save(update_fields=("status", "paused_at", "updated_at"))
    return listing


@transaction.atomic
def mark_listing_sold(listing: Listing):
    if listing.status not in {Listing.Status.PUBLISHED, Listing.Status.PAUSED}:
        raise ValidationError("Only a published or paused listing can be marked sold.")
    listing.status = Listing.Status.SOLD
    listing.sold_at = timezone.now()
    listing.save(update_fields=("status", "sold_at", "updated_at"))
    return listing


@transaction.atomic
def record_listing_view(*, listing, user=None):
    """Record a meaningful listing view and return the current public view count.

    Signed-in viewers count once per listing, seller self-views do not count,
    and anonymous callers are counted per explicit client-side view event.
    """
    authenticated = user is not None and getattr(user, "is_authenticated", False)

    if authenticated and listing.seller.user_id == user.pk:
        return int(listing.views)

    should_increment = True
    if authenticated:
        from .models import RecentlyViewedListing

        row, created = RecentlyViewedListing.objects.get_or_create(
            user=user,
            listing=listing,
        )
        if created:
            should_increment = True
        else:
            should_increment = False
            row.save(update_fields=("updated_at",))

    if should_increment:
        Listing.objects.filter(pk=listing.pk).update(views=models.F("views") + 1)
        listing.refresh_from_db(fields=("views",))

    return int(listing.views)


@transaction.atomic
def delete_listing_by_seller(*, listing: Listing, reason: str = "", request=None):
    """Soft-delete a seller-owned listing while retaining moderation/audit history."""
    if listing.seller_deleted_at is not None:
        return listing
    listing.seller_deleted_at = timezone.now()
    listing.seller_delete_reason = (reason or "").strip()[:2000]
    listing.save(
        update_fields=("seller_deleted_at", "seller_delete_reason", "updated_at")
    )
    from audit.services import record_audit_event

    from moderation.models import ModerationCase

    moderation_case_id = None
    moderation_decision = None
    try:
        moderation_case = listing.moderation_case
    except ModerationCase.DoesNotExist:
        moderation_case = None
    if moderation_case is not None and moderation_case.final:
        moderation_case_id = str(moderation_case.id)
        moderation_decision = moderation_case.status

    record_audit_event(
        actor=listing.seller.user,
        action="listing.deleted_by_seller",
        target=listing,
        target_type="listing",
        target_label=listing.title,
        metadata={
            "reason": listing.seller_delete_reason,
            "listing_status_at_delete": listing.status,
            "prior_moderation_case_id": moderation_case_id,
            "prior_moderation_decision": moderation_decision,
        },
        request=request,
    )
    return listing
