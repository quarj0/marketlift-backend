"""Private session-authenticated courier and dispatch API, independent of checkout."""

from functools import wraps
import json
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import OuterRef, Subquery, Q
from django.http import JsonResponse
from django.urls import path
from django.views.decorators.csrf import csrf_protect

from accounts.models import User
from audit.services import record_audit_event
from marketlift.graphql.auth import effective_admin_role
from marketlift.security.rate_limit import enforce_rate_limit
from rest_framework.exceptions import APIException

from payments.delivery_models import (
    DeliveryAssignment,
    DeliveryDispatchHistory,
    DeliveryRider,
)
from .delivery_services import (
    assign_delivery_rider,
    confirm_rider_delivery_pin,
    set_delivery_rider_access,
    start_rider_delivery,
    rider_for_user,
    _locked_rider,
)
from .delivery_operations import (
    ACTIVE_STATES,
    PRE_PICKUP,
    State,
    active_location,
    assignment_projection,
    history_projection,
    mutate_dispatch,
    valid_active_order,
    _iso,
)
from .models import CommercePayment, Order, Settlement, Shipment


def response(data, status=200):
    result = JsonResponse(data, status=status)
    result["Cache-Control"] = "private, no-store"
    result["Vary"] = "Cookie"
    return result


def error(code, detail, status):
    return response({"code": code, "detail": detail}, status)


def endpoint(*methods, rider=False, admin=False, rate=120):
    def decorator(view):
        @csrf_protect
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if request.method not in methods:
                result = error("method_not_allowed", "Unsupported method.", 405)
                result["Allow"] = ", ".join(methods)
                return result
            actor = request.user
            if not actor.is_authenticated:
                return error("authentication_required", "Sign in first.", 401)
            if not actor.is_active or actor.suspended_at is not None:
                return error("forbidden", "This account is unavailable.", 403)
            is_admin = request.marketlift_session_surface == "admin"
            if admin:
                if (
                    not is_admin
                    or not request.session.get("marketlift_admin_mfa_verified")
                    or effective_admin_role(actor)
                    not in {User.AdminRole.ADMIN, User.AdminRole.SUPER_ADMIN}
                ):
                    return error(
                        "forbidden",
                        "Administrator session and permission required.",
                        403,
                    )
            elif is_admin:
                return error("forbidden", "Use a marketplace session.", 403)
            if rider and rider_for_user(actor) is None:
                return error("forbidden", "Delivery rider access is not active.", 403)
            try:
                enforce_rate_limit(
                    request, f"delivery-{view.__name__}", limit=rate, window=60
                )
                return view(request, *args, **kwargs)
            except APIException as exc:
                result = error(
                    "rate_limited" if exc.status_code == 429 else "service_unavailable",
                    str(exc.detail),
                    exc.status_code,
                )
                if getattr(exc, "wait", None):
                    result["Retry-After"] = str(int(exc.wait))
                return result
            except (
                DeliveryAssignment.DoesNotExist,
                DeliveryDispatchHistory.DoesNotExist,
                DeliveryRider.DoesNotExist,
                Order.DoesNotExist,
                User.DoesNotExist,
            ):
                return error("not_found", "Delivery resource not found.", 404)
            except ValidationError as exc:
                detail = "; ".join(exc.messages)
                if getattr(exc, "message_dict", {}).get("deliveryPin"):
                    locked = "Too many" in detail
                    return error(
                        "pin_locked" if locked else "pin_invalid",
                        detail,
                        429 if locked else 409,
                    )
                return error("state_conflict", detail, 409)
            except InputError as exc:
                return error("invalid_request", str(exc), 400)

        return wrapped

    return decorator


class InputError(ValueError):
    pass


def body(request):
    if len(request.body) > 8192:
        raise InputError("Request is too large.")
    try:
        value = json.loads(request.body or b"{}")
    except (ValueError, UnicodeError):
        raise InputError("Expected a JSON object.") from None
    if not isinstance(value, dict):
        raise InputError("Expected a JSON object.")
    return value


def uuid_field(data, key):
    value = data.get(key)
    try:
        return UUID(value) if isinstance(value, str) else UUID("")
    except ValueError:
        raise InputError(f"Provide a valid {key}.") from None


def page(request, qs, mapper):
    try:
        limit = int(request.GET.get("limit", "25"))
        offset = int(request.GET.get("offset", "0"))
    except ValueError:
        raise InputError("Invalid pagination.") from None
    if not 1 <= limit <= 100 or not 0 <= offset <= 10000:
        raise InputError("Pagination is outside the allowed range.")
    return response(
        {
            "results": [mapper(row) for row in qs[offset : offset + limit]],
            "count": qs.count(),
            "limit": limit,
            "offset": offset,
        }
    )


def rider_projection(rider, *, admin=False):
    effective_active = bool(
        rider and rider.active and rider.user.is_active and not rider.user.suspended_at
    )
    result = {
        "id": str(rider.id) if rider else None,
        "active": effective_active,
        "available": bool(
            rider
            and rider.active
            and rider.available
            and rider.user.is_active
            and not rider.user.suspended_at
        ),
        "onboarding_status": (
            "not_started"
            if rider is None
            else (
                "active"
                if effective_active
                else (
                    "inactive"
                    if rider.activated_by_id or rider.reviewed_at or rider.active
                    else "pending"
                )
            )
        ),
    }
    if admin:
        result.update(
            user_id=str(rider.user_id),
            email=rider.user.email,
            name=rider.user.full_name,
        )
    return result


def assignments_queryset():
    return DeliveryAssignment.objects.select_related(
        "shipment__order", "rider__user"
    ).filter(shipment__order__fulfillment_method=Order.FulfillmentMethod.LOCAL_DELIVERY)


def active_query(qs, *, include_unassigned=False):
    latest = CommercePayment.objects.filter(
        order_id=OuterRef("shipment__order_id")
    ).order_by("-created_at", "-pk")
    before_pickup = [State.ASSIGNED, State.ACCEPTED]
    if include_unassigned:
        before_pickup.extend(
            [State.UNASSIGNED, State.RETURNED, State.DECLINED, State.CANCELLED]
        )
    # Preserve custody visibility even when a payment or dispute interrupts the workflow.
    return qs.annotate(
        latest_payment_status=Subquery(latest.values("status")[:1])
    ).filter(
        Q(
            state__in=before_pickup,
            shipment__order__status__in=PRE_PICKUP,
            shipment__order__paid_at__isnull=False,
            shipment__order__settlement__status=Settlement.Status.HELD,
            shipment__order__settlement__release_after__isnull=True,
            shipment__status__in=[
                Shipment.Status.PENDING,
                Shipment.Status.READY,
                Shipment.Status.SHIPPED,
                Shipment.Status.FAILED,
            ],
            latest_payment_status=CommercePayment.Status.APPROVED,
        )
        | Q(state__in=[State.OUT_FOR_DELIVERY, State.EXCEPTION])
    )


@endpoint("GET")
def me(request):
    rider = (
        DeliveryRider.objects.select_related("user").filter(user=request.user).first()
    )
    return response(rider_projection(rider))


@endpoint("POST", rate=10)
@transaction.atomic
def onboarding(request):
    rider, created = DeliveryRider.objects.get_or_create(
        user=request.user, defaults={"active": False}
    )
    if created:
        record_audit_event(
            actor=request.user,
            action="delivery.rider_requested",
            target=request.user,
            target_type="user",
            metadata={"rider_id": str(rider.id)},
        )
    return response(rider_projection(rider), 201 if created else 200)


@endpoint("PATCH", rider=True)
@transaction.atomic
def availability(request):
    data = body(request)
    if type(data.get("available")) is not bool:
        raise InputError("available must be boolean.")
    rider = _locked_rider(request.user)
    if rider.available != data["available"]:
        rider.available = data["available"]
        rider.save(update_fields=("available", "updated_at"))
        record_audit_event(
            actor=request.user,
            action="delivery.availability_changed",
            target=rider,
            target_type="delivery_rider",
            metadata={"available": rider.available},
        )
    return response(rider_projection(rider))


@endpoint("GET", rider=True)
def assignments(request):
    rider = rider_for_user(request.user)
    history = request.GET.get("history", "0")
    if history not in {"0", "1"}:
        raise InputError("history must be 0 or 1.")
    if history == "1":
        qs = DeliveryDispatchHistory.objects.select_related("order").filter(rider=rider)
        return page(request, qs, history_projection)
    qs = active_query(
        assignments_queryset().filter(
            rider=rider,
            rider__active=True,
            rider__user__is_active=True,
            rider__user__suspended_at__isnull=True,
        )
    ).order_by("-assigned_at", "-dispatch_id")
    return page(request, qs, assignment_projection)


@endpoint("GET", rider=True)
def assignment_detail(request, dispatch_id):
    rider = rider_for_user(request.user)
    row = assignments_queryset().filter(dispatch_id=dispatch_id, rider=rider).first()
    if row is not None and row.state not in {
        State.RETURNED,
        State.DECLINED,
        State.DELIVERED,
        State.CANCELLED,
    }:
        return response(assignment_projection(row))
    history = DeliveryDispatchHistory.objects.select_related("order").get(
        dispatch_id=dispatch_id, rider=rider
    )
    return response(history_projection(history))


@endpoint("POST", rider=True)
def assignment_action(request, dispatch_id, action):
    if action not in {
        "accept",
        "decline",
        "start",
        "complete",
        "exception",
        "return",
        "location",
    }:
        raise DeliveryAssignment.DoesNotExist
    data = body(request)
    if action in {"start", "complete"}:
        active_rider = rider_for_user(request.user)
        row = assignments_queryset().get(dispatch_id=dispatch_id, rider=active_rider)
        if action == "start":
            start_rider_delivery(
                order=row.shipment.order,
                rider_user=request.user,
                dispatch_id=dispatch_id,
                require_accepted=True,
            )
        else:
            pin = data.get("pin")
            if not isinstance(pin, str) or len(pin) > 32:
                raise InputError("Provide a delivery PIN.")
            raw_key = request.headers.get("Idempotency-Key")
            key = (
                uuid_field({"idempotency_key": raw_key}, "idempotency_key")
                if raw_key
                else None
            )
            confirm_rider_delivery_pin(
                order=row.shipment.order,
                rider_user=request.user,
                delivery_pin=pin,
                dispatch_id=dispatch_id,
                request_id=key,
            )
        row = assignments_queryset().get(dispatch_id=dispatch_id, rider=active_rider)
    else:
        row = mutate_dispatch(dispatch_id, request.user, action, data)
    return response(assignment_projection(row))


@endpoint("GET")
def progress(request, order_id):
    order = Order.objects.filter(
        Q(buyer=request.user) | Q(seller__user=request.user),
        pk=order_id,
        fulfillment_method=Order.FulfillmentMethod.LOCAL_DELIVERY,
    ).first()
    if order is None:
        raise Order.DoesNotExist
    row = assignments_queryset().filter(shipment__order=order).first()
    if row is None:
        return response(
            {
                "order_id": str(order.id),
                "reference": order.reference,
                "state": State.UNASSIGNED,
                "order_status": order.status,
                "assigned_at": None,
                "accepted_at": None,
                "started_at": None,
                "completed_at": None,
                "updated_at": _iso(order.updated_at),
                "latest_location": None,
            }
        )
    current = assignment_projection(row)
    latest = (
        active_location(row, active=valid_active_order(row))
        if order.buyer_id == request.user.pk
        else None
    )
    return response(
        {
            **{
                key: current[key]
                for key in (
                    "order_id",
                    "reference",
                    "state",
                    "order_status",
                    "assigned_at",
                    "accepted_at",
                    "started_at",
                    "completed_at",
                    "updated_at",
                )
            },
            "latest_location": latest,
        }
    )


@endpoint("GET", admin=True)
def admin_riders(request):
    qs = DeliveryRider.objects.select_related("user").order_by("user__email", "id")
    return page(request, qs, lambda row: rider_projection(row, admin=True))


@endpoint("POST", admin=True)
def admin_activate(request, user_id):
    data = body(request)
    if type(data.get("active")) is not bool:
        raise InputError("active must be boolean.")
    user = User.objects.get(pk=user_id)
    rider = set_delivery_rider_access(
        user=user, actor=request.user, active=data["active"]
    )
    return response(rider_projection(rider, admin=True))


@endpoint("GET", admin=True)
def admin_assignments(request):
    qs = assignments_queryset().order_by("-updated_at", "-dispatch_id")
    history = request.GET.get("history", "0")
    if history not in {"0", "1"}:
        raise InputError("history must be 0 or 1.")
    if history == "1":
        archived = DeliveryDispatchHistory.objects.select_related(
            "order", "rider__user"
        )
        return page(
            request,
            archived,
            lambda row: {
                **history_projection(row),
                "rider_id": str(row.rider_id),
                "rider_name": row.rider.user.full_name,
                "exception_reason": row.exception_reason or None,
            },
        )
    return page(
        request,
        active_query(qs, include_unassigned=True),
        lambda row: assignment_projection(row, admin=True),
    )


@endpoint("POST", admin=True)
def admin_assign(request):
    data = body(request)
    order = Order.objects.get(pk=uuid_field(data, "order_id"))
    rider = DeliveryRider.objects.get(pk=uuid_field(data, "rider_id"))
    assign_delivery_rider(
        order=order,
        rider=rider,
        actor=request.user,
        pickup_address=data.get("pickup_address"),
    )
    row = assignments_queryset().get(shipment__order=order, rider=rider)
    return response(assignment_projection(row, admin=True))


@endpoint("POST", admin=True)
def admin_action(request, dispatch_id, action):
    if action not in {"cancel", "resume", "confirm_return"}:
        raise DeliveryAssignment.DoesNotExist
    row = mutate_dispatch(dispatch_id, request.user, action, body(request), admin=True)
    return response(assignment_projection(row, admin=True))


urlpatterns = [
    path("me/", me),
    path("onboarding/", onboarding),
    path("availability/", availability),
    path("assignments/", assignments),
    path("assignments/<uuid:dispatch_id>/", assignment_detail),
    path("assignments/<uuid:dispatch_id>/<str:action>/", assignment_action),
    path("orders/<uuid:order_id>/progress/", progress),
    path("admin/riders/", admin_riders),
    path("admin/riders/<uuid:user_id>/activate/", admin_activate),
    path("admin/assignments/", admin_assignments),
    path("admin/assign/", admin_assign),
    path("admin/assignments/<uuid:dispatch_id>/<str:action>/", admin_action),
]
