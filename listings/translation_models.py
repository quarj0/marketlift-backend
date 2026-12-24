"""Durable display cache and deployment-wide UTC daily budget."""

from django.db import models
from django.db.models import Q


class ListingDisplayTranslation(models.Model):
    class State(models.TextChoices):
        PENDING = "pending"
        RUNNING = "running"
        TRANSLATED = "translated"
        ORIGINAL = "original"
        RETRY = "retry"

    class Field(models.TextChoices):
        TITLE = "title"
        DESCRIPTION = "description"

    listing = models.ForeignKey(
        "listings.Listing",
        on_delete=models.CASCADE,
        related_name="display_translations",
    )
    target_locale = models.CharField(max_length=5)
    field = models.CharField(max_length=11, choices=Field.choices)
    source_digest = models.CharField(max_length=64)
    engine_revision = models.CharField(max_length=64)
    state = models.CharField(max_length=10, choices=State.choices)
    translated_text = models.TextField(null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    lease_token = models.UUIDField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    reserved_units_in_lease = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "listings"
        constraints = [
            models.UniqueConstraint(
                fields=("listing", "target_locale", "field"),
                name="listing_display_locale_field",
            ),
            models.CheckConstraint(
                condition=Q(target_locale__in=["en", "pt-BR"]),
                name="listing_display_supported_locale",
            ),
            models.CheckConstraint(
                condition=Q(field__in=["title", "description"]),
                name="listing_display_field",
            ),
            models.CheckConstraint(
                condition=Q(
                    state__in=["pending", "running", "translated", "original", "retry"]
                ),
                name="listing_display_state",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        state="running",
                        lease_token__isnull=False,
                        lease_until__isnull=False,
                    )
                    | (
                        ~Q(state="running")
                        & Q(lease_token__isnull=True, lease_until__isnull=True)
                    )
                ),
                name="listing_display_lease_state",
            ),
            models.CheckConstraint(
                condition=(
                    Q(state="translated", translated_text__isnull=False)
                    | (~Q(state="translated") & Q(translated_text__isnull=True))
                ),
                name="listing_display_text_state",
            ),
        ]
        indexes = [
            models.Index(
                fields=("state", "next_attempt_at"), name="listing_display_due_idx"
            ),
            models.Index(
                fields=("state", "lease_until"), name="listing_display_expired_idx"
            ),
        ]


class ListingTranslationBudget(models.Model):
    # The stable scope is deployment-owned; never reset it on engine revision
    # changes or accept it from a public request.
    scope = models.CharField(max_length=32)
    day = models.DateField()
    reserved_units = models.PositiveBigIntegerField(default=0)

    class Meta:
        app_label = "listings"
        constraints = [
            models.UniqueConstraint(
                fields=("scope", "day"), name="listing_translation_day_scope"
            )
        ]
