"""Explicit launch gate for the separate Stripe Connect marketplace flow.

Seller subscription/promotion charges use the independent market payment
provider, so their availability must never implicitly enable Stripe Connect.
"""
from django.conf import settings
from django.core.exceptions import ValidationError


def stripe_commerce_ready() -> bool:
    return (
        bool(getattr(settings, "MARKETLIFT_COMMERCE_ENABLED", False))
        and getattr(settings, "MARKETLIFT_COMMERCE_PROVIDER", "") == "stripe"
        and bool(getattr(settings, "STRIPE_SECRET_KEY", ""))
        and bool(getattr(settings, "STRIPE_WEBHOOK_SECRET", ""))
        and bool(getattr(settings, "STRIPE_CONNECT_WEBHOOK_SECRET", ""))
    )


def require_stripe_commerce_ready() -> None:
    if not stripe_commerce_ready():
        raise ValidationError(
            "Stripe Connect checkout is not enabled or is missing a required "
            "secret/webhook configuration."
        )
