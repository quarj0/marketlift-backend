from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0007_googleidentity")]

    operations = [
        migrations.AddField(
            model_name="accountsettings",
            name="recommendations_checked_at",
            field=models.DateTimeField(null=True, blank=True),
        ),
    ]
