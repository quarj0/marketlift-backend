from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("payments", "0006_stripe_commerce_provider_defaults"),
    ]

    operations = [
        migrations.AlterField(
            model_name="payment",
            name="provider",
            field=models.CharField(default="disabled", max_length=40),
        ),
        migrations.AlterField(
            model_name="payment",
            name="method",
            field=models.CharField(
                choices=[
                    ("card", "Card"),
                    ("mobile_money", "Mobile money"),
                    ("bank_transfer", "Bank transfer"),
                    ("ussd", "USSD"),
                    ("eft", "EFT"),
                ],
                max_length=16,
            ),
        ),
    ]
