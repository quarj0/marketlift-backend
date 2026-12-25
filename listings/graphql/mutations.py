from decimal import Decimal
import strawberry
from django.core.exceptions import ValidationError
from django.db import transaction

from categories.models import Category
from listings.models import Listing, SavedListing
from listings.services import (
    create_listing,
    delete_listing_by_seller,
    mark_listing_sold,
    pause_listing,
    publish_listing,
    record_listing_view,
    update_listing,
)
from marketlift.graphql.auth import (
    request_from_info,
    request_user,
    require_seller,
    require_user,
)
from marketlift.graphql.errors import forbidden_error, not_found_error, validation_error
from subscriptions.services import lock_seller_entitlements
from uploads.models import UploadAsset
from uploads.services import delete_unattached_uploads
from .inputs import ListingInput
from .mappers import listing_queryset, listing_to_type
from .types import ListingType


def _decimal(value):
    return None if value is None else Decimal(str(value))


def _require_other_seller_listing(*, user, listing: Listing) -> None:
    """A seller must never inflate interest in a listing they own."""
    if listing.seller.user_id == user.pk:
        raise forbidden_error(
            "You cannot save your own listing.",
            code="CANNOT_SAVE_OWN_LISTING",
        )


def _owned(info, listing_id):
    seller = require_seller(info)
    try:
        return listing_queryset().get(pk=str(listing_id), seller=seller)
    except (Listing.DoesNotExist, ValueError) as exc:
        raise not_found_error("Listing", code="LISTING_NOT_FOUND") from exc


def _discard_unattached_listing_images(*, user, input):
    delete_unattached_uploads(
        upload_ids=input.image_upload_ids,
        user=user,
        purpose=UploadAsset.Purpose.LISTING_IMAGE,
    )
    if input.video_upload_id:
        delete_unattached_uploads(
            upload_ids=[input.video_upload_id],
            user=user,
            purpose=UploadAsset.Purpose.LISTING_VIDEO,
        )


@strawberry.type
class ListingMutation:
    @strawberry.mutation
    def create_listing(self, info: strawberry.Info, input: ListingInput) -> ListingType:
        seller = require_seller(info)
        try:
            category = Category.objects.prefetch_related("fields__options").get(
                slug=input.category_id
            )
            listing = create_listing(
                seller=seller,
                category=category,
                title=input.title,
                description=input.description,
                price=_decimal(input.price),
                condition=input.condition,
                negotiable=input.negotiable,
                state=input.state,
                state_code=input.state_code,
                city=input.city,
                district=input.district,
                country_code=input.country_code,
                latitude=input.latitude,
                longitude=input.longitude,
                location_token=input.location_token,
                attributes=dict(input.attributes or {}),
                image_urls=input.image_urls,
                image_upload_ids=input.image_upload_ids,
                video_upload_id=input.video_upload_id,
                remove_video=input.remove_video,
            )
        except Category.DoesNotExist as exc:
            _discard_unattached_listing_images(user=seller.user, input=input)
            raise not_found_error("Category", code="CATEGORY_NOT_FOUND") from exc
        except ValidationError as exc:
            _discard_unattached_listing_images(user=seller.user, input=input)
            raise validation_error(exc, code="LISTING_VALIDATION_ERROR") from exc
        return listing_to_type(listing_queryset().get(pk=listing.pk))

    @strawberry.mutation
    def create_and_publish_listing(
        self, info: strawberry.Info, input: ListingInput
    ) -> ListingType:
        seller = require_seller(info)
        try:
            with transaction.atomic():
                # Match the publication/subscription lock order before creating
                # a draft or claiming uploads, not after foreign-key writes.
                seller = lock_seller_entitlements(seller.pk)
                category = Category.objects.prefetch_related("fields__options").get(
                    slug=input.category_id
                )
                listing = create_listing(
                    seller=seller,
                    category=category,
                    title=input.title,
                    description=input.description,
                    price=_decimal(input.price),
                    condition=input.condition,
                    negotiable=input.negotiable,
                    state=input.state,
                    state_code=input.state_code,
                    city=input.city,
                    district=input.district,
                    country_code=input.country_code,
                    latitude=input.latitude,
                    longitude=input.longitude,
                    location_token=input.location_token,
                    attributes=dict(input.attributes or {}),
                    image_urls=input.image_urls,
                    image_upload_ids=input.image_upload_ids,
                    video_upload_id=input.video_upload_id,
                    remove_video=input.remove_video,
                )
                listing = publish_listing(listing)
        except Category.DoesNotExist as exc:
            _discard_unattached_listing_images(user=seller.user, input=input)
            raise not_found_error("Category", code="CATEGORY_NOT_FOUND") from exc
        except ValidationError as exc:
            _discard_unattached_listing_images(user=seller.user, input=input)
            raise validation_error(exc, code="LISTING_VALIDATION_ERROR") from exc

        return listing_to_type(listing_queryset().get(pk=listing.pk))

    @strawberry.mutation
    def update_listing(
        self, info: strawberry.Info, listing_id: strawberry.ID, input: ListingInput
    ) -> ListingType:
        listing = _owned(info, listing_id)
        try:
            category = Category.objects.prefetch_related("fields__options").get(
                slug=input.category_id
            )
            listing = update_listing(
                listing=listing,
                category=category,
                title=input.title,
                description=input.description,
                price=_decimal(input.price),
                condition=input.condition,
                negotiable=input.negotiable,
                state=input.state,
                state_code=input.state_code,
                city=input.city,
                district=input.district,
                country_code=input.country_code,
                latitude=input.latitude,
                longitude=input.longitude,
                location_token=input.location_token,
                attributes=dict(input.attributes or {}),
                image_urls=input.image_urls,
                image_upload_ids=input.image_upload_ids,
                video_upload_id=input.video_upload_id,
                remove_video=input.remove_video,
            )
        except Category.DoesNotExist as exc:
            _discard_unattached_listing_images(
                user=listing.seller.user,
                input=input,
            )
            raise not_found_error("Category", code="CATEGORY_NOT_FOUND") from exc
        except ValidationError as exc:
            _discard_unattached_listing_images(
                user=listing.seller.user,
                input=input,
            )
            raise validation_error(exc, code="LISTING_VALIDATION_ERROR") from exc
        return listing_to_type(listing_queryset().get(pk=listing.pk))

    @strawberry.mutation
    def publish_listing(
        self, info: strawberry.Info, listing_id: strawberry.ID
    ) -> ListingType:
        try:
            listing = publish_listing(_owned(info, listing_id))
        except ValidationError as exc:
            raise validation_error(exc, code="LISTING_VALIDATION_ERROR") from exc
        return listing_to_type(listing_queryset().get(pk=listing.pk))

    @strawberry.mutation
    def pause_listing(
        self, info: strawberry.Info, listing_id: strawberry.ID
    ) -> ListingType:
        try:
            listing = pause_listing(_owned(info, listing_id))
        except ValidationError as exc:
            raise validation_error(exc, code="LISTING_VALIDATION_ERROR") from exc
        return listing_to_type(listing_queryset().get(pk=listing.pk))

    @strawberry.mutation
    def mark_listing_sold(
        self, info: strawberry.Info, listing_id: strawberry.ID
    ) -> ListingType:
        try:
            listing = mark_listing_sold(_owned(info, listing_id))
        except ValidationError as exc:
            raise validation_error(exc, code="LISTING_VALIDATION_ERROR") from exc
        return listing_to_type(listing_queryset().get(pk=listing.pk))

    @strawberry.mutation
    def delete_my_listing(
        self, info: strawberry.Info, listing_id: strawberry.ID, reason: str = ""
    ) -> bool:
        listing = _owned(info, listing_id)
        delete_listing_by_seller(
            listing=listing, reason=reason, request=request_from_info(info)
        )
        return True

    @strawberry.mutation
    def save_listing(self, info: strawberry.Info, listing_id: strawberry.ID) -> bool:
        user = require_user(info)
        try:
            listing = Listing.objects.public().get(pk=str(listing_id))
        except (Listing.DoesNotExist, ValueError) as exc:
            raise not_found_error("Listing", code="LISTING_NOT_FOUND") from exc
        _require_other_seller_listing(user=user, listing=listing)
        SavedListing.objects.get_or_create(user=user, listing=listing)
        return True

    @strawberry.mutation
    def unsave_listing(self, info: strawberry.Info, listing_id: strawberry.ID) -> bool:
        user = require_user(info)
        SavedListing.objects.filter(user=user, listing_id=str(listing_id)).delete()
        return True

    @strawberry.mutation
    def record_listing_view(
        self, info: strawberry.Info, listing_id: strawberry.ID
    ) -> int:
        try:
            listing = Listing.objects.public().get(pk=str(listing_id))
        except (Listing.DoesNotExist, ValueError) as exc:
            raise not_found_error("Listing", code="LISTING_NOT_FOUND") from exc
        user = request_user(info)
        return record_listing_view(
            listing=listing, user=user if user and user.is_authenticated else None
        )


# recordListingView is intentionally safe for authenticated users; anonymous view counting
# can be wired through the public HTTP edge later without exposing write ownership.
