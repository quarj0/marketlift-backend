import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("notifications", "0004_webpushdelivery_enqueued_at"),
        ("listings", "0012_listing_video_upload"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="MarketingCampaign",
            fields=[
                ("id", models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("subject", models.CharField(max_length=160)),
                ("body", models.TextField()),
                ("status", models.CharField(max_length=16, choices=[
                    ("draft", "Draft"), ("queued", "Queued"),
                    ("dispatching", "Dispatching"), ("dispatched", "Queued for email delivery"),
                    ("cancelled", "Cancelled")], default="draft", db_index=True)),
                ("queued_at", models.DateTimeField(null=True, blank=True)),
                ("dispatched_at", models.DateTimeField(null=True, blank=True)),
                ("audience_cursor", models.UUIDField(null=True, blank=True)),
                ("created_by", models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="marketing_campaigns", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ("-created_at",)},
        ),
        migrations.CreateModel(
            name="MarketingCampaignRecipient",
            fields=[
                ("id", models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("campaign", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="recipients", to="notifications.marketingcampaign")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="marketing_deliveries", to=settings.AUTH_USER_MODEL)),
                ("notification", models.OneToOneField(null=True, blank=True, on_delete=django.db.models.deletion.SET_NULL, related_name="marketing_campaign_recipient", to="notifications.notification")),
            ],
        ),
        migrations.CreateModel(
            name="RecommendationHistory",
            fields=[
                ("id", models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="recommendation_history", to=settings.AUTH_USER_MODEL)),
                ("listing", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="recommendation_history", to="listings.listing")),
            ],
        ),
        migrations.AddConstraint(
            model_name="marketingcampaignrecipient",
            constraint=models.UniqueConstraint(fields=("campaign", "user"), name="notif_unique_campaign_recipient"),
        ),
        migrations.AddConstraint(
            model_name="recommendationhistory",
            constraint=models.UniqueConstraint(fields=("user", "listing"), name="notif_unique_recommendation"),
        ),
    ]
