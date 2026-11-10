from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from categories.models import Category, CategoryField, PostingCatalogRelease
from categories.graphql.mappers import category_to_type
from listings.services import _listing_min_images


class PostingCatalogTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        electronics = Category.objects.create(slug="electronics", name="Electronics")
        CategoryField.objects.create(
            category=electronics,
            key="screen_size",
            label="Screen size",
            field_type="number",
            required=True,
        )
        pet = Category.objects.create(slug="pet-supplies", name="Pet supplies")
        cls.retired = CategoryField.objects.create(
            category=pet, key="vaccinated", label="Vaccinated", field_type="boolean"
        )
        cls.custom = CategoryField.objects.create(
            category=pet,
            key="custom_local_detail",
            label="Custom local detail",
            field_type="text",
        )
        call_command("install_posting_catalog", stdout=StringIO())

    def test_every_leaf_has_relevant_fields_and_an_explicit_photo_policy(self):
        self.assertEqual(Category.objects.filter(active=True).count(), 146)
        for category in Category.objects.filter(active=True):
            with self.subTest(category=category.slug):
                self.assertIn(category.minimum_images, [0, 1, 2, 3])
                self.assertTrue(category.search_keywords)
                if not category.subcategories.filter(active=True).exists():
                    self.assertTrue(category.fields.filter(active=True).exists())

    def test_flash_drives_have_capacity_interface_and_no_unrelated_fields(self):
        flash = Category.objects.get(slug="flash-drives")
        self.assertEqual(flash.parent.slug, "computer-storage")
        self.assertEqual(flash.parent.parent.slug, "computers")
        fields = {field.id for field in category_to_type(flash).fields}
        self.assertTrue(
            {"capacity_gb", "interface", "brand", "read_speed", "write_speed"}.issubset(
                fields
            )
        )
        self.assertFalse({"screen_size", "voltage", "graphics_type"} & fields)
        self.assertEqual(_listing_min_images(flash), 1)

    def test_photo_counts_match_api_for_small_medium_and_large_items(self):
        for slug, count in [
            ("flash-drives", 1),
            ("phones", 2),
            ("cars", 3),
            ("houses-for-sale", 3),
            ("it-services", 0),
            ("software-it", 0),
        ]:
            category = Category.objects.get(slug=slug)
            self.assertEqual(_listing_min_images(category), count)
            self.assertEqual(category_to_type(category).minimum_images, count)

    def test_retired_fields_are_preserved_but_not_offered_to_new_sellers(self):
        self.retired.refresh_from_db()
        self.assertFalse(self.retired.active)
        pet = Category.objects.get(slug="pet-supplies")
        fields = {field.id for field in category_to_type(pet).fields}
        self.assertNotIn("vaccinated", fields)
        self.assertIn("product_type", fields)
        self.assertIn("custom_local_detail", fields)

    def test_redeploy_does_not_overwrite_admin_customization(self):
        flash = Category.objects.get(slug="flash-drives")
        flash.minimum_images = 2
        flash.save()
        call_command("install_posting_catalog", stdout=StringIO())
        flash.refresh_from_db()
        self.assertEqual(flash.minimum_images, 2)
        self.assertEqual(PostingCatalogRelease.objects.count(), 1)

    def test_graphql_returns_photo_requirements_and_aliases_at_every_level(self):
        response = self.client.post(
            "/graphql/",
            {
                "query": "{categories{id minimumImages searchKeywords subcategories{id minimumImages searchKeywords subcategories{id minimumImages searchKeywords subcategories{id minimumImages searchKeywords}}}}}"
            },
            content_type="application/json",
        )
        self.assertNotIn("errors", response.json())
        root = next(
            row
            for row in response.json()["data"]["categories"]
            if row["id"] == "electronics"
        )
        computer = next(
            row for row in root["subcategories"] if row["id"] == "computers"
        )
        storage = next(
            row for row in computer["subcategories"] if row["id"] == "computer-storage"
        )
        flash = next(
            row for row in storage["subcategories"] if row["id"] == "flash-drives"
        )
        self.assertEqual(flash["minimumImages"], 1)
        self.assertIn("pendrive", flash["searchKeywords"])

    def test_publish_validation_enforces_one_two_and_three_photos(self):
        from django.core.exceptions import ValidationError
        from accounts.models import User
        from sellers.models import SellerProfile
        from listings.models import Listing, ListingMedia
        from listings.services import validate_listing_photo_count

        user = User.objects.create_user(email="photo-policy@example.invalid")
        seller = SellerProfile.objects.create(user=user)
        for slug, minimum in [("flash-drives", 1), ("phones", 2), ("cars", 3)]:
            item = Listing.objects.create(
                seller=seller,
                category=Category.objects.get(slug=slug),
                title="Test photo requirement",
                description="A test listing.",
                city="São Paulo",
                state_code="SP",
            )
            for index in range(minimum):
                with self.assertRaises(ValidationError):
                    validate_listing_photo_count(item)
                ListingMedia.objects.create(
                    listing=item, url=f"https://example.invalid/item-{index}.jpg"
                )
            validate_listing_photo_count(item)

    def test_catalog_upgrade_keeps_existing_listings_in_their_original_category(self):
        from accounts.models import User
        from sellers.models import SellerProfile
        from listings.models import Listing

        PostingCatalogRelease.objects.all().delete()
        legacy = Category.objects.create(slug="home", name="Home")
        user = User.objects.create_user(email="legacy-posting@example.invalid")
        seller = SellerProfile.objects.create(user=user)
        listing = Listing.objects.create(
            seller=seller,
            category=legacy,
            title="Existing home listing",
            description="An existing listing.",
            city="São Paulo",
            state_code="SP",
            category_name_snapshot="Home",
        )
        call_command("install_posting_catalog", stdout=StringIO())
        listing.refresh_from_db()
        legacy.refresh_from_db()
        self.assertEqual(listing.category_id, legacy.pk)
        self.assertEqual(listing.category_name_snapshot, "Home")
        self.assertTrue(legacy.active)
        self.assertEqual(legacy.parent.slug, "home-furniture-appliances")


class PostingCatalogBulkInstallTests(TestCase):
    def test_fresh_install_has_a_bounded_remote_database_round_trip_count(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        output = StringIO()
        with CaptureQueriesContext(connection) as queries:
            call_command("install_posting_catalog", stdout=output)
        self.assertLess(
            len(queries), 60, f"Installer used {len(queries)} database round trips"
        )
        self.assertEqual(Category.objects.filter(active=True).count(), 146)
        self.assertTrue(PostingCatalogRelease.objects.filter(version=5).exists())
        self.assertIn("using bulk database writes", output.getvalue())
        self.assertIn("Installed posting catalog", output.getvalue())

    def test_failed_bulk_write_rolls_back_marker_and_data_so_startup_can_retry(self):
        from unittest.mock import patch

        with patch(
            "categories.management.commands.install_posting_catalog.CategoryFieldOption.objects.bulk_create",
            side_effect=RuntimeError("storage test failure"),
        ):
            with self.assertRaises(RuntimeError):
                call_command("install_posting_catalog", stdout=StringIO())
        self.assertFalse(PostingCatalogRelease.objects.exists())
        self.assertFalse(Category.objects.exists())
        call_command("install_posting_catalog", stdout=StringIO())
        self.assertTrue(PostingCatalogRelease.objects.filter(version=5).exists())

    def test_existing_catalog_is_batched_and_preserves_ids_and_dynamic_fields(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from categories.models import CategoryFieldOption

        call_command("install_posting_catalog", stdout=StringIO())
        before = dict(
            CategoryFieldOption.objects.filter(
                field__category__slug="flash-drives", field__key="capacity_gb"
            ).values_list("value", "pk")
        )
        make = CategoryField.objects.get(category__slug="cars", key="make")
        self.assertTrue(make.lazy_options)
        make.label = "Curated manufacturer catalog"
        make.save()
        PostingCatalogRelease.objects.all().delete()
        with CaptureQueriesContext(connection) as queries:
            call_command("install_posting_catalog", stdout=StringIO())
        self.assertLess(
            len(queries), 60, f"Upgrade used {len(queries)} database round trips"
        )
        after = dict(
            CategoryFieldOption.objects.filter(
                field__category__slug="flash-drives", field__key="capacity_gb"
            ).values_list("value", "pk")
        )
        self.assertEqual(before, after)
        make.refresh_from_db()
        self.assertEqual(make.label, "Curated manufacturer catalog")
        self.assertTrue(make.lazy_options)
