from django.conf import settings

from .stripe import StripeCommerceProvider
from .paystack import PaystackCommerceProvider


def get_commerce_provider(*, country_code: str | None = None):
    country = str(country_code or "").upper()
    if country == "GH":
        return PaystackCommerceProvider()
    if country == "BR":
        return StripeCommerceProvider()
    # Preserve the older default for Stripe-only callers and existing tests.
    if not country and getattr(settings, "MARKETLIFT_COMMERCE_PROVIDER", "stripe") == "stripe":
        return StripeCommerceProvider()
    raise RuntimeError("Marketplace commerce provider is not configured for this country.")
