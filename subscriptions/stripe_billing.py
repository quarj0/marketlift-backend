"""Recurring Stripe billing lifecycle. Provider snapshots, not redirects, grant access."""
import hashlib
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from audit.services import record_audit_event
from commerce.models import ProviderWebhookEvent
from marketlift.markets.pricing import seller_plan_price
from payments.models import Payment
from payments.providers.stripe import StripeBillingProvider
from .models import SellerBillingAccount, SellerPlan, SellerSubscription


def object_id(value):
    return value.get("id", "") if isinstance(value, dict) else str(value or "")


def timestamp(value):
    return datetime.fromtimestamp(int(value), tz=dt_timezone.utc) if value else None


def latest_stripe_subscription(seller):
    return seller.subscriptions.exclude(provider_subscription_id__isnull=True).exclude(provider_subscription_id="").exclude(provider_status__in=["canceled", "incomplete_expired"]).first()


@transaction.atomic
def sync_subscription(subscription_id, *, provider=None, invoice_id=None):
    provider = provider or StripeBillingProvider()
    remote = provider.call(provider.client.v1.subscriptions.retrieve, subscription_id, {"expand": ["latest_invoice", "items.data.price"]}, operation="subscriptions.retrieve")
    initial_id = (remote.get("metadata") or {}).get("marketlift_billing_payment_id")
    initial = Payment.objects.select_related("seller", "seller_plan", "user").filter(pk=initial_id, provider="stripe", purpose="subscription").first() if initial_id else None
    if initial is None:
        return None
    seller = initial.seller
    type(seller).objects.select_for_update().get(pk=seller.pk)
    initial.refresh_from_db()
    account = SellerBillingAccount.objects.filter(seller=seller, stripe_customer_id=object_id(remote.get("customer"))).first()
    if not account:
        raise ValidationError("Stripe billing customer does not match this seller.")
    local = SellerSubscription.objects.select_for_update().filter(provider_subscription_id=subscription_id, seller=seller).first()
    status = remote.get("status")
    if status in {"canceled", "incomplete_expired", "unpaid", "paused"}:
        if local:
            local.status = SellerSubscription.Status.CANCELLED
            local.provider_status = status
            local.cancelled_at = timezone.now()
            local.save()
        return local
    invoice = remote.get("latest_invoice") or {}
    if not isinstance(invoice, dict):
        invoice = provider.call(provider.client.v1.invoices.retrieve, invoice, operation="invoices.retrieve")
    if invoice_id and invoice_id != invoice.get("id"):
        # Preserve history for late invoice events without granting stale access.
        historic = provider.call(provider.client.v1.invoices.retrieve, invoice_id, operation="invoices.retrieve")
        if historic.get("status") == "paid" and local:
            _record_invoice(initial, local, historic)
    if invoice.get("status") != "paid":
        if local:
            local.provider_status = status or ""
            local.cancel_at_period_end = bool(remote.get("cancel_at_period_end"))
            if status in {"past_due", "incomplete"}:
                local.status = SellerSubscription.Status.PAST_DUE
            local.save()
        return local
    items = ((remote.get("items") or {}).get("data") or [])
    if len(items) != 1:
        raise ValidationError("Unsupported Stripe subscription items.")
    item = items[0]
    price = item.get("price") or {}
    meta = price.get("metadata") or {}
    plan = SellerPlan.objects.filter(code=meta.get("marketlift_plan")).first()
    if not plan or meta.get("marketlift_country") != initial.country_code:
        raise ValidationError("Stripe plan does not match the seller's billing market.")
    cycle = meta.get("marketlift_cycle")
    if cycle not in SellerSubscription.BillingCycle.values:
        raise ValidationError("Unsupported subscription billing interval.")
    if str(price.get("currency", "")).upper() != initial.currency:
        raise ValidationError("Stripe subscription currency mismatch.")
    start = timestamp(item.get("current_period_start") or remote.get("current_period_start"))
    end = timestamp(item.get("current_period_end") or remote.get("current_period_end"))
    if not start or not end or end <= start:
        raise ValidationError("Stripe subscription has no valid paid period.")
    if local is None:
        # Only confirmed, paid provider invoices activate a plan.
        seller.subscriptions.filter(status=SellerSubscription.Status.ACTIVE).update(status=SellerSubscription.Status.CANCELLED, cancelled_at=timezone.now())
        local = SellerSubscription.objects.create(seller=seller, plan=plan, provider_subscription_id=subscription_id, current_period_start=start, current_period_end=end, billing_cycle=cycle, promotion_credits_remaining=plan.promotion_credits)
        record_audit_event(actor=None, action="subscription.activated", target=local, target_type="subscription", target_label=f"{seller} · {plan.name}")
    elif local.plan_id != plan.pk:
        local.promotion_credits_remaining = plan.promotion_credits
        local.promotion_credits_next_at = None
    local.plan = plan
    local.billing_cycle = cycle
    local.status = SellerSubscription.Status.ACTIVE if end > timezone.now() else SellerSubscription.Status.EXPIRED
    local.provider_status = status or ""
    local.current_period_start = start
    local.current_period_end = end
    local.cancel_at_period_end = bool(remote.get("cancel_at_period_end"))
    local.save()
    _record_invoice(initial, local, invoice)
    return local


def _record_invoice(initial, local, invoice):
    if str(invoice.get("currency", "")).upper() != initial.currency:
        raise ValidationError("Stripe invoice currency mismatch.")
    if not invoice.get("id"):
        raise ValidationError("Stripe invoice has no identifier.")
    # Initial checkout and renewals use the same payment history, once per invoice.
    payment = Payment.objects.select_for_update().filter(provider="stripe", provider_payment_id=invoice["id"]).first()
    if payment is None and not initial.subscription_id:
        payment = Payment.objects.select_for_update().get(pk=initial.pk)
    if payment is None:
        payment = Payment(user=initial.user, seller=initial.seller, purpose="subscription", method="card", reference=f"ML-{invoice['id']}"[:64], idempotency_key=f"stripe-invoice:{invoice['id']}"[:80], provider="stripe", country_code=initial.country_code, currency=initial.currency)
    payment.subscription = local
    payment.seller_plan = local.plan
    payment.billing_cycle = local.billing_cycle
    payment.amount = Decimal(invoice.get("amount_paid", 0)) / 100
    payment.status = Payment.Status.PAID
    payment.provider_status = "paid"
    payment.provider_payment_id = invoice["id"]
    payment.paid_at = timestamp((invoice.get("status_transitions") or {}).get("paid_at")) or timezone.now()
    payment.checkout_data = {**(payment.checkout_data or {}), "stripe_subscription_id": local.provider_subscription_id, "invoice_url": invoice.get("hosted_invoice_url") or "", "invoice_pdf": invoice.get("invoice_pdf") or ""}
    payment.save()


def change_cancellation(*, seller, cancel):
    local = latest_stripe_subscription(seller)
    if not local:
        raise ValidationError("There is no Stripe subscription to manage.")
    provider = StripeBillingProvider()
    provider.call(provider.client.v1.subscriptions.update, local.provider_subscription_id, {"cancel_at_period_end": cancel}, operation="subscriptions.update")
    result = sync_subscription(local.provider_subscription_id, provider=provider)
    if result:
        record_audit_event(actor=seller.user, action="subscription.cancel_requested" if cancel else "subscription.cancel_reversed", target=result, target_type="subscription", target_label=f"{seller} · {result.plan.name}", metadata={"at_period_end": cancel})
    return result


def billing_portal(*, seller, plan_id=None, billing_cycle=None):
    account = SellerBillingAccount.objects.filter(seller=seller).first()
    if not account:
        raise ValidationError("There is no Stripe billing account to manage yet.")
    provider = StripeBillingProvider()
    base = settings.MARKETLIFT_FRONTEND_URL.rstrip("/")
    params = {"customer": account.stripe_customer_id, "return_url": f"{base}/selling/plan"}
    # Explicit configuration keeps the portal useful without a manual dashboard setup.
    products = []
    prices_by_plan = {}
    for plan in SellerPlan.objects.filter(active=True).exclude(code="free"):
        prices = []
        for cycle in SellerSubscription.BillingCycle.values:
            try:
                seller_plan_price(plan=plan, country_code=seller.country_code, billing_cycle=cycle)
            except ValidationError:
                continue
            price, product = provider.price(plan, seller.country_code, cycle)
            prices.append(price)
            prices_by_plan[(plan.code, cycle)] = price
        if prices:
            products.append({"product": product, "prices": prices})
    features = {"customer_update": {"enabled": True, "allowed_updates": ["email", "address"]}, "invoice_history": {"enabled": True}, "payment_method_update": {"enabled": True}, "subscription_cancel": {"enabled": True, "mode": "at_period_end"}}
    if products:
        features["subscription_update"] = {"enabled": True, "default_allowed_updates": ["price"], "proration_behavior": "always_invoice", "products": products}
    config = provider.call(provider.client.v1.billing_portal.configurations.create, {"business_profile": {"headline": "Manage your Marketlift seller plan"}, "features": features}, operation="billing_portal.configurations.create")
    params["configuration"] = config["id"]
    if plan_id:
        target = prices_by_plan.get((plan_id, billing_cycle))
        local = latest_stripe_subscription(seller)
        if not target or not local:
            raise ValidationError("The selected subscription change is unavailable.")
        remote = provider.call(provider.client.v1.subscriptions.retrieve, local.provider_subscription_id, operation="subscriptions.retrieve")
        item = remote["items"]["data"][0]
        params["flow_data"] = {"type": "subscription_update_confirm", "subscription_update_confirm": {"subscription": local.provider_subscription_id, "items": [{"id": item["id"], "price": target, "quantity": 1}]}, "after_completion": {"type": "redirect", "redirect": {"return_url": f"{base}/selling/plan"}}}
    session = provider.call(provider.client.v1.billing_portal.sessions.create, params, operation="billing_portal.sessions.create")
    return session["url"]


@transaction.atomic
def process_billing_event(*, event_id, event_type, data, raw):
    billing_payment_event = event_type.startswith(("checkout.session.", "payment_intent.")) and bool((data.get("metadata") or {}).get("marketlift_billing_payment_id"))
    if not billing_payment_event and not event_type.startswith(("invoice.", "customer.subscription.")):
        return False
    event, _ = ProviderWebhookEvent.objects.get_or_create(provider="stripe_billing", provider_event_id=event_id, defaults={"event_type": event_type, "payload_hash": hashlib.sha256(raw).hexdigest()})
    event = ProviderWebhookEvent.objects.select_for_update().get(pk=event.pk)
    if event.processed_at:
        return True
    if billing_payment_event:
        from payments.services import refresh_payment
        payment = Payment.objects.filter(pk=(data.get("metadata") or {}).get("marketlift_billing_payment_id"), provider="stripe").first()
        if payment:
            if event_type.startswith("checkout.session.") and not payment.provider_order_id and data.get("id"):
                payment.provider_order_id = data["id"]
                payment.save(update_fields=("provider_order_id", "updated_at"))
            payment = refresh_payment(payment=payment)
            if (
                event_type == "checkout.session.async_payment_failed"
                and data.get("id") == payment.provider_order_id
                and data.get("status") == "complete"
                and data.get("payment_status") == "unpaid"
                and payment.status == Payment.Status.PENDING
            ):
                # This signed event confirms the whole checkout failed. A
                # generic card-attempt failure can still recover inside Stripe.
                from payments.providers.base import ProviderResult
                from payments.services import sync_payment_from_provider
                sync_payment_from_provider(payment=payment, result=ProviderResult(
                    order_id=payment.provider_order_id, status="failed",
                    amount=payment.amount, currency=payment.currency,
                ))
    else:
        subscription_id = data.get("id") if event_type.startswith("customer.subscription.") else object_id(data.get("subscription") or ((data.get("parent") or {}).get("subscription_details") or {}).get("subscription"))
        if subscription_id:
            sync_subscription(subscription_id, invoice_id=data.get("id") if event_type.startswith("invoice.") else None)
    event.processed_at = timezone.now()
    event.save(update_fields=("processed_at", "updated_at"))
    return True
