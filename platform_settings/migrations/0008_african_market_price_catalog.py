"""Populate missing seller-plan and promotion prices for African markets.

Market enablement, provider configuration and existing prices are intentionally
unchanged. Future seed_marketplace_domain runs can be followed by the idempotent
seed_market_prices command if plan/product rows did not exist at migrate time.
"""

from django.db import migrations


def seed_prices(apps, schema_editor):
    from platform_settings.market_price_catalog import seed_missing_market_prices

    seed_missing_market_prices(
        Market=apps.get_model("platform_settings", "Market"),
        SellerPlan=apps.get_model("subscriptions", "SellerPlan"),
        PromotionProduct=apps.get_model("promotions", "PromotionProduct"),
        SellerPlanMarketPrice=apps.get_model("platform_settings", "SellerPlanMarketPrice"),
        PromotionProductMarketPrice=apps.get_model("platform_settings", "PromotionProductMarketPrice"),
        using=schema_editor.connection.alias,
    )


class Migration(migrations.Migration):
    dependencies = [
        ("platform_settings", "0007_staging_brazil_billing_catalog"),
        ("subscriptions", "0004_sellerplan_stripe_product_id_and_more"),
        ("promotions", "0002_expiry_notification"),
    ]

    operations = [
        migrations.RunPython(seed_prices, migrations.RunPython.noop),
    ]
