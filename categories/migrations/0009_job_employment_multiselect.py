from django.db import migrations, models
from django.db.models import F


def enable_job_employment_multiselect(apps, schema_editor):
    Category = apps.get_model("categories", "Category")
    CategoryField = apps.get_model("categories", "CategoryField")
    rows = CategoryField.objects.filter(key="employment_type").filter(
        models.Q(category__parent__slug="jobs") | models.Q(category__slug="jobs")
    )
    ids = list(rows.values_list("category_id", flat=True).distinct())
    rows.update(field_type="multiselect", allow_custom_value=False)
    if ids:
        Category.objects.filter(pk__in=ids).update(schema_version=F("schema_version") + 1)


class Migration(migrations.Migration):
    dependencies = [("categories", "0008_seed_complete_fipe_makes")]

    operations = [
        migrations.AlterField(
            model_name="categoryfield",
            name="field_type",
            field=models.CharField(
                choices=[
                    ("text", "Text"),
                    ("textarea", "Textarea"),
                    ("number", "Number"),
                    ("select", "Select"),
                    ("multiselect", "Multiple choice"),
                    ("boolean", "Boolean"),
                ],
                max_length=16,
            ),
        ),
        migrations.RunPython(enable_job_employment_multiselect, migrations.RunPython.noop),
    ]
