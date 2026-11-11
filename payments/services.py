from __future__ import annotations

import uuid
from decimal import Decimal
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from audit.services import record_audit_event
from notifications.services import create_admin_notifications, create_notification
from marketlift.markets.service import profile_for_country_code
from marketlift.markets.pricing import promotion_price, seller_plan_price
from promotions.models import ListingPromotion
from subscriptions.services import activate_paid_subscription
from .models import Payment
from .providers import get_payment_provider
from .providers.base import PaymentProviderError, ProviderResult


def require_payments_enabled():
    if not getattr(settings, "MARKETLIFT_PAYMENTS_ENABLED", False):
        raise ValidationError("Payments and paid seller tools are not available yet.")


def _reference():
    return f"ML-{uuid.uuid4().hex.upper()}"[:64]


def _money(value) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"))


def _status_from_provider(status: str, detail: str = ""):
    status = (status or "").lower()
    detail = (detail or "").lower()
    if status in {"processed", "success", "successful"} or detail == "accredited":
        return Payment.Status.PAID
    if status in {"refunded", "reversed"} or detail in {"refunded", "reversed"}:
        return Payment.Status.REFUNDED
    if status in {"cancelled", "canceled", "expired", "abandoned"}:
        return Payment.Status.CANCELLED
    if status in {"failed", "rejected"}:
        return Payment.Status.FAILED
    return Payment.Status.PENDING


def _market_for_seller(seller):
    return profile_for_country_code(getattr(seller, "country_code", None))


def _validate_payment_method(*, seller, method: str):
    profile = _market_for_seller(seller)
    allowed = set(profile.payment_methods)
    if method not in Payment.Method.values or method not in allowed:
        raise ValidationError(
            {
                "method": (
                    f"Payment method {method!r} is not available for {profile.country_name}. "
                    f"Available methods: {', '.join(sorted(allowed))}."
                )
            }
        )
    return profile


def _split_name(full_name: str):
    bits = (full_name or "").strip().split(maxsplit=1)
    return (bits[0] if bits else "Marketlift", bits[1] if len(bits) > 1 else "User")


def build_payer(*, user, payer: dict | None, method: str):
    payer = dict(payer or {})
    first, last = _split_name(user.full_name)
    result = {
        "email": payer.get("email") or user.email,
        "first_name": payer.get("first_name") or first,
        "last_name": payer.get("last_name") or last,
    }
    identification_type = (payer.get("identification_type") or "").strip()
    identification_number = (payer.get("identification_number") or "").strip()
    if identification_type or identification_number:
        if not identification_type or not identification_number:
            raise ValidationError(
                "Both identification type and number are required together."
            )
        result["identification"] = {
            "type": identification_type,
            "number": identification_number,
        }
    if method == Payment.Method.BOLETO:
        required = (
            "identification_type",
            "identification_number",
            "zip_code",
            "street_name",
            "street_number",
            "neighborhood",
            "city",
            "state",
        )
        missing = [k for k in required if not str(payer.get(k) or "").strip()]
        if missing:
            raise ValidationError({"payer": f"Boleto requires: {', '.join(missing)}."})
        result["identification"] = {
            "type": identification_type,
            "number": identification_number,
        }
        result["address"] = {
            "zip_code": payer["zip_code"],
            "street_name": payer["street_name"],
            "street_number": payer["street_number"],
            "neighborhood": payer["neighborhood"],
            "city": payer["city"],
            "state": str(payer["state"]).upper(),
        }
    return result


@transaction.atomic
def _prepare_subscription_payment(
    *,
    seller,
    plan,
    billing_cycle: str,
    method: str,
    auto_renew_consent: bool = False,
    idempotency_key: str,
    payer=None,
    card=None,
    request=None,
):
    """Return the durable attempt and any rejection to raise after committing it."""
    require_payments_enabled()
    from subscriptions.models import SellerSubscription
    type(seller).objects.select_for_update().get(pk=seller.pk)

    if seller.is_suspended:
        raise ValidationError("Selling access is suspended.")
    if not plan.active:
        raise ValidationError("This seller plan is unavailable.")
    if billing_cycle not in SellerSubscription.BillingCycle.values:
        raise ValidationError({"billingCycle": "Invalid billing cycle."})
    profile = _validate_payment_method(seller=seller, method=method)
    if plan.code == "free":
        raise ValidationError("The Free plan does not require a payment.")
    key = (idempotency_key or "").strip()
    if not key:
        raise ValidationError({"idempotencyKey": "An idempotency key is required."})
    existing = Payment.objects.filter(idempotency_key=key).first()
    if existing:
        if existing.seller_id != seller.id:
            raise ValidationError("This idempotency key belongs to another payment.")
        if (
            existing.purpose != Payment.Purpose.SUBSCRIPTION
            or existing.seller_plan_id != plan.id
            or existing.billing_cycle != billing_cycle
            or existing.method != method
        ):
            raise ValidationError("Idempotency key has already been used for a different purchase.")
        return existing, ""
    provider_name = get_payment_provider(country_code=profile.country_code).name
    if provider_name == "stripe":
        if not auto_renew_consent:
            raise ValidationError("Consent to automatic renewal is required for this subscription.")
        from subscriptions.stripe_billing import latest_stripe_subscription
        if latest_stripe_subscription(seller):
            raise ValidationError("Manage your existing Stripe subscription instead of creating another one.")
        pending = Payment.objects.filter(seller=seller, provider="stripe", purpose="subscription", status=Payment.Status.PENDING).first()
        if pending:
            pending = refresh_payment(payment=pending, request=request)
            if pending.status == Payment.Status.PENDING:
                if pending.seller_plan_id == plan.id and pending.billing_cycle == billing_cycle:
                    return pending, ""
                return pending, "Complete or cancel the existing subscription checkout before choosing another plan."
            if pending.status == Payment.Status.PAID:
                # Do not roll back the confirmed payment/subscription just to
                # reject a second purchase. The caller raises after commit.
                return pending, "Your subscription is already active. Manage it from your plan page."
    amount = _money(
        seller_plan_price(
            plan=plan,
            country_code=profile.country_code,
            billing_cycle=billing_cycle,
        )
    )
    if amount <= 0:
        raise ValidationError("A paid purchase must have a positive configured price.")
    payment = Payment(
        user=seller.user,
        seller=seller,
        purpose=Payment.Purpose.SUBSCRIPTION,
        auto_renew_consented_at=timezone.now() if provider_name == "stripe" else None,
        method=method,
        amount=amount,
        country_code=profile.country_code,
        currency=profile.currency,
        reference=_reference(),
        idempotency_key=key,
        provider=get_payment_provider(country_code=profile.country_code).name,
        seller_plan=plan,
        billing_cycle=billing_cycle,
    )
    payment.full_clean()
    payment.save()
    return payment, ""


def create_subscription_payment(**kwargs):
    # Commit the local attempt before a network call. An ambiguous timeout must
    # retry the same reference/Stripe idempotency key, never create a second one.
    payment, rejection = _prepare_subscription_payment(**kwargs)
    if rejection:
        raise ValidationError(rejection)
    if payment.provider == "stripe":
        if payment.status == Payment.Status.PENDING and not payment.provider_order_id:
            _send_to_provider(payment=payment, payer=build_payer(user=payment.user, payer=kwargs.get("payer"), method=payment.method), card=None, request=kwargs.get("request"))
        return payment
    with transaction.atomic():
        type(payment.seller).objects.select_for_update().get(pk=payment.seller_id)
        Payment.objects.select_for_update().get(pk=payment.pk)
        payment.refresh_from_db()
        if payment.status == Payment.Status.PENDING and not payment.provider_order_id:
            _send_to_provider(
                payment=payment,
                payer=build_payer(user=payment.user, payer=kwargs.get("payer"), method=payment.method),
                card=kwargs.get("card"), request=kwargs.get("request"),
            )
    return payment


@transaction.atomic
def create_promotion_payment(
    *,
    seller,
    listing,
    product,
    method: str,
    idempotency_key: str,
    payer=None,
    card=None,
    request=None,
):
    require_payments_enabled()
    if seller.is_suspended:
        raise ValidationError("Selling access is suspended.")
    if listing.seller_id != seller.id:
        raise ValidationError("You can only promote your own listing.")
    if listing.status != listing.Status.PUBLISHED:
        raise ValidationError("Only published listings can be promoted.")
    if not product.active:
        raise ValidationError("This promotion is unavailable.")
    profile = _validate_payment_method(seller=seller, method=method)
    key = (idempotency_key or "").strip()
    if not key:
        raise ValidationError({"idempotencyKey": "An idempotency key is required."})
    existing = Payment.objects.filter(idempotency_key=key).first()
    if existing:
        if existing.seller_id != seller.id:
            raise ValidationError("This idempotency key belongs to another payment.")
        if (
            existing.purpose != Payment.Purpose.PROMOTION
            or existing.listing_id != listing.id
            or existing.promotion_product_id != product.id
            or existing.method != method
        ):
            raise ValidationError("Idempotency key has already been used for a different purchase.")
        return existing
    payment = Payment(
        user=seller.user,
        seller=seller,
        purpose=Payment.Purpose.PROMOTION,
        method=method,
        amount=_money(
            promotion_price(product=product, country_code=profile.country_code)
        ),
        country_code=profile.country_code,
        currency=profile.currency,
        reference=_reference(),
        idempotency_key=key,
        provider=get_payment_provider(country_code=profile.country_code).name,
        listing=listing,
        promotion_product=product,
    )
    payment.full_clean()
    payment.save()
    _send_to_provider(
        payment=payment,
        payer=build_payer(user=seller.user, payer=payer, method=method),
        card=card,
        request=request,
    )
    return payment


def _send_to_provider(*, payment, payer, card, request=None):
    try:
        provider = get_payment_provider(name=payment.provider)
        result = provider.create_order(payment=payment, payer=payer, card=card)
    except PaymentProviderError as exc:
        if payment.provider == "stripe":
            # A rejected request is definitive. A timeout may have succeeded;
            # keep it pending for signed webhooks/read-only reconciliation.
            with transaction.atomic():
                # Webhooks can settle this payment during the network call.
                # Use the same lock order as provider reconciliation and reload
                # before deciding whether the error can change its outcome.
                type(payment.seller).objects.select_for_update().get(pk=payment.seller_id)
                Payment.objects.select_for_update().get(pk=payment.pk)
                payment.refresh_from_db()
                if payment.status != Payment.Status.PENDING:
                    return payment
                payment.failure_message = str(exc)
                fields = ["failure_message", "updated_at"]
                if not exc.retryable:
                    payment.status = Payment.Status.FAILED
                    payment.failed_at = timezone.now()
                    payment.provider_status = "failed"
                    fields.extend(("status", "failed_at", "provider_status"))
                payment.save(update_fields=fields)
            return payment
        payment.status = Payment.Status.FAILED
        payment.failure_message = str(exc)
        payment.failed_at = timezone.now()
        payment.save(
            update_fields=("status", "failure_message", "failed_at", "updated_at")
        )
        create_admin_notifications(
            notification_type="payment",
            title="Marketlift payment failed",
            body=f"Payment {payment.reference} failed during provider checkout.",
            href="/payments",
            data={"paymentId": str(payment.id), "reference": payment.reference},
            preference="admin_payment_failure_alerts",
        )
        raise ValidationError(str(exc)) from exc
    sync_payment_from_provider(payment=payment, result=result, request=request)


@transaction.atomic
def sync_payment_from_provider(
    *, payment: Payment, result: ProviderResult, request=None
):
    # A launch pause stops new sales, not reconciliation of already-paid contracts.
    type(payment.seller).objects.select_for_update().get(pk=payment.seller_id)
    Payment.objects.select_for_update().get(pk=payment.pk)
    payment.refresh_from_db()
    old = payment.status
    if result.currency and result.currency.upper() != payment.currency.upper():
        raise ValidationError(
            "Payment provider returned a different currency than the Marketlift payment."
        )
    if result.amount is not None and _money(result.amount) != _money(payment.amount):
        raise ValidationError(
            "Payment provider returned a different amount than the Marketlift payment."
        )
    payment.provider_order_id = result.order_id or payment.provider_order_id
    payment.provider_payment_id = result.payment_id or payment.provider_payment_id
    payment.provider_status = result.status
    payment.provider_status_detail = result.status_detail
    payment.failure_message = ""
    payment.checkout_data = {**(payment.checkout_data or {}), **(result.checkout_data or {})}
    new = _status_from_provider(result.status, result.status_detail)
    if (
        payment.status in {Payment.Status.PAID, Payment.Status.REFUNDED, Payment.Status.FAILED, Payment.Status.CANCELLED}
        and new == Payment.Status.PENDING
    ):
        new = payment.status
    payment.status = new
    now = timezone.now()
    if new == Payment.Status.PAID and not payment.paid_at:
        payment.paid_at = now
    if new == Payment.Status.FAILED and not payment.failed_at:
        payment.failed_at = now
    if new == Payment.Status.CANCELLED and not payment.cancelled_at:
        payment.cancelled_at = now
    if new == Payment.Status.REFUNDED and not payment.refunded_at:
        payment.refunded_at = now
    payment.save()
    if new == Payment.Status.PAID:
        _fulfil_paid_payment(payment=payment, request=request)
    if old != new:
        record_audit_event(
            actor=None,
            action=f"payment.{new}",
            target=payment,
            target_type="payment",
            target_label=payment.reference,
            metadata={
                "provider": payment.provider,
                "provider_status": result.status,
                "purpose": payment.purpose,
            },
            request=request,
        )
        create_notification(
            user=payment.user,
            notification_type="payment",
            title=(
                "Payment confirmed"
                if new == Payment.Status.PAID
                else f"Payment {payment.get_status_display().lower()}"
            ),
            body=f"Marketlift payment {payment.reference} is {payment.get_status_display().lower()}.",
            href="/selling/payments",
            data={"payment_id": str(payment.id), "status": new},
        )
        if new == Payment.Status.FAILED:
            create_admin_notifications(
                notification_type="payment",
                title="Marketlift payment failed",
                body=f"Payment {payment.reference} changed to failed.",
                href="/payments",
                data={"paymentId": str(payment.id), "reference": payment.reference},
                preference="admin_payment_failure_alerts",
            )
    return payment


@transaction.atomic
def _fulfil_paid_payment(*, payment: Payment, request=None):
    if payment.purpose == Payment.Purpose.SUBSCRIPTION:
        if payment.subscription_id:
            return payment
        if payment.provider == "stripe":
            from subscriptions.stripe_billing import sync_subscription
            provider_id = (payment.checkout_data or {}).get("stripe_subscription_id")
            if not provider_id:
                raise ValidationError("Stripe has not confirmed a subscription for this payment.")
            subscription = sync_subscription(provider_id)
            if not subscription:
                raise ValidationError("Stripe has not confirmed the paid subscription period.")
            payment.subscription = subscription
            payment.save(update_fields=("subscription", "updated_at"))
            return payment
        subscription = activate_paid_subscription(
            seller=payment.seller,
            plan=payment.seller_plan,
            billing_cycle=payment.billing_cycle,
            actor=payment.user,
            request=request,
        )
        payment.subscription = subscription
        payment.save(update_fields=("subscription", "updated_at"))
        return payment
    if payment.purpose == Payment.Purpose.PROMOTION:
        if payment.listing_promotion_id:
            return payment
        from datetime import timedelta

        activation = ListingPromotion.objects.create(
            listing=payment.listing,
            product=payment.promotion_product,
            source=ListingPromotion.Source.PURCHASE,
            starts_at=timezone.now(),
            ends_at=timezone.now()
            + timedelta(days=payment.promotion_product.duration_days),
        )
        payment.listing_promotion = activation
        payment.save(update_fields=("listing_promotion", "updated_at"))
        create_notification(
            user=payment.user,
            notification_type="promotion",
            title="Promotion activated",
            body=f"{payment.promotion_product.name} is now active for {payment.listing.title}.",
            href="/selling/listings",
        )
        return payment


def refresh_payment(*, payment, request=None):
    # Payment history, status polling and webhook reconciliation must never
    # create a Stripe Checkout Session. Only an explicit checkout mutation may
    # retry an uninitialized attempt, using its persisted idempotency key.
    if not payment.provider_order_id:
        if payment.provider == "stripe" and payment.status == Payment.Status.PENDING:
            provider = get_payment_provider(name=payment.provider)
            try:
                result = provider.recover_order(payment)
            except PaymentProviderError as exc:
                raise ValidationError(str(exc)) from exc
            if result is not None:
                return sync_payment_from_provider(payment=payment, result=result, request=request)
        return payment
    provider = get_payment_provider(name=payment.provider)
    try:
        result = provider.get_order(payment.provider_order_id)
    except PaymentProviderError as exc:
        raise ValidationError(str(exc)) from exc
    return sync_payment_from_provider(payment=payment, result=result, request=request)
