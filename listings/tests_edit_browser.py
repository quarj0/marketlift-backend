"""Real browser -> HTTP API -> PostGIS save checks. Opt in with MARKETLIFT_RUN_BROWSER_TESTS=1."""

import json
import os
from pathlib import Path
from PIL import Image
import subprocess
import tempfile
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.conf import settings
from django.test import LiveServerTestCase, override_settings
from django.utils import timezone
from categories.models import Category, CategoryField, CategoryFieldOption
from listings.models import Listing
from listings.services import _write_attributes, validate_listing_payload
from sellers.models import SellerProfile
from platform_settings.market_catalog import ensure_market_catalog
from platform_settings.models import PlatformConfiguration


@skipUnless(
    os.environ.get("MARKETLIFT_RUN_BROWSER_TESTS") == "1",
    "Requires local Next frontend and Playwright",
)
@override_settings(
    ALLOWED_HOSTS=["127.0.0.1", "localhost", "testserver"],
    CORS_ALLOWED_ORIGINS=["http://127.0.0.1:3101"],
    CSRF_TRUSTED_ORIGINS=["http://127.0.0.1:3101"],
    MARKETLIFT_FRONTEND_URL="http://127.0.0.1:3101",
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
    MARKETLIFT_STORAGE_BACKENDS={
        "default": "uploads.storage.local.LocalStorageBackend"
    },
    MARKETLIFT_STORAGE_BUCKETS={},
    MARKETLIFT_UPLOAD_STAGING_ALIAS="default",
    MARKETLIFT_PUBLIC_STORAGE_ALIAS="default",
    MARKETLIFT_UPLOAD_PURPOSE_ALIASES={
        "listing_image": "default",
        "listing_video": "default",
    },
    MARKETLIFT_PROCESS_UPLOADS_ASYNC=False,
)
class RealListingEditBrowserTests(LiveServerTestCase):
    host = "127.0.0.1"
    port = 8123

    def test_real_edit_saves_persist_without_browser_crash(self):
        ensure_market_catalog()
        config = PlatformConfiguration.load()
        config.min_listing_images = 0
        config.seller_verification_required = False
        config.save()
        user = get_user_model().objects.create_user(
            email="real-edit@example.invalid",
            password="Browser-test-only-123",
            full_name="Browser Seller",
            country_code="BR",
            email_verified_at=timezone.now(),
        )
        seller = SellerProfile.objects.create(user=user, country_code="BR")
        other = Category.objects.create(
            slug="edit-other",
            name="Other test",
            condition_enabled=True,
            condition_options=["Brand New", "Used", "Like New"],
            minimum_images=0,
        )
        electronics = Category.objects.create(
            slug="edit-electronics", name="Electronics test", condition_enabled=False
        )
        flash = Category.objects.create(
            slug="edit-flash",
            name="Flash Drives test",
            parent=electronics,
            condition_enabled=True,
            condition_options=["Brand New", "Used", "Like New"],
            minimum_images=0,
        )
        for cat in [other, flash]:
            CategoryField.objects.create(
                category=cat, key="brand", label="Brand test", field_type="text"
            )
            CategoryField.objects.create(
                category=cat,
                key="capacity",
                label="Capacity test",
                field_type="number",
                required=True,
            )
        catalog = json.loads(
            (
                Path(__file__).resolve().parents[1]
                / "categories/data/posting_catalog_v5.json"
            ).read_text()
        )
        flash_fields = next(
            cat["fields"]
            for cat in catalog["categories"]
            if cat["slug"] == "flash-drives"
        )
        for spec in flash_fields:
            if spec["key"] == "brand":
                field = flash.fields.get(key="brand")
                field.field_type = spec["type"]
                field.allow_custom_value = spec.get("allow_custom", False)
                field.save()
            else:
                field = CategoryField.objects.create(
                    category=flash,
                    key=spec["key"],
                    label=spec["label"],
                    field_type=spec["type"],
                    required=spec.get("required", False),
                    allow_custom_value=spec.get("allow_custom", False),
                    unit=spec.get("unit", ""),
                )
            for option in spec.get("options", []):
                CategoryFieldOption.objects.create(
                    field=field, value=option["value"], label=option["label"]
                )
        item = Listing.objects.create(
            seller=seller,
            category=other,
            title="Flash drive integration",
            description="A reliable flash drive for testing genuine saved listing updates.",
            price=28,
            condition="Used",
            country_code="BR",
            state="São Paulo",
            state_code="SP",
            city="São Paulo",
            district="Centro",
            status="published",
        )
        _write_attributes(
            item,
            validate_listing_payload(
                category=other,
                price=28,
                condition="Used",
                attributes={"brand": "SanDisk", "capacity": 32},
            ),
        )
        self.client.force_login(user)
        with (
            tempfile.TemporaryDirectory(prefix="listing-edit-") as temp,
            self.settings(MARKETLIFT_LOCAL_UPLOAD_ROOT=Path(temp) / "uploads"),
        ):
            image = Path(temp) / "drive.png"
            image2 = Path(temp) / "drive-second.png"
            Image.new("RGB", (800, 600), "navy").save(image)
            Image.new("RGB", (800, 600), "green").save(image2)
            video = Path(temp) / "drive.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=blue:s=320x240:d=1",
                    "-pix_fmt",
                    "yuv420p",
                    str(video),
                ],
                check=True,
            )
            fixture = Path(temp) / "fixture.json"
            fixture.write_text(
                json.dumps(
                    {
                        "id": str(item.pk),
                        "session": self.client.cookies[
                            settings.SESSION_COOKIE_NAME
                        ].value,
                        "sessionName": settings.SESSION_COOKIE_NAME,
                        "directory": temp,
                        "image": str(image),
                        "image2": str(image2),
                        "video": str(video),
                    }
                )
            )
            result = subprocess.run(
                ["node", "scripts/verify-listing-edit.cjs", str(fixture)],
                cwd=os.environ.get(
                    "MARKETLIFT_FRONTEND_DIR",
                    str(Path(__file__).resolve().parents[2] / "marketlift"),
                ),
                capture_output=True,
                text=True,
                timeout=480,
            )
            print(result.stdout)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            item.refresh_from_db()
            self.assertEqual(item.category_id, flash.pk)
            self.assertEqual(item.title, "Flash drive all fields")
            self.assertEqual(str(item.price), "45.50")
            self.assertEqual(item.district, "Bela Vista")
            self.assertEqual(item.condition, "Brand New")
            self.assertTrue(item.negotiable)
            self.assertEqual(item.attribute_values.get(key="capacity").value, 256)
            self.assertEqual(item.media.count(), 1)
            self.assertIsNotNone(item.video_upload_id)
