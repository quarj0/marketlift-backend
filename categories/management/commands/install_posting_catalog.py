"""Install the versioned posting catalog once, under the release migration lock."""

import json
import time
from decimal import Decimal
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from categories.models import (
    Category,
    CategoryField,
    CategoryFieldOption,
    PostingCatalogRelease,
)


class Command(BaseCommand):
    help = "Install the complete posting hierarchy, item fields, search aliases and photo policies once."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")

    @transaction.atomic
    def handle(self, *args, **options):
        directory = Path(__file__).resolve().parents[2] / "data"
        data = json.loads((directory / "posting_catalog_v5.json").read_text())
        if PostingCatalogRelease.objects.filter(version=data["version"]).exists():
            self.stdout.write(
                "Posting catalog v5 is already installed; admin changes preserved."
            )
            return
        # The unique release row serializes manual invocations as well as web
        # startup. It commits only after the whole catalog has been installed.
        _, created = PostingCatalogRelease.objects.get_or_create(
            version=data["version"]
        )
        if not created:
            return
        started = time.monotonic()
        self.stdout.write("Installing posting catalog v5 using bulk database writes...")
        now = timezone.now()
        legacy_keys = {}
        for filename, group in [
            ("taxonomy_v2.json", "categories"),
            ("category_config.json", None),
        ]:
            bundled = json.loads((directory / filename).read_text())
            for row in bundled[group] if group else bundled:
                legacy_keys.setdefault(row.get("slug", row.get("id")), set()).update(
                    f.get("key", f.get("id")) for f in row.get("fields", [])
                )
        for slug, specs in json.loads((directory / "form_schema_v3.json").read_text())[
            "category_fields"
        ].items():
            legacy_keys.setdefault(slug, set()).update(f["key"] for f in specs)

        # Preload each model once. Per-option update_or_create causes thousands
        # of network round trips to a remote database and delays web startup.
        existing_categories = {row.slug: row for row in Category.objects.all()}
        categories = {}
        new_categories = []
        updated_categories = []
        pending = list(data["categories"])
        category_columns = []
        while pending:
            progressed = False
            for spec in list(pending):
                parent_slug = spec.get("parent")
                if parent_slug and parent_slug not in categories:
                    continue
                condition = spec.get("conditions", ["Brand New", "Used"])
                values = dict(
                    name=spec["name"],
                    parent_id=categories[parent_slug].pk if parent_slug else None,
                    icon=spec.get("icon", "Tag"),
                    active=True,
                    sort_order=spec.get("sort", 0),
                    minimum_images=spec["minimum_images"],
                    search_keywords=spec.get("search_keywords", []),
                    pricing_mode=spec.get("pricing_mode", "required"),
                    condition_enabled=bool(condition),
                    condition_required=bool(condition),
                    condition_options=condition,
                )
                category = existing_categories.get(spec["slug"])
                if category is None:
                    category = Category(slug=spec["slug"], **values)
                    new_categories.append(category)
                else:
                    for key, value in values.items():
                        setattr(category, key, value)
                    updated_categories.append(category)
                category.schema_version += 1
                category.updated_at = now
                category_columns = list(values) + ["schema_version", "updated_at"]
                categories[category.slug] = category
                pending.remove(spec)
                progressed = True
            if not progressed:
                raise CommandError(
                    "Posting catalog contains missing or circular parents."
                )
        Category.objects.bulk_create(new_categories, batch_size=500)
        Category.objects.bulk_update(
            updated_categories, category_columns, batch_size=500
        )
        self.stdout.write(f"Posting catalog: {len(categories)} categories prepared.")

        # Preserve historical listings and their snapshots. Used legacy roots
        # remain usable under the corresponding section; unused roots disappear.
        legacy_parents = {
            "home": "home-furniture-appliances",
            "business": "business-industry",
            "land": "property",
            "properties": "property",
            "agriculture": "food-agriculture-farming",
        }
        used_legacy_ids = set(
            Category.objects.filter(slug__in=legacy_parents, listings__isnull=False)
            .values_list("pk", flat=True)
            .distinct()
        )
        legacy_updates = []
        for slug, parent_slug in legacy_parents.items():
            category = existing_categories.get(slug)
            if category is None:
                continue
            if category.pk in used_legacy_ids:
                parent = categories[parent_slug]
                category.parent_id = parent.pk
                category.minimum_images = parent.minimum_images
                category.search_keywords = [category.name]
            else:
                category.active = False
            category.updated_at = now
            legacy_updates.append(category)
        Category.objects.bulk_update(
            legacy_updates,
            ["parent", "minimum_images", "search_keywords", "active", "updated_at"],
            batch_size=500,
        )

        category_ids = [category.pk for category in categories.values()]
        existing_fields = {
            (row.category_id, row.key): row
            for row in CategoryField.objects.filter(category_id__in=category_ids)
        }
        desired_keys = {
            categories[spec["slug"]].pk: {
                field["key"] for field in spec.get("fields", [])
            }
            for spec in data["categories"]
        }
        categories_by_id = {row.pk: row for row in categories.values()}
        field_updates = {}
        for (category_id, key), field in existing_fields.items():
            if (
                key in legacy_keys.get(categories_by_id[category_id].slug, set())
                and key not in desired_keys[category_id]
            ):
                field.active = False
                field.updated_at = now
                field_updates[field.pk] = field

        new_fields = []
        all_fields = {}
        option_specs = []
        field_columns = []
        for spec in data["categories"]:
            category = categories[spec["slug"]]
            for index, item in enumerate(spec.get("fields", [])):
                values = dict(
                    label=item["label"],
                    field_type=item["type"],
                    required=item.get("required", False),
                    active=True,
                    filterable=item.get("filterable", True),
                    allow_custom_value=item.get("allow_custom", False),
                    lazy_options=bool(item.get("lazy", False)),
                    placeholder=item.get("placeholder", ""),
                    help_text=item.get("help_text", ""),
                    unit=item.get("unit", ""),
                    ui_group=item.get("ui_group", ""),
                    min_value=Decimal(str(item["min"])) if "min" in item else None,
                    max_value=Decimal(str(item["max"])) if "max" in item else None,
                    sort_order=index,
                )
                field = existing_fields.get((category.pk, item["key"]))
                dynamic = field is not None and (
                    field.lazy_options or field.depends_on_id is not None
                )
                if field is None:
                    field = CategoryField(
                        category_id=category.pk, key=item["key"], **values
                    )
                    new_fields.append(field)
                else:
                    if not dynamic:
                        for key, value in values.items():
                            setattr(field, key, value)
                    else:
                        field.active = True
                    field_updates[field.pk] = field
                field.updated_at = now
                all_fields[(category.pk, field.key)] = field
                field_columns = list(values) + ["depends_on", "updated_at"]
                if not dynamic:
                    option_specs.append((field, item.get("options", [])))
            for item in spec.get("fields", []):
                field = all_fields[(category.pk, item["key"])]
                if item.get("depends_on") and not field.depends_on_id:
                    field.depends_on_id = all_fields[
                        (category.pk, item["depends_on"])
                    ].pk
        CategoryField.objects.bulk_create(new_fields, batch_size=500)
        CategoryField.objects.bulk_update(
            list(field_updates.values()), field_columns, batch_size=500
        )
        self.stdout.write(
            f"Posting catalog: {len(all_fields)} field definitions prepared."
        )

        existing_options = {
            (row.field_id, row.value): row
            for row in CategoryFieldOption.objects.filter(
                field_id__in=[field.pk for field, _ in option_specs]
            )
        }
        new_options = []
        updated_options = []
        for field, options_for_field in option_specs:
            for index, spec in enumerate(options_for_field):
                value = str(spec["value"])
                option = existing_options.get((field.pk, value))
                if option is None:
                    option = CategoryFieldOption(field_id=field.pk, value=value)
                    new_options.append(option)
                else:
                    updated_options.append(option)
                option.label = spec["label"]
                option.active = True
                option.sort_order = index
                option.updated_at = now
        CategoryFieldOption.objects.bulk_create(new_options, batch_size=1000)
        CategoryFieldOption.objects.bulk_update(
            updated_options,
            ["label", "active", "sort_order", "updated_at"],
            batch_size=1000,
        )
        self.stdout.write(
            self.style.SUCCESS(
                f"Installed posting catalog v5: {len(categories)} categories in {time.monotonic() - started:.1f}s."
            )
        )
        if options["dry_run"]:
            transaction.set_rollback(True)
            self.stdout.write("Dry run: changes rolled back.")
