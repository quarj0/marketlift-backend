from django.db import migrations


def stripe_billing(apps, schema_editor):
    Market = apps.get_model('platform_settings', 'Market')
    # Preserve intentional disabled/mock settings. The global launch flag is unchanged.
    Market.objects.filter(code='BR', payment_provider='mercado_pago').update(payment_provider='stripe', payment_methods=['card'])


class Migration(migrations.Migration):
    dependencies = [('platform_settings', '0005_listing_media_limits')]
    operations = [migrations.RunPython(stripe_billing, migrations.RunPython.noop)]
