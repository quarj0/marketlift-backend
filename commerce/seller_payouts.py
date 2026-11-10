"""Seller payout integration boundary.

Buyer charge orchestration and seller settlement are separate concerns. This
registry intentionally activates only approved implementations; advertising an
unimplemented Pix or bank transfer rail would put sellers' funds at risk.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from django.conf import settings
from django.core.exceptions import ValidationError

from .models import SellerPaymentAccount


@dataclass(frozen=True)
class PayoutSetupOptions:
    provider: str
    payout_methods: tuple[str, ...]
    onboarding_type: str  # provider_hosted | embedded
    requires_provider_verification: bool


class SellerPayoutAdapter(Protocol):
    options: PayoutSetupOptions

    def activate(self, *, seller, recipient_payload: dict, payout_method: str) -> SellerPaymentAccount: ...
    def refresh(self, *, seller) -> SellerPaymentAccount | None: ...
    def withdraw(self, *, seller) -> dict: ...


class GhanaPaystackPayoutAdapter:
    options = PayoutSetupOptions(
        provider="paystack",
        payout_methods=("bank_account", "mobile_money"),
        onboarding_type="embedded",
        requires_provider_verification=False,
    )

    def activate(self, *, seller, recipient_payload: dict, payout_method: str) -> SellerPaymentAccount:
        from .ghana_payouts import activate_ghana_seller
        return activate_ghana_seller(
            seller=seller, recipient_payload=recipient_payload, payout_method=payout_method
        )

    def refresh(self, *, seller) -> SellerPaymentAccount | None:
        from .ghana_payouts import refresh_ghana_seller
        return refresh_ghana_seller(seller=seller)

    def withdraw(self, *, seller) -> dict:
        from .ghana_payouts import withdraw_ghana_balance
        return withdraw_ghana_balance(seller=seller)


class StripeSellerPayoutAdapter:
    options = PayoutSetupOptions(
        provider="stripe",
        payout_methods=("bank_account",),
        onboarding_type="provider_hosted",
        requires_provider_verification=True,
    )

    def activate(self, *, seller, recipient_payload: dict, payout_method: str) -> SellerPaymentAccount:
        # Marketlift already verifies identity using Didit Tier 2. Never create a
        # provider account for someone whose Tier 2 grant is not currently valid.
        # Provider-specific KYC is separate and must still be satisfied if due.
        if not seller.payment_verified:
            raise ValidationError("Complete Marketlift Tier 2 identity verification before enabling payouts.")
        if payout_method not in self.options.payout_methods:
            raise ValidationError({"payoutMethod": "This payout method is not supported for Stripe Connect."})
        from .stripe_runtime import activate_seller_payments
        return activate_seller_payments(
            seller=seller, recipient_payload=recipient_payload, payout_method=payout_method
        )

    def refresh(self, *, seller) -> SellerPaymentAccount | None:
        from .stripe_runtime import sync_seller_payment_account_from_stripe
        return sync_seller_payment_account_from_stripe(seller=seller)

    def withdraw(self, *, seller) -> dict:
        from .stripe_runtime import withdraw_available_balance
        return withdraw_available_balance(seller=seller)


def get_seller_payout_adapter(*, country_code: str) -> SellerPayoutAdapter:
    provider = str(getattr(settings, "MARKETLIFT_COMMERCE_PROVIDER", "stripe")).strip().lower()
    country = str(country_code or "").strip().upper()
    if country == "BR" and provider == "stripe":
        return StripeSellerPayoutAdapter()
    if country == "GH":
        from .flags import require_country_commerce_ready
        require_country_commerce_ready(country)
        return GhanaPaystackPayoutAdapter()
    raise ValidationError(
        "Seller payouts are not enabled for this country/provider combination."
    )
