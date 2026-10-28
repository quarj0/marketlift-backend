import strawberry
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Q, Sum

from accounts.models import User
from categories.models import Category
from listings.models import Listing
from marketlift.graphql.auth import require_seller, require_staff, require_user
from marketlift.graphql.errors import domain_error, not_found_error, validation_error

from commerce.models import (
    DeliveryRider,
    Dispute,
    Order,
    SellerPaymentAccount,
    Settlement,
)
from commerce.policy_models import CategoryCommercePolicy, ListingCommerceSettings
from commerce.providers.base import CommerceProviderError
from commerce.delivery_services import rider_for_user
from commerce.services import (
    listing_commerce_state,
    money_to_cents,
    resolve_category_policy,
    seller_wallet,
)
from commerce.seller_payouts import get_seller_payout_adapter

from .mappers import (
    category_policy_to_type,
    dispute_to_type,
    listing_commerce_to_type,
    order_to_type,
    payment_account_to_type,
    rider_admin_to_type,
    rider_summary_to_type,
    wallet_to_type,
)
from .types import (
    SellerPayoutSetupOptionsType,
    GhanaPayoutDestinationType,
    AdminCommerceSummaryType,
    CategoryCommercePolicyType,
    CheckoutQuoteType,
    CommerceCurrencySummaryType,
    DeliveryRiderAdminType,
    DeliveryRiderSummaryType,
    DisputeType,
    ListingCommerceType,
    OrderType,
    SellerPaymentAccountType,
    SellerWalletType,
)

SELLER_ADDRESS_VISIBLE_STATES = {
    Order.Status.AWAITING_SELLER,
    Order.Status.PROCESSING,
    Order.Status.SHIPPED,
    Order.Status.OUT_FOR_DELIVERY,
    Order.Status.DELIVERED,
    Order.Status.COMPLETED,
    Order.Status.DISPUTED,
}

PAID_ORDER_STATES = {
    Order.Status.PAID,
    Order.Status.AWAITING_SELLER,
    Order.Status.PROCESSING,
    Order.Status.SHIPPED,
    Order.Status.OUT_FOR_DELIVERY,
    Order.Status.DELIVERED,
    Order.Status.COMPLETED,
    Order.Status.DISPUTED,
}

RIDER_ACTIVE_ORDER_STATES = {
    Order.Status.AWAITING_SELLER,
    Order.Status.PROCESSING,
    Order.Status.SHIPPED,
    Order.Status.OUT_FOR_DELIVERY,
}

COMMERCE_ADMIN_ROLES = {User.AdminRole.ADMIN, User.AdminRole.FINANCE}
DELIVERY_ADMIN_ROLES = {User.AdminRole.ADMIN}


def _listing(value: str) -> Listing:
    query = Listing.objects.select_related(
        "seller", "seller__user", "category", "category__parent"
    )
    try:
        return query.get(Q(pk=value) | Q(slug=value))
    except (Listing.DoesNotExist, ValueError) as exc:
        raise not_found_error("Listing", code="LISTING_NOT_FOUND") from exc


def _order_queryset():
    return Order.objects.select_related(
        "buyer",
        "seller",
        "seller__user",
        "listing",
        "shipment",
        "shipment__delivery_assignment",
        "shipment__delivery_assignment__rider",
        "shipment__delivery_assignment__rider__user",
    ).prefetch_related("payments", "disputes")


def _slice(qs, *, offset: int, limit: int, max_limit: int):
    safe_offset = max(0, offset)
    safe_limit = max(1, min(limit, max_limit))
    return qs[safe_offset : safe_offset + safe_limit]


def _listing_state_with_package_settings(listing: Listing) -> dict:
    state = listing_commerce_state(listing)
    try:
        config = listing.commerce_settings
    except ListingCommerceSettings.DoesNotExist:
        config = None
    state.update(
        {
            "package_weight_grams": config.package_weight_grams if config else None,
            "package_length_cm": config.package_length_cm if config else None,
            "package_width_cm": config.package_width_cm if config else None,
            "package_height_cm": config.package_height_cm if config else None,
        }
    )
    return state


@strawberry.type
class CommerceQuery:
    @strawberry.field
    def listing_commerce(
        self, info: strawberry.Info, listing_id: str
    ) -> ListingCommerceType:
        return listing_commerce_to_type(
            _listing_state_with_package_settings(_listing(listing_id))
        )

    @strawberry.field
    def commerce_checkout_quote(
        self,
        info: strawberry.Info,
        listing_id: str,
        fulfillment_method: str,
        quantity: int = 1,
    ) -> CheckoutQuoteType:
        listing = _listing(listing_id)
        state = listing_commerce_state(listing)
        try:
            if quantity < 1:
                raise ValidationError({"quantity": "Quantity must be at least one."})
            if not state["checkout_enabled"]:
                raise ValidationError(
                    {"checkout": "Online checkout is unavailable for this listing."}
                )
            if fulfillment_method not in state["fulfillment_methods"]:
                raise ValidationError(
                    {"fulfillmentMethod": "This delivery method is unavailable."}
                )
            if quantity > state["stock_quantity"]:
                raise ValidationError({"quantity": "Not enough stock is available."})

            unit_price_cents = money_to_cents(listing.price)
            subtotal_cents = unit_price_cents * quantity
            cap = state["max_checkout_value_cents"]
            if cap is not None and subtotal_cents > cap:
                raise ValidationError(
                    {
                        "quantity": "This quantity exceeds the category checkout-value limit."
                    }
                )

            shipping_amount_cents = (
                int(getattr(settings, "MARKETLIFT_LOCAL_DELIVERY_FEE_CENTS", 0))
                if fulfillment_method == Order.FulfillmentMethod.LOCAL_DELIVERY
                else 0
            )
            return CheckoutQuoteType(
                listing_id=str(listing.id),
                fulfillment_method=fulfillment_method,
                quantity=quantity,
                subtotal_cents=subtotal_cents,
                shipping_amount_cents=shipping_amount_cents,
                total_cents=subtotal_cents + shipping_amount_cents,
                currency="GHS" if listing.seller.country_code == "GH" else "BRL",
            )
        except ValidationError as exc:
            raise validation_error(exc, code="CHECKOUT_QUOTE_VALIDATION_ERROR") from exc

    @strawberry.field
    def category_commerce_policy(
        self, info: strawberry.Info, category_id: str
    ) -> CategoryCommercePolicyType:
        try:
            category = Category.objects.select_related("parent").get(slug=category_id)
        except Category.DoesNotExist as exc:
            raise not_found_error("Category", code="CATEGORY_NOT_FOUND") from exc
        resolved = resolve_category_policy(category)
        policy = CategoryCommercePolicy(
            category=category,
            mode=resolved.mode,
            requires_verified_seller=resolved.requires_verified_seller,
            max_checkout_value_cents=resolved.max_checkout_value_cents,
            shipping_allowed=resolved.shipping_allowed,
            local_delivery_allowed=resolved.local_delivery_allowed,
            pickup_allowed=resolved.pickup_allowed,
        )
        return category_policy_to_type(category, policy)

    @strawberry.field
    def my_orders(
        self,
        info: strawberry.Info,
        limit: int = 50,
        offset: int = 0,
    ) -> list[OrderType]:
        user = require_user(info)
        orders = _slice(
            _order_queryset().filter(buyer=user),
            offset=offset,
            limit=limit,
            max_limit=100,
        )
        return [order_to_type(order, buyer_view=True) for order in orders]

    @strawberry.field
    def my_order(self, info: strawberry.Info, order_id: strawberry.ID) -> OrderType:
        user = require_user(info)
        try:
            order = _order_queryset().get(pk=str(order_id), buyer=user)
        except (Order.DoesNotExist, ValueError) as exc:
            raise not_found_error("Order", code="ORDER_NOT_FOUND") from exc
        return order_to_type(order, buyer_view=True)

    @strawberry.field
    def my_seller_orders(
        self,
        info: strawberry.Info,
        limit: int = 100,
        offset: int = 0,
    ) -> list[OrderType]:
        seller = require_seller(info)
        orders = _slice(
            _order_queryset().filter(seller=seller),
            offset=offset,
            limit=limit,
            max_limit=200,
        )
        return [
            order_to_type(
                order,
                buyer_view=False,
                include_shipping_address=(
                    order.paid_at is not None
                    and order.status in SELLER_ADDRESS_VISIBLE_STATES
                ),
            )
            for order in orders
        ]

    @strawberry.field
    def my_seller_wallet(self, info: strawberry.Info) -> SellerWalletType:
        seller = require_seller(info)
        return wallet_to_type(seller_wallet(seller))

    @strawberry.field
    def my_seller_payout_setup_options(
        self, info: strawberry.Info
    ) -> SellerPayoutSetupOptionsType:
        seller = require_seller(info)
        options = get_seller_payout_adapter(country_code=seller.country_code).options
        return SellerPayoutSetupOptionsType(
            provider=options.provider,
            payout_methods=list(options.payout_methods),
            onboarding_type=options.onboarding_type,
            requires_provider_verification=options.requires_provider_verification,
        )

    @strawberry.field
    def my_ghana_payout_destinations(
        self, info: strawberry.Info, payout_method: str
    ) -> list[GhanaPayoutDestinationType]:
        seller = require_seller(info)
        if seller.country_code != "GH":
            raise validation_error(
                ValidationError("Ghana payout destinations are available only in Ghana."),
                code="PAYOUT_VALIDATION_ERROR",
            )
        if payout_method not in {"mobile_money", "bank_account"}:
            raise validation_error(
                ValidationError("Choose Mobile Money or a bank account."),
                code="PAYOUT_VALIDATION_ERROR",
            )
        from django.core.cache import cache
        from commerce.providers.paystack import PaystackCommerceProvider

        key = f"paystack:gh:payout-destinations:{payout_method}"
        rows = cache.get(key)
        if rows is None:
            try:
                rows = PaystackCommerceProvider().list_banks(payout_method=payout_method)
            except CommerceProviderError as exc:
                raise domain_error(
                    "Payout destinations are temporarily unavailable.",
                    code="PAYMENT_PROVIDER_ERROR", status=502,
                ) from exc
            cache.set(key, rows, timeout=3600)
        return [GhanaPayoutDestinationType(**row) for row in rows]

    @strawberry.field
    def my_seller_payment_account(
        self, info: strawberry.Info
    ) -> SellerPaymentAccountType | None:
        seller = require_seller(info)
        try:
            # Stripe's live Accounts v2 state is authoritative. The local row is
            # only the seller-to-Stripe account mapping plus an audit/cache copy.
            account = get_seller_payout_adapter(country_code=seller.country_code).refresh(seller=seller)
        except ValidationError as exc:
            raise validation_error(
                exc,
                code="SELLER_PAYMENT_ACCOUNT_VALIDATION_ERROR",
            ) from exc
        except CommerceProviderError as exc:
            raise domain_error(
                str(exc),
                code="PAYMENT_PROVIDER_ERROR",
                status=502,
            ) from exc
        if account is None:
            return None
        return payment_account_to_type(account)

    @strawberry.field
    def my_delivery_rider(
        self, info: strawberry.Info
    ) -> DeliveryRiderSummaryType | None:
        user = require_user(info)
        rider = rider_for_user(user)
        return rider_summary_to_type(rider) if rider else None

    @strawberry.field
    def my_delivery_orders(
        self,
        info: strawberry.Info,
        limit: int = 50,
        offset: int = 0,
    ) -> list[OrderType]:
        user = require_user(info)
        rider = rider_for_user(user)
        if rider is None:
            return []
        orders = _slice(
            _order_queryset().filter(
                fulfillment_method=Order.FulfillmentMethod.LOCAL_DELIVERY,
                status__in=RIDER_ACTIVE_ORDER_STATES,
                shipment__delivery_assignment__rider=rider,
            ),
            offset=offset,
            limit=limit,
            max_limit=100,
        )
        return [
            order_to_type(
                order,
                buyer_view=False,
                include_shipping_address=True,
            )
            for order in orders
        ]

    @strawberry.field
    def admin_delivery_riders(
        self, info: strawberry.Info
    ) -> list[DeliveryRiderAdminType]:
        require_staff(info, roles=DELIVERY_ADMIN_ROLES)
        riders = DeliveryRider.objects.select_related("user").order_by(
            "user__full_name", "user__email"
        )
        return [rider_admin_to_type(rider) for rider in riders]

    @strawberry.field
    def admin_commerce_summary(self, info: strawberry.Info) -> AdminCommerceSummaryType:
        require_staff(info, roles=COMMERCE_ADMIN_ROLES)
        gross_rows = {
            row["currency"]: {
                "gross": int(row["gross"] or 0),
                "fees": int(row["fees"] or 0),
            }
            for row in Order.objects.filter(status__in=PAID_ORDER_STATES)
            .values("currency")
            .annotate(gross=Sum("total_cents"), fees=Sum("marketplace_fee_cents"))
        }
        held_rows = {
            row["order__currency"]: int(row["held"] or 0)
            for row in Settlement.objects.filter(
                status__in=(
                    Settlement.Status.PENDING,
                    Settlement.Status.HELD,
                    Settlement.Status.BLOCKED,
                )
            )
            .exclude(order__status__in=(Order.Status.CANCELLED, Order.Status.REFUNDED))
            .values("order__currency")
            .annotate(held=Sum("amount_cents"))
        }
        currencies = sorted(set(gross_rows) | set(held_rows))
        return AdminCommerceSummaryType(
            currencies=[
                CommerceCurrencySummaryType(
                    currency=currency,
                    gross_cents=gross_rows.get(currency, {}).get("gross", 0),
                    marketplace_fee_cents=gross_rows.get(currency, {}).get("fees", 0),
                    held_seller_funds_cents=held_rows.get(currency, 0),
                )
                for currency in currencies
            ],
            open_disputes=Dispute.objects.filter(status=Dispute.Status.OPEN).count(),
        )

    @strawberry.field
    def admin_commerce_orders(
        self,
        info: strawberry.Info,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[OrderType]:
        require_staff(info, roles=COMMERCE_ADMIN_ROLES)
        qs = _order_queryset()
        if status:
            qs = qs.filter(status=status)
        orders = _slice(qs, offset=offset, limit=limit, max_limit=250)
        return [order_to_type(order, buyer_view=False) for order in orders]

    @strawberry.field
    def admin_commerce_disputes(
        self,
        info: strawberry.Info,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[DisputeType]:
        require_staff(info, roles=COMMERCE_ADMIN_ROLES)
        qs = Dispute.objects.select_related("order").order_by("-created_at")
        if status:
            qs = qs.filter(status=status)
        rows = _slice(qs, offset=offset, limit=limit, max_limit=250)
        return [dispute_to_type(row) for row in rows]
