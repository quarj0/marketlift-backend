import strawberry
from dataclasses import asdict
from django.core.exceptions import ValidationError

from listings.models import Listing
from marketlift.graphql.auth import request_from_info, require_seller
from marketlift.graphql.errors import not_found_error, validation_error
from payments.models import Payment
from payments.providers.base import PaymentProviderError
from payments.services import (
    create_promotion_payment,
    create_subscription_payment,
    refresh_payment,
)
from promotions.models import PromotionProduct
from subscriptions.models import SellerPlan
from .inputs import CardPaymentInput, PaymentPayerInput
from .mappers import payment_to_type
from .types import PaymentType


def _dict(value):
    if value is None:
        return None
    return {key: val for key, val in asdict(value).items() if val is not None}


@strawberry.type
class PaymentMutation:
    @strawberry.mutation
    def create_subscription_payment(
        self,
        info: strawberry.Info,
        plan_id: str,
        billing_cycle: str,
        method: str,
        idempotency_key: str,
        auto_renew_consent: bool = False,
        payer: PaymentPayerInput | None = None,
        card: CardPaymentInput | None = None,
    ) -> PaymentType:
        seller = require_seller(info)
        try:
            plan = SellerPlan.objects.get(code=plan_id, active=True)
        except SellerPlan.DoesNotExist as exc:
            raise not_found_error("Seller plan", code="SELLER_PLAN_NOT_FOUND") from exc
        try:
            p = create_subscription_payment(
                seller=seller,
                plan=plan,
                billing_cycle=billing_cycle,
                auto_renew_consent=auto_renew_consent,
                method=method,
                idempotency_key=idempotency_key,
                payer=_dict(payer),
                card=_dict(card),
                request=request_from_info(info),
            )
        except (ValidationError, PaymentProviderError) as exc:
            raise validation_error(exc if isinstance(exc, ValidationError) else ValidationError(str(exc)), code="PAYMENT_VALIDATION_ERROR") from exc
        return payment_to_type(p)

    @strawberry.mutation
    def create_promotion_payment(
        self,
        info: strawberry.Info,
        listing_id: strawberry.ID,
        promotion_id: str,
        method: str,
        idempotency_key: str,
        payer: PaymentPayerInput | None = None,
        card: CardPaymentInput | None = None,
    ) -> PaymentType:
        seller = require_seller(info)
        try:
            listing = Listing.objects.get(pk=str(listing_id))
            product = PromotionProduct.objects.get(code=promotion_id, active=True)
        except (Listing.DoesNotExist, PromotionProduct.DoesNotExist, ValueError) as exc:
            raise not_found_error(
                "Listing or promotion", code="PAYMENT_TARGET_NOT_FOUND"
            ) from exc
        try:
            p = create_promotion_payment(
                seller=seller,
                listing=listing,
                product=product,
                method=method,
                idempotency_key=idempotency_key,
                payer=_dict(payer),
                card=_dict(card),
                request=request_from_info(info),
            )
        except (ValidationError, PaymentProviderError) as exc:
            raise validation_error(exc if isinstance(exc, ValidationError) else ValidationError(str(exc)), code="PAYMENT_VALIDATION_ERROR") from exc
        return payment_to_type(p)

    @strawberry.mutation
    def cancel_pending_plan_payment(self, info: strawberry.Info, id: strawberry.ID) -> PaymentType:
        seller = require_seller(info)
        try:
            payment = Payment.objects.get(pk=str(id), seller=seller, purpose="subscription", provider="stripe")
        except (Payment.DoesNotExist, ValueError) as exc:
            raise not_found_error("Payment", code="PAYMENT_NOT_FOUND") from exc
        if payment.status != Payment.Status.PENDING:
            return payment_to_type(payment)
        if not payment.provider_order_id:
            # An earlier Stripe checkout attempt may have timed out before a
            # session ID was persisted. Do not create an untracked session merely
            # to cancel it, or claim an ambiguous remote attempt was cancelled.
            raise validation_error(
                ValidationError("This checkout has no confirmed Stripe session. Retry it from your plan page before cancelling."),
                code="PAYMENT_VALIDATION_ERROR",
            )
        from payments.providers.stripe import StripeBillingProvider
        try:
            provider = StripeBillingProvider()
            session = provider.call(provider.client.v1.checkout.sessions.retrieve, payment.provider_order_id, operation="checkout.sessions.retrieve")
            if session.get("status") == "open":
                provider.call(provider.client.v1.checkout.sessions.expire, payment.provider_order_id, operation="checkout.sessions.expire")
            payment = refresh_payment(payment=payment, request=request_from_info(info))
        except (ValidationError, PaymentProviderError) as exc:
            raise validation_error(exc if isinstance(exc, ValidationError) else ValidationError(str(exc)), code="PAYMENT_VALIDATION_ERROR") from exc
        return payment_to_type(payment)

    @strawberry.mutation
    def refresh_payment(self, info: strawberry.Info, id: strawberry.ID) -> PaymentType:
        seller = require_seller(info)
        try:
            p = Payment.objects.select_related(
                "seller", "seller_plan", "listing", "promotion_product"
            ).get(pk=str(id), seller=seller)
        except (Payment.DoesNotExist, ValueError) as exc:
            raise not_found_error("Payment", code="PAYMENT_NOT_FOUND") from exc
        try:
            p = refresh_payment(payment=p, request=request_from_info(info))
        except (ValidationError, PaymentProviderError) as exc:
            raise validation_error(exc if isinstance(exc, ValidationError) else ValidationError(str(exc)), code="PAYMENT_VALIDATION_ERROR") from exc
        return payment_to_type(p)
