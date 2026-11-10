"""One-time repair for the existing, sandbox-only Brazil dev rollout."""
from django.conf import settings
from django.db import migrations


def configure_staging_billing(apps, schema_editor):
    # Never select live billing or enable a production market as a side effect.
    if (
        getattr(settings, "MARKETLIFT_ENV", "") != "staging"
        or not getattr(settings, "MARKETLIFT_PAYMENTS_ENABLED", False)
        or not getattr(settings, "STRIPE_SECRET_KEY", "").startswith(("sk_test_", "rk_test_"))
        or not getattr(settings, "STRIPE_WEBHOOK_SECRET", "")
    ):
        return
    alias = schema_editor.connection.alias
    Market = apps.get_model("platform_settings", "Market")
    market = Market.objects.using(alias).filter(code="BR", currency="BRL", is_enabled=True).first()
    if not market:
        return
    # This is the already-authorized staging Stripe rollout. Do not alter flags,
    # other countries, custom prices, or deliberately inactive price records.
    if market.payment_provider in {"disabled", "mercado_pago", "stripe"}:
        market.payment_provider = "stripe"
        market.payment_methods = ["card"]
        market.save(using=alias, update_fields=("payment_provider", "payment_methods"))
    Plan = apps.get_model("subscriptions", "SellerPlan")
    Product = apps.get_model("promotions", "PromotionProduct")
    PlanPrice = apps.get_model("platform_settings", "SellerPlanMarketPrice")
    PromotionPrice = apps.get_model("platform_settings", "PromotionProductMarketPrice")
    for plan in Plan.objects.using(alias).filter(active=True).exclude(code="free"):
        if plan.monthly_price > 0 and plan.yearly_price > 0:
            PlanPrice.objects.using(alias).get_or_create(market_id=market.pk, plan_id=plan.pk, defaults={"monthly_price": plan.monthly_price, "yearly_price": plan.yearly_price, "active": True})
    for product in Product.objects.using(alias).filter(active=True, price__gt=0):
        PromotionPrice.objects.using(alias).get_or_create(market_id=market.pk, product_id=product.pk, defaults={"price": product.price, "active": True})


class Migration(migrations.Migration):
    dependencies = [
        ("platform_settings", "0006_brazil_stripe_billing"),
        ("subscriptions", "0004_sellerplan_stripe_product_id_and_more"),
        ("payments", "0007_payment_auto_renew_consented_at"),
    ]
    operations = [migrations.RunPython(configure_staging_billing, migrations.RunPython.noop)]
