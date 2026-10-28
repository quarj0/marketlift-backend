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


def ghana_paystack_commerce_ready() -> bool:
    return (
        bool(getattr(settings, "MARKETLIFT_COMMERCE_ENABLED", False))
        and bool(getattr(settings, "MARKETLIFT_GH_COMMERCE_ENABLED", False))
        and bool(getattr(settings, "PAYSTACK_SECRET_KEY", ""))
        and bool(getattr(settings, "MARKETLIFT_PAYMENTS_ENABLED", False))
        and (
            str(getattr(settings, "MARKETLIFT_ENV", "")).lower() not in {"production", "prod"}
            or (
                str(getattr(settings, "PAYSTACK_SECRET_KEY", "")).startswith("sk_live_")
                and bool(getattr(settings, "MARKETLIFT_GH_IDENTITY_LIVE_ENABLED", False))
                and bool(getattr(settings, "DIDIT_GH_WORKFLOW_ID", ""))
                and bool(getattr(settings, "DIDIT_WEBHOOK_SECRET", ""))
                and str(getattr(settings, "DIDIT_ENVIRONMENT", "")) == "live"
            )
        )
    )


def commerce_ready_for_country(country_code: str) -> bool:
    if country_code == "GH":
        return ghana_paystack_commerce_ready()
    return country_code == "BR" and stripe_commerce_ready()


def require_country_commerce_ready(country_code: str) -> None:
    if not commerce_ready_for_country(country_code):
        raise ValidationError("Online checkout is not enabled for this market.")


def commerce_provider_for_country(country_code: str) -> str:
    if country_code == "GH":
        return "paystack"
    if country_code == "BR":
        return "stripe"
    raise ValidationError("Online checkout is not supported in this market.")


def require_stripe_commerce_ready() -> None:
    if not stripe_commerce_ready():
        raise ValidationError(
            "Stripe Connect checkout is not enabled or is missing a required "
            "secret/webhook configuration."
        )
