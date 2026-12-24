"""Dispatch workflow over the existing paid order and fulfillment authority."""

from __future__ import annotations

from datetime import timedelta
from math import isfinite

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from audit.services import record_audit_event
from notifications.services import create_notification
from payments.delivery_models import DeliveryAssignment, DeliveryDispatchHistory
from .delivery_services import (
    _clear_location,
    _latest_payment_is_approved,
    _locked_rider,
    _require_held_settlement,
    archive_dispatch,
)
from .models import Order, Shipment, Settlement

State = DeliveryAssignment.State
ACTIVE_STATES = {
    State.ASSIGNED,
    State.ACCEPTED,
    State.OUT_FOR_DELIVERY,
    State.EXCEPTION,
}
TERMINAL_STATES = {State.DECLINED, State.RETURNED, State.DELIVERED, State.CANCELLED}
PRE_PICKUP = {Order.Status.PROCESSING, Order.Status.SHIPPED}
ADDRESS_KEYS = {
    "street",
    "number",
    "district",
    "city",
    "state",
    "zipCode",
    "cep",
    "country",
    "complement",
}
EXCEPTION_REASONS = {
    "recipient_unavailable",
    "address_problem",
    "refused",
    "damaged",
    "vehicle_problem",
    "safety",
    "other",
}
LOCATION_TTL = timedelta(minutes=5)
LOCATION_RETENTION = timedelta(hours=1)
LOCATION_INTERVAL = timedelta(seconds=10)


def _iso(value):
    return value.isoformat() if value is not None else None


def safe_shipping_address(order):
    address = order.shipping_address
    if not isinstance(address, dict):
        return {}
    return {
        key: value
        for key, value in address.items()
        if key in ADDRESS_KEYS and isinstance(value, str)
    }


def valid_active_order(assignment):
    order = assignment.shipment.order
    shipment = assignment.shipment
    if (
        order.fulfillment_method != Order.FulfillmentMethod.LOCAL_DELIVERY
        or not order.paid_at
    ):
        return False
    if not _latest_payment_is_approved(order):
        return False
    if not Settlement.objects.filter(
        order=order, status=Settlement.Status.HELD, release_after__isnull=True
    ).exists():
        return False
    if (
        not assignment.rider_id
        or not assignment.rider.active
        or not assignment.rider.user.is_active
        or assignment.rider.user.suspended_at
        or assignment.rider.user_id in {order.buyer_id, order.seller.user_id}
    ):
        return False
    if assignment.state in {State.ASSIGNED, State.ACCEPTED}:
        return order.status in PRE_PICKUP and shipment.status in {
            Shipment.Status.PENDING,
            Shipment.Status.READY,
            Shipment.Status.SHIPPED,
        }
    if assignment.state in {State.OUT_FOR_DELIVERY, State.EXCEPTION}:
        return (
            order.status == Order.Status.OUT_FOR_DELIVERY
            and shipment.status == Shipment.Status.OUT_FOR_DELIVERY
        )
    return False


def active_location(assignment, *, active):
    if (
        not active
        or assignment.state != State.OUT_FOR_DELIVERY
        or not assignment.rider_id
        or not assignment.rider.active
        or not assignment.rider.user.is_active
        or assignment.rider.user.suspended_at is not None
        or assignment.latest_location_at is None
        or assignment.latest_location_at < timezone.now() - LOCATION_TTL
        or assignment.latest_latitude is None
        or assignment.latest_longitude is None
    ):
        return None
    return {
        "latitude": assignment.latest_latitude,
        "longitude": assignment.latest_longitude,
        "recorded_at": _iso(assignment.latest_location_at),
    }


def allowed_actions(assignment, *, active, admin=False):
    state = assignment.state
    if admin:
        if state in {State.ASSIGNED, State.ACCEPTED}:
            return ["cancel"]
        if state == State.EXCEPTION:
            return (["resume"] if active else []) + ["confirm_return"]
        if state == State.OUT_FOR_DELIVERY:
            return ["confirm_return"]
        return []
    if not active:
        # Physical return may still be necessary after payment/dispute changes.
        return ["return"] if state in {State.EXCEPTION, State.OUT_FOR_DELIVERY} else []
    return {
        State.ASSIGNED: ["accept", "decline"],
        State.ACCEPTED: ["start", "decline"],
        State.OUT_FOR_DELIVERY: ["complete", "exception", "return", "location"],
        State.EXCEPTION: ["return"],
    }.get(state, [])


def assignment_projection(assignment, *, admin=False):
    order = assignment.shipment.order
    active = valid_active_order(assignment)
    state = assignment.state
    if state in {State.ASSIGNED, State.ACCEPTED} and not active:
        state = State.CANCELLED
    result = {
        "id": str(assignment.dispatch_id),
        "order_id": str(order.id),
        "reference": order.reference,
        "title": str((order.listing_snapshot or {}).get("title", "")),
        "quantity": order.quantity,
        "state": state,
        "order_status": order.status,
        "shipping_address": safe_shipping_address(order) if active else {},
        "pickup_address": (
            (assignment.pickup_address or None)
            if active and state in {State.ASSIGNED, State.ACCEPTED}
            else None
        ),
        "assigned_at": _iso(assignment.assigned_at),
        "accepted_at": _iso(assignment.accepted_at),
        "started_at": _iso(assignment.started_at),
        "completed_at": _iso(assignment.terminal_at),
        "updated_at": _iso(assignment.updated_at),
        "allowed_actions": allowed_actions(assignment, active=active, admin=admin),
        "latest_location": active_location(assignment, active=active),
    }
    if admin:
        result.update(
            rider_id=str(assignment.rider_id) if assignment.rider_id else None,
            rider_name=assignment.rider.user.full_name if assignment.rider_id else None,
            exception_reason=assignment.exception_reason or None,
        )
        # Dispatch personnel do not get live rider location from this listing.
        result["latest_location"] = None
    return result


def history_projection(history):
    order = history.order
    return {
        "id": str(history.dispatch_id),
        "order_id": str(order.id),
        "reference": order.reference,
        "title": str((order.listing_snapshot or {}).get("title", "")),
        "quantity": order.quantity,
        "state": history.state,
        "order_status": history.order_status,
        "shipping_address": {},
        "pickup_address": None,
        "assigned_at": _iso(history.assigned_at),
        "accepted_at": _iso(history.accepted_at),
        "started_at": _iso(history.started_at),
        "completed_at": _iso(history.terminal_at),
        "updated_at": _iso(history.terminal_at),
        "allowed_actions": [],
        "latest_location": None,
    }


def _locked_dispatch(dispatch_id, user, *, admin=False):
    # Resolve stable order first, then acquire locks in the canonical order.
    lookup = DeliveryAssignment.objects.filter(
        dispatch_id=dispatch_id, rider__isnull=False
    )
    if not admin:
        lookup = lookup.filter(rider__user_id=user.pk)
    order_id = lookup.values_list("shipment__order_id", flat=True).first()
    if order_id is None:
        raise DeliveryAssignment.DoesNotExist
    order = Order.objects.select_for_update().get(pk=order_id)
    rider = None if admin else _locked_rider(user)
    shipment = Shipment.objects.select_for_update().get(order=order)
    current = DeliveryAssignment.objects.select_for_update().filter(
        shipment=shipment, dispatch_id=dispatch_id
    )
    if rider is not None:
        current = current.filter(rider=rider)
    assignment = current.get()
    # Bind projection to the locked versions (without a second stale relation read).
    assignment.shipment = shipment
    shipment.order = order
    if order.fulfillment_method != Order.FulfillmentMethod.LOCAL_DELIVERY or (
        rider is not None and rider.user_id in {order.buyer_id, order.seller.user_id}
    ):
        raise DeliveryAssignment.DoesNotExist
    return order, shipment, assignment


def _audit(assignment, order, actor, action, metadata=None):
    record_audit_event(
        actor=actor,
        action=f"delivery.{action}",
        target=order,
        target_type="commerce_order",
        target_label=order.reference,
        metadata={"dispatch_id": str(assignment.dispatch_id), **(metadata or {})},
    )
    # Deliberately omit request headers/IP and sensitive location/credentials.


def _notify_progress(order, *, title, message, event):
    for user, href in (
        (order.buyer, "/account/orders"),
        (order.seller.user, "/selling/orders"),
    ):
        create_notification(
            user=user,
            notification_type="seller",
            title=title,
            body=f"Order {order.reference}: {message}",
            href=href,
            data={"orderId": str(order.id), "event": event},
        )


@transaction.atomic
def mutate_dispatch(dispatch_id, user, action, data, *, admin=False):
    order, shipment, assignment = _locked_dispatch(dispatch_id, user, admin=admin)
    active = valid_active_order(assignment)
    state = assignment.state
    target = {
        "accept": State.ACCEPTED,
        "decline": State.DECLINED,
        "exception": State.EXCEPTION,
        "return": State.RETURNED,
        "confirm_return": State.RETURNED,
        "cancel": State.CANCELLED,
        "resume": State.OUT_FOR_DELIVERY,
    }.get(action)
    if target == state:
        return assignment
    if action not in allowed_actions(assignment, active=active, admin=admin):
        raise ValidationError(
            "This action is not allowed for the current delivery state."
        )
    now = timezone.now()
    if action == "location":
        _record_location(assignment, data, now)
        return assignment
    if action in {"accept", "exception", "resume"}:
        if not active:
            raise ValidationError(
                "This delivery is not an approved active local order."
            )
        _require_held_settlement(order)
    reason = ""
    if action == "accept":
        assignment.accepted_at = now
    elif action == "exception":
        reason = data.get("reason")
        if not isinstance(reason, str) or reason not in EXCEPTION_REASONS:
            raise ValidationError("Choose a valid delivery exception reason.")
        assignment.exception_reason = reason
        _clear_location(assignment)
    elif action in {"return", "confirm_return"}:
        if admin:
            reason = data.get("reason")
            if not isinstance(reason, str) or not 10 <= len(reason.strip()) <= 120:
                raise ValidationError(
                    "Provide an audited return reason (10–120 characters)."
                )
        # A physically returned parcel is NOT delivered or refunded. Leave any
        # independent dispute/refund/payment state untouched and funds held/blocked.
        if order.status == Order.Status.OUT_FOR_DELIVERY:
            order.status = Order.Status.PROCESSING
            order.save(update_fields=("status", "updated_at"))
        if shipment.status == Shipment.Status.OUT_FOR_DELIVERY:
            shipment.status = Shipment.Status.FAILED
            shipment.save(update_fields=("status", "updated_at"))
        assignment.terminal_at = now
        _clear_location(assignment)
    elif action in {"decline", "cancel"}:
        assignment.terminal_at = now
        _clear_location(assignment)
    elif action == "resume":
        if (
            not assignment.rider.active
            or not assignment.rider.user.is_active
            or assignment.rider.user.suspended_at
        ):
            raise ValidationError("The assigned rider is inactive.")
        assignment.exception_reason = ""
    assignment.state = target
    if target in TERMINAL_STATES:
        assignment.pickup_address = ""
    assignment.save()
    if target in TERMINAL_STATES:
        archive_dispatch(assignment, order)
    _audit(assignment, order, user, action, {"reason": reason} if reason else None)
    if action == "exception":
        _notify_progress(
            order,
            title="Delivery issue",
            message="the assigned courier reported a problem; dispatch will review it.",
            event="delivery_exception",
        )
    elif action in {"return", "confirm_return"}:
        _notify_progress(
            order,
            title="Delivery returned",
            message="the courier reported the item returned; dispatch will review the next step.",
            event="delivery_returned",
        )
    return assignment


def _record_location(assignment, data, now):
    latitude, longitude, raw_time = (
        data.get("latitude"),
        data.get("longitude"),
        data.get("recorded_at"),
    )
    if (
        isinstance(latitude, bool)
        or isinstance(longitude, bool)
        or not isinstance(latitude, (int, float))
        or not isinstance(longitude, (int, float))
    ):
        raise ValidationError("Provide numeric latitude and longitude.")
    if (
        not isfinite(latitude)
        or not isfinite(longitude)
        or not -90 <= latitude <= 90
        or not -180 <= longitude <= 180
    ):
        raise ValidationError("Invalid location coordinates.")
    try:
        stamp = parse_datetime(raw_time) if isinstance(raw_time, str) else None
    except ValueError:
        stamp = None
    if (
        stamp is None
        or timezone.is_naive(stamp)
        or not now - LOCATION_TTL <= stamp <= now + timedelta(seconds=30)
    ):
        raise ValidationError("Location timestamp is stale or invalid.")
    if assignment.started_at and stamp < assignment.started_at:
        raise ValidationError("Location predates this delivery.")
    previous = assignment.latest_location_at
    if previous is not None:
        if (
            stamp == previous
            and latitude == assignment.latest_latitude
            and longitude == assignment.latest_longitude
        ):
            return
        if stamp < previous + LOCATION_INTERVAL:
            raise ValidationError(
                "Location updates must be fresh and at least ten seconds apart."
            )
    assignment.latest_latitude = float(latitude)
    assignment.latest_longitude = float(longitude)
    assignment.latest_location_at = stamp
    assignment.save(
        update_fields=(
            "latest_latitude",
            "latest_longitude",
            "latest_location_at",
            "updated_at",
        )
    )


def purge_delivery_locations(*, limit=1000):
    cutoff = timezone.now() - LOCATION_RETENTION
    # Bounded batch; predicate rechecked after a possible concurrent update.
    ids = list(
        DeliveryAssignment.objects.filter(latest_location_at__lt=cutoff)
        .order_by("latest_location_at")
        .values_list("id", flat=True)[:limit]
    )
    return DeliveryAssignment.objects.filter(
        id__in=ids, latest_location_at__lt=cutoff
    ).update(latest_latitude=None, latest_longitude=None, latest_location_at=None)
