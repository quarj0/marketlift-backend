from commerce.delivery_services import buyer_delivery_pin

from .types import (
    CategoryCommercePolicyType,
    CommercePaymentType,
    DeliveryRiderAdminType,
    DeliveryRiderSummaryType,
    DisputeType,
    ListingCommerceType,
    OrderType,
    SellerPaymentAccountType,
    SellerWalletType,
    SettlementType,
    ShipmentType,
)


def listing_commerce_to_type(state: dict) -> ListingCommerceType:
    return ListingCommerceType(
        currency=state.get("currency", "BRL"),
        mode=state["mode"],
        checkout_enabled=state["checkout_enabled"],
        seller_checkout_enabled=state.get("seller_checkout_enabled", False),
        inspection_allowed=state["inspection_allowed"],
        stock_quantity=state["stock_quantity"],
        fulfillment_methods=state["fulfillment_methods"],
        reasons=state["reasons"],
        requires_verified_seller=state["requires_verified_seller"],
        max_checkout_value_cents=state["max_checkout_value_cents"],
        package_weight_grams=state.get("package_weight_grams"),
        package_length_cm=state.get("package_length_cm"),
        package_width_cm=state.get("package_width_cm"),
        package_height_cm=state.get("package_height_cm"),
    )


def category_policy_to_type(category, policy) -> CategoryCommercePolicyType:
    return CategoryCommercePolicyType(
        category_id=category.slug,
        mode=policy.mode,
        requires_verified_seller=policy.requires_verified_seller,
        max_checkout_value_cents=policy.max_checkout_value_cents,
        shipping_allowed=policy.shipping_allowed,
        local_delivery_allowed=policy.local_delivery_allowed,
        pickup_allowed=policy.pickup_allowed,
    )


def seller_payment_setup_state(account) -> str:
    """Expose an actionable, provider-grounded onboarding result.

    Never infer approval from a redirect, nor call a Stripe restriction a
    rejection unless the provider has explicitly rejected the account. Only
    the live, sanitized capability/requirements summary leaves the backend.
    """
    if account.status == "rejected":
        return "rejected"
    if account.status == "active" and account.payouts_enabled:
        return "approved"
    if account.status == "not_started" or not account.provider_recipient_id:
        return "not_started"
    metadata = account.metadata if isinstance(account.metadata, dict) else {}
    due = str(metadata.get("requirements_status") or "").strip().lower()
    transfers = str(metadata.get("stripe_transfers_status") or "").strip().lower()
    if due in {"currently_due", "past_due"}:
        return "action_required"
    if account.status == "restricted" or transfers in {"restricted", "unsupported"}:
        return "restricted"
    if account.status == "pending":
        # An outstanding capability with nothing currently due is awaiting
        # provider processing. Unknown requirement information stays pending.
        if due in {"none", "eventually_due"} and transfers in {"pending", "inactive"}:
            return "under_review"
        return "pending"
    return "pending"


def payment_account_to_type(account) -> SellerPaymentAccountType:
    return SellerPaymentAccountType(
        provider=account.provider,
        recipient_id=account.provider_recipient_id,
        status=account.status,
        payout_method=account.payout_method or None,
        payout_destination_masked=account.payout_destination_masked or None,
        payouts_enabled=account.payouts_enabled,
        kyc_url=account.kyc_url or None,
        setup_state=seller_payment_setup_state(account),
    )


def wallet_to_type(wallet: dict) -> SellerWalletType:
    return SellerWalletType(**wallet)


def payment_to_type(payment) -> CommercePaymentType:
    return CommercePaymentType(
        id=str(payment.id),
        method=payment.method,
        status=payment.status,
        amount_cents=payment.amount_cents,
        provider=payment.provider,
        provider_status=payment.provider_status or None,
        checkout_data=payment.checkout_data,
        paid_at=payment.paid_at,
    )


def rider_summary_to_type(rider) -> DeliveryRiderSummaryType:
    return DeliveryRiderSummaryType(
        id=str(rider.id),
        user_id=str(rider.user_id),
        name=rider.user.full_name or rider.user.email,
        active=rider.active,
    )


def rider_admin_to_type(rider) -> DeliveryRiderAdminType:
    return DeliveryRiderAdminType(
        id=str(rider.id),
        user_id=str(rider.user_id),
        name=rider.user.full_name or rider.user.email,
        email=rider.user.email,
        active=rider.active,
    )


def shipment_to_type(shipment, *, buyer_view: bool = False) -> ShipmentType:
    try:
        assignment = shipment.delivery_assignment
    except Exception:
        assignment = None
    rider = assignment.rider if assignment and assignment.rider_id else None
    pin_visible = (
        buyer_view
        and shipment.status == "out_for_delivery"
        and shipment.order.status == "out_for_delivery"
        and shipment.delivered_at is None
        and assignment is not None
        and assignment.state == "out_for_delivery"
    )
    if pin_visible:
        from commerce.delivery_operations import valid_active_order
        pin_visible = valid_active_order(assignment)
    return ShipmentType(
        status=shipment.status,
        carrier=shipment.carrier or None,
        tracking_code=shipment.tracking_code or None,
        delivered_at=shipment.delivered_at,
        assigned_at=assignment.assigned_at if assignment else None,
        confirmation_source=(assignment.confirmation_source or None) if assignment else None,
        delivery_pin=buyer_delivery_pin(shipment) if pin_visible else None,
        rider=rider_summary_to_type(rider) if rider else None,
    )


def settlement_to_type(settlement) -> SettlementType:
    return SettlementType(
        status=settlement.status,
        amount_cents=settlement.amount_cents,
        release_after=settlement.release_after,
        payout_requested_at=settlement.payout_requested_at,
        paid_at=settlement.paid_at,
    )


def order_to_type(
    order,
    *,
    buyer_view: bool = True,
    include_shipping_address: bool | None = None,
) -> OrderType:
    payment = order.payments.order_by("-created_at").first()
    try:
        shipment = order.shipment
    except Exception:
        shipment = None
    try:
        settlement = order.settlement
    except Exception:
        settlement = None
    snapshot = dict(order.listing_snapshot or {})
    # Delivery credentials never belong in listing snapshots. This also protects
    # legacy rows that may still contain the old key until the migration scrubs
    # them. The live PIN is exposed only through the buyer shipment view while
    # an assigned local delivery is actually out for delivery.
    snapshot.pop("delivery_pin", None)
    if include_shipping_address is None:
        include_shipping_address = buyer_view
    return OrderType(
        id=str(order.id),
        reference=order.reference,
        buyer_id=str(order.buyer_id),
        seller_id=str(order.seller_id),
        listing_id=str(order.listing_id),
        status=order.status,
        fulfillment_method=order.fulfillment_method,
        quantity=order.quantity,
        unit_price_cents=order.unit_price_cents,
        subtotal_cents=order.subtotal_cents,
        shipping_amount_cents=order.shipping_amount_cents,
        marketplace_fee_cents=order.marketplace_fee_cents,
        seller_proceeds_cents=order.seller_proceeds_cents,
        total_cents=order.total_cents,
        currency=order.currency,
        shipping_address=order.shipping_address if include_shipping_address else {},
        listing_snapshot=snapshot,
        payment=payment_to_type(payment) if payment else None,
        shipment=shipment_to_type(shipment, buyer_view=buyer_view) if shipment else None,
        settlement=settlement_to_type(settlement) if settlement else None,
        created_at=order.created_at,
        paid_at=order.paid_at,
        shipped_at=order.shipped_at,
        delivered_at=order.delivered_at,
        completed_at=order.completed_at,
    )


def dispute_to_type(dispute) -> DisputeType:
    return DisputeType(
        id=str(dispute.id),
        order_id=str(dispute.order_id),
        reason=dispute.reason,
        description=dispute.description,
        status=dispute.status,
        created_at=dispute.created_at,
    )


def rider_order_to_type(order, *, rider_user_id=None):
    # Legacy GraphQL clients still request the broad non-null OrderType. Keep
    # its structure but replace all finance/identity-only values with neutral
    # sentinels and strip payment/settlement objects. Courier API v1 provides a
    # dedicated projection without such fields at all.
    from commerce.delivery_operations import safe_shipping_address, valid_active_order
    result = order_to_type(order, buyer_view=False, include_shipping_address=False)
    assignment = order.shipment.delivery_assignment
    active = valid_active_order(assignment) and (rider_user_id is None or (assignment.rider_id and assignment.rider.user_id == rider_user_id))
    result.shipping_address = safe_shipping_address(order) if active else {}
    result.listing_snapshot = {"title": str((order.listing_snapshot or {}).get("title", ""))}
    result.payment = result.settlement = None
    result.buyer_id = result.seller_id = result.listing_id = ""
    result.unit_price_cents = result.subtotal_cents = result.shipping_amount_cents = 0
    result.marketplace_fee_cents = result.seller_proceeds_cents = result.total_cents = 0
    result.currency = ""
    if result.shipment:
        result.shipment.rider = None
        result.shipment.carrier = result.shipment.tracking_code = None
    return result
