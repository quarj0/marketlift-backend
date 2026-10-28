from django.db import migrations, models

class Migration(migrations.Migration):
    dependencies = [("payments", "0007_payment_auto_renew_consented_at")]
    operations = [
        migrations.AlterField(
            model_name="commercepayment",
            name="method",
            field=models.CharField(
                max_length=12,
                choices=[
                    ("pix", "Pix"), ("card", "Card"),
                    ("mobile_money", "Mobile Money")
                ],
            ),
        ),
        migrations.AlterField(
            model_name="sellerpaymentaccount",
            name="payout_method",
            field=models.CharField(
                max_length=20,
                blank=True,
                choices=[
                    ("pix", "Pix"), ("bank_account", "Bank account"),
                    ("mobile_money", "Mobile Money")
                ],
            ),
        ),
    ]
