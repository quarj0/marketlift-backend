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


def paystack_ghana_commerce_ready() -> bool:
    return (
        bool(getattr(settings, "MARKETLIFT_GH_COMMERCE_ENABLED", False))
        and bool(getattr(settings, "PAYSTACK_SECRET_KEY", ""))
        and bool(getattr(settings, "MARKETLIFT_PAYMENTS_ENABLED", False))
    )


def commerce_ready_for_country(country_code: str) -> bool:
    country = str(country_code or "").upper()
    if country == "GH":
        return paystack_ghana_commerce_ready()
    if country == "BR":
        return stripe_commerce_ready()
    return False


def require_ghana_commerce_ready() -> None:
    if not paystack_ghana_commerce_ready():
        raise ValidationError(
            "Ghana marketplace payments are not enabled or Paystack is not configured."
        )


def require_stripe_commerce_ready() -> None:
    if not stripe_commerce_ready():
        raise ValidationError(
            "Stripe Connect checkout is not enabled or is missing a required "
            "secret/webhook configuration."
        )
