from django.db import migrations


LEGACY_PROVIDERS = ("mercado_pago", "mercadopago", "mock")


def retire_legacy_market_billing(apps, schema_editor):
    """Disable withdrawn providers without deleting payment history."""
    Market = apps.get_model("platform_settings", "Market")
    Market.objects.using(schema_editor.connection.alias).filter(
        payment_provider__in=LEGACY_PROVIDERS
    ).update(payment_provider="disabled", payment_methods=[])


class Migration(migrations.Migration):
    dependencies = [
        ("platform_settings", "0005_listing_media_limits"),
    ]

    operations = [
        migrations.RunPython(retire_legacy_market_billing, migrations.RunPython.noop),
    ]
