"""Relevant, throttled email recommendations from a customer's own interests.

Only public listings from the customer's market are eligible. No tracking
outside Marketlift, sponsored placements, or automatic marketing consent.
"""
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from accounts.services import get_account_settings
from listings.models import Listing, RecentlyViewedListing, SavedListing

from .models import RecommendationHistory
from .services import create_notification


RECOMMENDATION_INTERVAL = timedelta(days=7)


@transaction.atomic
def recommend_for_user(*, user, now=None):
    """Consider at most one relevant suggestion each week per account."""
    now = now or timezone.now()
    account = get_account_settings(user)
    account = type(account).objects.select_for_update().get(pk=account.pk)
    if (
        not user.is_active
        or user.deactivated_at is not None
        or user.suspended_at is not None
        or user.email_verified_at is None
        or not account.email_recommendations
        or (
            account.recommendations_checked_at is not None
            and account.recommendations_checked_at > now - RECOMMENDATION_INTERVAL
        )
    ):
        return None

    account.recommendations_checked_at = now
    account.save(update_fields=("recommendations_checked_at", "updated_at"))

    categories = set(
        SavedListing.objects.filter(user=user, listing__category_id__isnull=False)
        .order_by("-created_at")
        .values_list("listing__category_id", flat=True)[:20]
    )
    categories.update(
        RecentlyViewedListing.objects.filter(
            user=user, listing__category_id__isnull=False
        ).order_by("-updated_at")
        .values_list("listing__category_id", flat=True)[:20]
    )
    if not categories:
        return None

    # Exclude the user's own listings, listings already saved or viewed,
    # and any suggestion previously sent, even if it remains for sale.
    listings = (
        Listing.objects.public()
        .filter(
            category_id__in=categories,
            country_code=user.country_code,
            created_at__gte=now - timedelta(days=45),
        )
        .exclude(seller__user=user)
        .exclude(pk__in=SavedListing.objects.filter(user=user).values("listing_id"))
        .exclude(pk__in=RecentlyViewedListing.objects.filter(user=user).values("listing_id"))
        .exclude(pk__in=RecommendationHistory.objects.filter(user=user).values("listing_id"))
        .order_by("-published_at", "-created_at")
    )
    listing = listings.first()
    if listing is None:
        return None

    RecommendationHistory.objects.create(user=user, listing=listing)
    return create_notification(
        user=user,
        notification_type="recommendation",
        title="A listing you might like",
        body=f"{listing.title[:120]} is now available on Marketlift.",
        href=f"/listing/{listing.slug}",
        data={"listingId": str(listing.pk)},
    )


def generate_due_recommendations(*, batch_size=100, now=None):
    """Fair rolling sweep; users with no matches are retried next week."""
    now = now or timezone.now()
    if not getattr(settings, "MARKETLIFT_RECOMMENDATIONS_ENABLED", False):
        return 0
    # EXISTS avoids the saved x viewed join explosion for active shoppers.
    eligible = (
        get_user_model().objects.filter(
            is_active=True,
            deactivated_at__isnull=True,
            suspended_at__isnull=True,
            email_verified_at__isnull=False,
        )
        .annotate(
            has_saved=Exists(SavedListing.objects.filter(user_id=OuterRef("pk"))),
            has_recent=Exists(RecentlyViewedListing.objects.filter(user_id=OuterRef("pk"))),
        )
        .filter(Q(has_saved=True) | Q(has_recent=True))
        # Respect opt-outs before the bounded batch is selected. Accounts
        # without a settings row use the default opted-in preference.
        .filter(Q(settings__email_recommendations=True) | Q(settings__isnull=True))
        .filter(
            Q(settings__recommendations_checked_at__isnull=True)
            | Q(settings__recommendations_checked_at__lte=now - RECOMMENDATION_INTERVAL)
        )
        .order_by(F("settings__recommendations_checked_at").asc(nulls_first=True), "pk")
        .values_list("pk", flat=True)[: max(1, min(int(batch_size), 200))]
    )
    created = 0
    for user_id in list(eligible):
        user = get_user_model().objects.get(pk=user_id)
        if recommend_for_user(user=user, now=now) is not None:
            created += 1
    return created
