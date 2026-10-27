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


class GhanaPaystackPayoutAdapter:
    options = PayoutSetupOptions(
        provider="paystack",
        payout_methods=("mobile_money", "bank_account"),
        onboarding_type="embedded",
        requires_provider_verification=False,
    )

    def activate(self, *, seller, recipient_payload: dict, payout_method: str) -> SellerPaymentAccount:
        from .paystack_runtime import activate_seller_payments
        return activate_seller_payments(
            seller=seller, recipient_payload=recipient_payload, payout_method=payout_method
        )

    def refresh(self, *, seller) -> SellerPaymentAccount | None:
        from .paystack_runtime import sync_seller_payment_account
        return sync_seller_payment_account(seller=seller)

    def withdraw(self, *, seller) -> dict:
        from .paystack_runtime import withdraw_available_balance
        return withdraw_available_balance(seller=seller)


def get_seller_payout_adapter(*, country_code: str) -> SellerPayoutAdapter:
    provider = str(getattr(settings, "MARKETLIFT_COMMERCE_PROVIDER", "stripe")).strip().lower()
    country = str(country_code or "").strip().upper()
    if country == "GH":
        return GhanaPaystackPayoutAdapter()
    if country == "BR" and provider == "stripe":
        return StripeSellerPayoutAdapter()
    raise ValidationError(
        "Seller payouts are not enabled for this country/provider combination."
    )
