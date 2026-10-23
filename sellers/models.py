from django.conf import settings
from django.db import models

from marketlift.common.models import UUIDTimeStampedModel
from marketlift.markets.defaults import default_market_country_code


class SellerProfile(UUIDTimeStampedModel):
    class SellerType(models.TextChoices):
        INDIVIDUAL = "individual", "Individual"
        BUSINESS = "business", "Business"

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="seller_profile",
    )
    seller_type = models.CharField(
        max_length=16,
        choices=SellerType.choices,
        default=SellerType.INDIVIDUAL,
    )
    display_name = models.CharField(max_length=160, blank=True)
    public_phone = models.CharField(max_length=32, blank=True)
    public_location = models.JSONField(default=dict, blank=True)
    bio = models.CharField(max_length=240, blank=True)
    store_address = models.CharField(max_length=255, blank=True)
    opens_at = models.TimeField(null=True, blank=True)
    closes_at = models.TimeField(null=True, blank=True)
    country_code = models.CharField(
        max_length=2, default=default_market_country_code, db_index=True
    )
    activated_at = models.DateTimeField(auto_now_add=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    payment_verified_at = models.DateTimeField(null=True, blank=True)

    is_suspended = models.BooleanField(default=False)
    suspended_at = models.DateTimeField(null=True, blank=True)
    suspension_reason = models.TextField(blank=True)
    rating_average = models.DecimalField(max_digits=3, decimal_places=2, default=0)
    review_count = models.PositiveIntegerField(default=0)
    positive_review_percent = models.DecimalField(
        max_digits=5, decimal_places=2, default=0
    )

    class Meta:
        ordering = ("-activated_at",)

    def __str__(self) -> str:
        return self.display_name or "Seller"

    @property
    def verified(self) -> bool:
        return self.verified_at is not None

    @property
    def payment_verified(self) -> bool:
        # Query current evidence: a cached SellerProfile must not bypass a later
        # webhook revocation when checkout or a withdrawal is being processed.
        return (
            type(self)
            .objects.filter(
                pk=self.pk,
                verified_at__isnull=False,
                payment_verified_at__isnull=False,
                is_suspended=False,
            )
            .exists()
        )


class SellerSettings(UUIDTimeStampedModel):
    user_profile = models.OneToOneField(
        SellerProfile, on_delete=models.CASCADE, related_name="settings"
    )
    new_inquiry = models.BooleanField(default=True)
    listing_status = models.BooleanField(default=True)
    performance = models.BooleanField(default=True)
    auto_renew = models.BooleanField(default=False)
    show_phone = models.BooleanField(default=True)
    vacation = models.BooleanField(default=False)

    class Meta:
        verbose_name_plural = "seller settings"


class SellerFollow(UUIDTimeStampedModel):
    follower = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="followed_sellers",
    )
    seller = models.ForeignKey(
        SellerProfile,
        on_delete=models.CASCADE,
        related_name="followers",
    )

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=("follower", "seller"),
                name="sellers_unique_follow",
            )
        ]
        indexes = [
            models.Index(
                fields=("follower", "-created_at"), name="sellers_follow_user_idx"
            ),
            models.Index(
                fields=("seller", "-created_at"), name="sellers_follow_seller_idx"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.follower_id} follows {self.seller_id}"
