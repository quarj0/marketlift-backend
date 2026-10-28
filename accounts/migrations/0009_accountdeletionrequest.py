import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0008_accountsettings_recommendations_checked_at"),
    ]

    operations = [
        migrations.CreateModel(
            name="AccountDeletionRequest",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("status", models.CharField(
                    choices=[("requested", "Requested"), ("review_required", "Retention review required")],
                    db_index=True, default="requested", max_length=20,
                )),
                ("requested_at", models.DateTimeField()),
                ("review_after", models.DateTimeField(db_index=True)),
                ("review_started_at", models.DateTimeField(blank=True, null=True)),
                ("retention_reasons", models.JSONField(blank=True, default=list)),
                ("user", models.OneToOneField(
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="deletion_request", to=settings.AUTH_USER_MODEL,
                )),
            ],
            options={"ordering": ("requested_at",)},
        ),
    ]
