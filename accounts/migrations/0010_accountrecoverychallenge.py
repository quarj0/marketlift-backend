"""Short-lived, single-use owner account recovery proofs."""
import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0009_accountdeletionrequest")]

    operations = [
        migrations.CreateModel(
            name="AccountRecoveryChallenge",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("code_digest", models.CharField(max_length=64)),
                ("expires_at", models.DateTimeField(db_index=True)),
                ("consumed_at", models.DateTimeField(blank=True, null=True)),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="account_recovery_challenges", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ("-created_at",)},
        ),
        migrations.AddIndex(
            model_name="accountrecoverychallenge",
            index=models.Index(fields=["user", "consumed_at", "-created_at"], name="acct_recovery_user_idx"),
        ),
        migrations.AlterModelOptions(
            name="accountdeletionrequest",
            options={
                "ordering": ("requested_at",),
                "verbose_name": "personal-data erasure request",
                "verbose_name_plural": "personal-data erasure requests",
            },
        ),
    ]
