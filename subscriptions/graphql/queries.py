import strawberry
from django.core.exceptions import ValidationError
from django.db.models import Q

from marketlift.graphql.auth import require_seller, require_staff
from marketlift.markets.service import active_market_profile, profile_for_country_code
from subscriptions.models import SellerPlan, SellerSubscription
from subscriptions.services import get_active_subscription, get_effective_plan
from .mappers import plan_to_type, subscription_to_type
from .types import SellerPlanType, SellerSubscriptionType


@strawberry.type
class SubscriptionQuery:
    @strawberry.field
    def seller_plans(self, country_code: str | None = None) -> list[SellerPlanType]:
        profile = profile_for_country_code(
            country_code or active_market_profile().country_code
        )
        rows: list[SellerPlanType] = []
        for plan in SellerPlan.objects.filter(active=True):
            try:
                rows.append(plan_to_type(plan, country_code=profile.country_code))
            except ValidationError:
                # A paid plan without a configured market price is intentionally
                # unavailable in that market rather than inheriting another
                # country's numeric price.
                continue
        return rows

    @strawberry.field
    def my_seller_plan(self, info: strawberry.Info) -> SellerPlanType | None:
        seller = require_seller(info)
        plan = get_effective_plan(seller)
        return plan_to_type(plan, country_code=seller.country_code) if plan else None

    @strawberry.field
    def my_subscription(self, info: strawberry.Info) -> SellerSubscriptionType | None:
        seller = require_seller(info)
        from subscriptions.stripe_billing import latest_stripe_subscription, sync_subscription
        from payments.providers.base import PaymentProviderError
        from marketlift.graphql.errors import validation_error
        remote = latest_stripe_subscription(seller)
        if remote:
            try:
                sync_subscription(remote.provider_subscription_id)
            except (PaymentProviderError, ValidationError) as exc:
                raise validation_error(ValidationError("Stripe subscription status could not be refreshed. Please try again."), code="BILLING_UNAVAILABLE") from exc
        item = get_active_subscription(seller) or (latest_stripe_subscription(seller) if remote else None)
        return subscription_to_type(item) if item else None

    @strawberry.field
    def admin_seller_plans(self, info: strawberry.Info) -> list[SellerPlanType]:
        require_staff(info, roles={"admin", "finance"})
        return [plan_to_type(plan) for plan in SellerPlan.objects.all()]

    @strawberry.field
    def admin_subscriptions(
        self,
        info: strawberry.Info,
        search: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[SellerSubscriptionType]:
        require_staff(info, roles={"admin", "finance"})
        qs = SellerSubscription.objects.select_related(
            "plan", "seller", "seller__user"
        ).all()
        if search:
            qs = qs.filter(
                Q(seller__display_name__icontains=search)
                | Q(seller__user__email__icontains=search)
                | Q(plan__name__icontains=search)
            )
        if status:
            qs = qs.filter(status=status)
        start = max(0, offset)
        end = start + max(1, min(limit, 100))
        return [subscription_to_type(item) for item in qs[start:end]]
