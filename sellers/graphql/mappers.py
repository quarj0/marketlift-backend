from django.core.exceptions import ObjectDoesNotExist

from marketlift.graphql.types import LocationType
from .types import AdminSellerType, SellerType


def seller_to_type(seller, *, owner=False) -> SellerType:
    user = seller.user
    total_conversations = int(getattr(seller, "total_conversations", 0) or 0)
    responded_conversations = int(getattr(seller, "responded_conversations", 0) or 0)
    response_rate = (
        round((responded_conversations / total_conversations) * 100, 1)
        if total_conversations
        else None
    )
    try:
        show_phone = seller.settings.show_phone
    except ObjectDoesNotExist:
        # SellerSettings.show_phone defaults to true when the settings row has
        # not been materialized yet. Keep that model default without creating
        # data as a side effect of a public query.
        show_phone = True
    return SellerType(
        id=str(seller.id),
        name=seller.display_name or "Seller",
        avatar_url=user.avatar_url or None,
        phone=(seller.public_phone or None) if show_phone or owner else None,
        bio=seller.bio or None,
        verified=seller.verified,
        seller_type=seller.seller_type,
        country_code=seller.country_code,
        store_address=(
            (seller.store_address or None) if seller.seller_type == "business" else None
        ),
        opens_at=(
            (seller.opens_at.strftime("%H:%M") if seller.opens_at else None)
            if seller.seller_type == "business"
            else None
        ),
        closes_at=(
            (seller.closes_at.strftime("%H:%M") if seller.closes_at else None)
            if seller.seller_type == "business"
            else None
        ),
        is_suspended=seller.is_suspended,
        rating=float(seller.rating_average),
        reviews=seller.review_count,
        positive_review_percent=float(seller.positive_review_percent),
        response_rate=response_rate,
        active_listings=int(getattr(seller, "active_listing_count", 0) or 0),
        follower_count=int(getattr(seller, "follower_count", 0) or 0),
        is_followed=bool(getattr(seller, "viewer_follows", False)),
        member_since=seller.activated_at,
        location=LocationType(
            country_code=seller.country_code,
            state=seller.public_location.get("state", ""),
            state_code=seller.public_location.get("state_code", ""),
            city=seller.public_location.get("city", ""),
            district=seller.public_location.get("district") or None,
        ),
    )


def admin_seller_to_type(seller) -> AdminSellerType:
    return AdminSellerType(
        id=str(seller.id),
        user_id=str(seller.user_id),
        owner_name=seller.user.full_name or seller.user.email,
        location=LocationType(
            country_code=seller.country_code,
            state=seller.user.state,
            state_code=seller.user.state_code,
            city=seller.user.city,
            district=seller.user.district or None,
        ),
        plan_name=getattr(seller, "_admin_plan_name", None),
        name=seller.display_name or seller.user.full_name or seller.user.email,
        email=seller.user.email,
        seller_type=seller.seller_type,
        country_code=seller.country_code,
        verified=seller.verified,
        suspended=seller.is_suspended,
        activated_at=seller.activated_at,
        suspended_at=seller.suspended_at,
        suspension_reason=seller.suspension_reason or None,
        listing_count=int(
            seller.listing_count
            if hasattr(seller, "listing_count")
            else seller.listings.count()
        ),
    )
