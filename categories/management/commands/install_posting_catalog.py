"""Install the versioned posting catalog once, under the release migration lock."""

import json
from decimal import Decimal
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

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
        data = json.loads(
            (
                Path(__file__).resolve().parents[2] / "data" / "posting_catalog_v5.json"
            ).read_text()
        )
        if PostingCatalogRelease.objects.filter(version=data["version"]).exists():
            self.stdout.write(
                "Posting catalog v5 is already installed; admin changes preserved."
            )
            return
        # Serialize manual invocations as well as web release startup.
        release, created = PostingCatalogRelease.objects.get_or_create(
            version=data["version"]
        )
        if not created:
            return
        legacy_keys = {}
        directory = Path(__file__).resolve().parents[2] / "data"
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
        categories = {}
        pending = list(data["categories"])
        while pending:
            progressed = False
            for spec in list(pending):
                parent_slug = spec.get("parent")
                if parent_slug and parent_slug not in categories:
                    continue
                condition = spec.get("conditions", ["Brand New", "Used"])
                values = dict(
                    name=spec["name"],
                    parent=categories.get(parent_slug),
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
                category, _ = Category.objects.get_or_create(
                    slug=spec["slug"], defaults=values
                )
                for key, value in values.items():
                    setattr(category, key, value)
                category.schema_version += 1
                category.save()
                categories[category.slug] = category
                pending.remove(spec)
                progressed = True
            if not progressed:
                raise CommandError(
                    "Posting catalog contains missing or circular parents."
                )
        # Keep historical listings, attributes and images intact. Superseded root
        # rows remain in the database but no longer clutter category discovery.
        legacy_parents = {
            "home": "home-furniture-appliances",
            "business": "business-industry",
            "land": "property",
            "properties": "property",
            "agriculture": "food-agriculture-farming",
        }
        for category in Category.objects.filter(slug__in=legacy_parents):
            if category.listings.exists():
                # A used legacy category remains usable for editing historical
                # ads. Move it into the right section without moving listings
                # or changing their category/attribute snapshots.
                category.parent = categories[legacy_parents[category.slug]]
                category.minimum_images = category.parent.minimum_images
                category.search_keywords = [category.name]
                category.save(
                    update_fields=["parent", "minimum_images", "search_keywords"]
                )
            else:
                category.active = False
                category.save(update_fields=["active"])
        for spec in data["categories"]:
            category = categories[spec["slug"]]
            specs = spec.get("fields", [])
            # Retire generic fields without deleting historical attribute FKs.
            # Catalog-managed/dynamic catalogs on retained keys stay intact.
            category.fields.filter(
                key__in=legacy_keys.get(category.slug, set())
            ).exclude(key__in=[f["key"] for f in specs]).update(active=False)
            fields = {}
            for index, item in enumerate(specs):
                values = dict(
                    label=item["label"],
                    field_type=item["type"],
                    required=item.get("required", False),
                    active=True,
                    filterable=item.get("filterable", True),
                    allow_custom_value=item.get("allow_custom", False),
                    placeholder=item.get("placeholder", ""),
                    help_text=item.get("help_text", ""),
                    unit=item.get("unit", ""),
                    ui_group=item.get("ui_group", ""),
                    min_value=Decimal(str(item["min"])) if "min" in item else None,
                    max_value=Decimal(str(item["max"])) if "max" in item else None,
                    sort_order=index,
                )
                field, created = CategoryField.objects.get_or_create(
                    category=category, key=item["key"], defaults=values
                )
                dynamic = field.lazy_options or field.depends_on_id is not None
                if not dynamic:
                    for key, value in values.items():
                        setattr(field, key, value)
                else:
                    field.active = True
                field.save()
                fields[field.key] = field
                if not dynamic:
                    for i, option in enumerate(item.get("options", [])):
                        CategoryFieldOption.objects.update_or_create(
                            field=field,
                            value=str(option["value"]),
                            defaults={
                                "label": option["label"],
                                "active": True,
                                "sort_order": i,
                            },
                        )
            for item in specs:
                if item.get("depends_on") and not fields[item["key"]].depends_on_id:
                    fields[item["key"]].depends_on = fields[item["depends_on"]]
                    fields[item["key"]].save(update_fields=["depends_on"])
        self.stdout.write(
            self.style.SUCCESS(
                f"Installed posting catalog v5: {len(categories)} categories."
            )
        )
        if options["dry_run"]:
            transaction.set_rollback(True)
            self.stdout.write("Dry run: changes rolled back.")
