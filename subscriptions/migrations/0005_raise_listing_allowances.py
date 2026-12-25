"""Increase the four standard seller allowances without rewriting other terms."""

from django.db import migrations, models
from django.utils import timezone


# Fixed history: do not import the mutable seed catalog from future releases.
ALLOWANCES = {
    "free": (5, 15),
    "basic": (25, 50),
    "pro": (100, 200),
    "business": (300, 600),
}


def raise_allowances(apps, schema_editor):
    SellerPlan = apps.get_model("subscriptions", "SellerPlan")
    AuditEvent = apps.get_model("audit", "AuditEvent")
    using = schema_editor.connection.alias

    for plan in (
        SellerPlan.objects.using(using)
        .filter(code__in=ALLOWANCES)
        .select_for_update()
        .order_by("code")
    ):
        previous_catalog_limit, new_limit = ALLOWANCES[plan.code]
        previous_limit = plan.listing_limit
        # A manually granted higher allowance must not be taken away.
        effective_limit = max(previous_limit, new_limit)
        old_features = plan.features
        features = old_features
        if isinstance(old_features, list):
            # Only replace exact quota labels, not admin-managed marketing copy.
            old_labels = {
                f"{value}{suffix} active listings"
                for value in (previous_catalog_limit, previous_limit)
                for suffix in ("", "+")
            }
            features = [
                f"{effective_limit} active listings"
                if isinstance(item, str) and item in old_labels
                else item
                for item in old_features
            ]
        if effective_limit == previous_limit and features == old_features:
            continue

        SellerPlan.objects.using(using).filter(pk=plan.pk).update(
            listing_limit=effective_limit,
            features=features,
            updated_at=timezone.now(),
        )
        AuditEvent.objects.using(using).create(
            actor_name="System",
            action="seller_plan.listing_allowance_migrated",
            target_type="seller_plan",
            target_id=str(plan.pk),
            target_label=plan.name,
            metadata={
                "code": plan.code,
                "previous_listing_limit": previous_limit,
                "listing_limit": effective_limit,
            },
        )


class Migration(migrations.Migration):
    dependencies = [
        ("audit", "0001_initial"),
        ("subscriptions", "0004_sellerplan_stripe_product_id_and_more"),
    ]

    operations = [
        migrations.AlterField(
            model_name="sellerplan",
            name="listing_limit",
            field=models.PositiveIntegerField(default=15),
        ),
        # Published allowances are never reduced on schema rollback.
        # Existing listings and seller-subscription records remain intact.
        migrations.RunPython(raise_allowances, migrations.RunPython.noop),
    ]
