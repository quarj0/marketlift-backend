import uuid

from django.conf import settings
from django.db import models

from marketlift.common.models import UUIDTimeStampedModel


class DeliveryRider(UUIDTimeStampedModel):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="delivery_rider",
    )
    active = models.BooleanField(default=False, db_index=True)
    available = models.BooleanField(default=False, db_index=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    activated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        ordering = ("user__full_name", "user__email")


class DeliveryAssignment(UUIDTimeStampedModel):
    class State(models.TextChoices):
        UNASSIGNED = "unassigned", "Unassigned"
        ASSIGNED = "assigned", "Assigned"
        ACCEPTED = "accepted", "Accepted"
        OUT_FOR_DELIVERY = "out_for_delivery", "Out for delivery"
        EXCEPTION = "exception", "Exception"
        RETURNED = "returned", "Returned"
        DECLINED = "declined", "Declined"
        DELIVERED = "delivered", "Delivered"
        CANCELLED = "cancelled", "Cancelled"

    dispatch_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    state = models.CharField(
        max_length=24, choices=State.choices, default=State.UNASSIGNED, db_index=True
    )
    pickup_address = models.CharField(max_length=255, blank=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    terminal_at = models.DateTimeField(null=True, blank=True)
    exception_reason = models.CharField(max_length=120, blank=True)
    latest_latitude = models.FloatField(null=True, blank=True)
    latest_longitude = models.FloatField(null=True, blank=True)
    latest_location_at = models.DateTimeField(null=True, blank=True, db_index=True)

    class ConfirmationSource(models.TextChoices):
        RIDER_PIN = "rider_pin", "Rider PIN"
        BUYER_CONFIRMATION = "buyer_confirmation", "Buyer confirmation"
        ADMIN_OVERRIDE = "admin_override", "Administrator override"
        ADMIN_PIN = "admin_pin", "Administrator PIN"

    shipment = models.OneToOneField(
        "payments.Shipment",
        on_delete=models.PROTECT,
        related_name="delivery_assignment",
    )
    rider = models.ForeignKey(
        DeliveryRider,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="assignments",
    )
    assigned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    assigned_at = models.DateTimeField(null=True, blank=True)
    delivery_pin_ciphertext = models.TextField(blank=True)
    delivery_pin_failure_count = models.PositiveSmallIntegerField(default=0)
    delivery_pin_locked_until = models.DateTimeField(null=True, blank=True)
    delivered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    confirmation_source = models.CharField(
        max_length=32,
        choices=ConfirmationSource.choices,
        blank=True,
    )
    admin_override_reason = models.TextField(blank=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [
            models.Index(
                fields=("rider", "assigned_at"),
                name="delivery_assignment_rider_idx",
            ),
        ]


class DeliveryConfirmationAttempt(UUIDTimeStampedModel):
    assignment = models.ForeignKey(
        DeliveryAssignment,
        on_delete=models.PROTECT,
        related_name="confirmation_attempts",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    source = models.CharField(max_length=32)
    request_id = models.UUIDField(null=True, blank=True)
    success = models.BooleanField(default=False, db_index=True)
    reason = models.CharField(max_length=120, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [
            models.Index(
                fields=("assignment", "-created_at"),
                name="delivery_attempt_assign_idx",
            ),
        ]


class DeliveryDispatchHistory(UUIDTimeStampedModel):
    """Operational history only; deliberately no address, PIN or coordinates."""

    dispatch_id = models.UUIDField(unique=True, editable=False)
    order = models.ForeignKey("payments.Order", on_delete=models.PROTECT)
    rider = models.ForeignKey(DeliveryRider, on_delete=models.PROTECT)
    state = models.CharField(max_length=24, choices=DeliveryAssignment.State.choices)
    order_status = models.CharField(max_length=24)
    exception_reason = models.CharField(max_length=120, blank=True)
    assigned_at = models.DateTimeField(null=True, blank=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    terminal_at = models.DateTimeField()

    class Meta:
        ordering = ("-terminal_at", "-dispatch_id")
        indexes = [
            models.Index(
                fields=("rider", "-terminal_at"), name="dispatch_history_rider_idx"
            )
        ]
