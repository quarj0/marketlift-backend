"""Posting through login, CSRF, uploads and the real GraphQL mutation."""

import io
import tempfile

from PIL import Image, ImageDraw
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from accounts.models import User
from categories.models import Category
from listings.models import Listing
from marketlift.location.contracts import LocationCandidate
from marketlift.location.tokens import encode_location_token
from sellers.models import SellerProfile
from subscriptions.models import SellerPlan, SellerSubscription
from uploads.models import UploadAsset
from uploads.services import complete_upload, prepare_upload, store_proxy_upload
from uploads.tests import LOCAL_UPLOAD_SETTINGS


@override_settings(
    ALLOWED_HOSTS=["testserver"],
    MARKETLIFT_IDENTITY_VERIFICATION_ENABLED=False,
    **LOCAL_UPLOAD_SETTINGS,
)
class ListingPostingFlowTests(TestCase):
    def setUp(self):
        directory = self.enterContext(
            tempfile.TemporaryDirectory(prefix="marketlift-posting-")
        )
        self.enterContext(override_settings(MARKETLIFT_LOCAL_UPLOAD_ROOT=directory))
        call_command("seed_marketplace_domain", verbosity=0)
        self.user = User.objects.create_user(
            email="posting-flow@example.invalid",
            password="PostingFixture-2026",
            full_name="Posting Test Seller",
            email_verified_at=timezone.now(),
        )
        self.seller = SellerProfile.objects.create(
            user=self.user, country_code="BR", display_name="Posting Test Seller"
        )
        self.service = Category.objects.create(
            slug="posting-test-service",
            name="Test service",
            parent=Category.objects.get(slug="services"),
            pricing_mode="optional",
            condition_enabled=False,
            condition_required=False,
        )
        self.goods = Category.objects.create(
            slug="posting-test-goods",
            name="Test goods",
            condition_enabled=False,
            condition_required=False,
        )
        self.http = Client(enforce_csrf_checks=True)
        csrf = self.http.get("/api/v1/auth/csrf/").json()["csrfToken"]
        login = self.http.post(
            "/api/v1/auth/login/",
            {"email": self.user.email, "password": "PostingFixture-2026"},
            content_type="application/json",
            HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(login.status_code, 200)
        self.csrf = self.http.get("/api/v1/auth/csrf/").json()["csrfToken"]
        self.location = encode_location_token(
            LocationCandidate(
                latitude=-23.55,
                longitude=-46.63,
                label="São Paulo",
                country_code="BR",
                state="São Paulo",
                state_code="SP",
                city="São Paulo",
                district="Centro",
                provider="test",
            )
        )

    def post_response(self, category, photos, *, attributes=None, condition=""):
        return self.http.post(
            "/graphql/",
            {
                "query": "mutation Post($input:ListingInput!){createAndPublishListing(input:$input){id title status images}}",
                "variables": {
                    "input": {
                        "categoryId": category.slug,
                        "attributes": attributes or {},
                        "condition": condition,
                        "title": "TEST listing posting check",
                        "description": "A clearly labelled test listing used to verify complete publishing.",
                        "price": 50,
                        "countryCode": "BR",
                        "stateCode": "SP",
                        "city": "São Paulo",
                        "district": "Centro",
                        "locationToken": self.location,
                        "imageUploadIds": photos,
                    }
                },
            },
            content_type="application/json",
            HTTP_X_CSRFTOKEN=self.csrf,
        )

    def post(self, category, photos, *, attributes=None, condition=""):
        result = self.post_response(
            category, photos, attributes=attributes, condition=condition,
        )
        self.assertEqual(result.status_code, 200)
        self.assertNotIn("errors", result.json(), result.json())
        value = result.json()["data"]["createAndPublishListing"]
        self.assertEqual(value["status"], "published")
        self.assertEqual(Listing.objects.get(pk=value["id"]).seller_id, self.seller.pk)
        return value

    def test_service_can_be_published_with_real_csrf_and_removed_by_its_seller(self):
        value = self.post(self.service, [])
        result = self.http.post(
            "/graphql/",
            {
                "query": "mutation Delete($id:ID!){deleteMyListing(listingId:$id)}",
                "variables": {"id": value["id"]},
            },
            content_type="application/json",
            HTTP_X_CSRFTOKEN=self.csrf,
        )
        self.assertNotIn("errors", result.json(), result.json())
        self.assertTrue(result.json()["data"]["deleteMyListing"])
        self.assertIsNotNone(Listing.objects.get(pk=value["id"]).seller_deleted_at)

    def test_deleted_listings_release_active_slots_for_repeated_posting(self):
        # These are real published rows, retained for audit after seller deletion.
        for _ in range(15):
            published = self.post(self.service, [])
            deleted = self.http.post(
                "/graphql/",
                {
                    "query": "mutation Delete($id:ID!){deleteMyListing(listingId:$id)}",
                    "variables": {"id": published["id"]},
                },
                content_type="application/json",
                HTTP_X_CSRFTOKEN=self.csrf,
            )
            self.assertNotIn("errors", deleted.json(), deleted.json())
            self.assertTrue(deleted.json()["data"]["deleteMyListing"])
        self.assertEqual(
            self.seller.listings.filter(seller_deleted_at__isnull=False).count(), 15
        )
        self.assertFalse(
            self.seller.listings.filter(seller_deleted_at__isnull=True).exists()
        )
        first = self.post(self.service, [])
        second = self.post(self.service, [])
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(
            self.seller.listings.filter(
                status=Listing.Status.PUBLISHED, seller_deleted_at__isnull=True
            ).count(), 2
        )

    def test_each_plan_enforces_exact_publication_boundary_and_releases_deleted_slot(self):
        for code, limit in (("free", 15), ("basic", 50), ("pro", 200), ("business", 600)):
            with self.subTest(plan=code):
                if code != "free":
                    SellerSubscription.objects.update_or_create(
                        seller=self.seller,
                        status=SellerSubscription.Status.ACTIVE,
                        defaults={"plan": SellerPlan.objects.get(code=code)},
                    )
                # Existing active inventory; reserve the final slot for the real
                # posting mutation and test that overflow rolls back cleanly.
                already_active = self.seller.listings.filter(
                    seller_deleted_at__isnull=True,
                    status=Listing.Status.PUBLISHED,
                ).count()
                Listing.objects.bulk_create([
                    Listing(
                        seller=self.seller,
                        category=self.service,
                        title=f"{code} quota fixture {i}",
                        slug=f"{code}-quota-fixture-{i}",
                        description="Existing active quota fixture",
                        status=Listing.Status.PUBLISHED,
                    )
                    for i in range(limit - 1 - already_active)
                ])
                last = self.post(self.service, [])
                before = self.seller.listings.count()
                denied = self.post_response(self.service, [])
                self.assertEqual(denied.status_code, 200)
                self.assertIn("errors", denied.json())
                # Validation errors must refer to the authoritative current plan.
                self.assertIn(f"allows {limit} active listings", str(denied.json()))
                self.assertEqual(self.seller.listings.count(), before)

                deleted = self.http.post(
                    "/graphql/",
                    {"query": "mutation Delete($id:ID!){deleteMyListing(listingId:$id)}",
                     "variables": {"id": last["id"]}},
                    content_type="application/json",
                    HTTP_X_CSRFTOKEN=self.csrf,
                )
                self.assertNotIn("errors", deleted.json(), deleted.json())
                self.assertTrue(deleted.json()["data"]["deleteMyListing"])
                replacement = self.post(self.service, [])
                self.assertNotEqual(replacement["id"], last["id"])
                self.assertEqual(
                    self.seller.listings.filter(
                        seller_deleted_at__isnull=True,
                        status=Listing.Status.PUBLISHED,
                    ).count(),
                    limit,
                )

    def test_dashboard_usage_matches_publish_quota_statuses(self):
        first = self.post(self.service, [])
        second = self.post(self.service, [])
        third = self.post(self.service, [])
        Listing.objects.filter(pk=first["id"]).update(status=Listing.Status.PAUSED)
        Listing.objects.filter(pk=second["id"]).update(status=Listing.Status.UNDER_REVIEW)
        Listing.objects.filter(pk=third["id"]).update(
            status=Listing.Status.UNDER_REVIEW, seller_deleted_at=timezone.now()
        )
        result = self.http.post(
            "/graphql/",
            {"query": "query { mySellingDashboard { active plan { used limit } } }"},
            content_type="application/json",
            HTTP_X_CSRFTOKEN=self.csrf,
        )
        self.assertNotIn("errors", result.json(), result.json())
        self.assertEqual(
            result.json()["data"]["mySellingDashboard"]["plan"],
            {"used": 1, "limit": 15},
        )

    def test_goods_can_be_published_after_three_real_image_uploads_are_completed(self):
        photos = []
        for color, seed in (("red", 1), ("green", 2), ("blue", 3)):
            stream = io.BytesIO()
            image = Image.new("RGB", (640, 480))
            draw = ImageDraw.Draw(image)
            value = seed * 9013
            for y in range(8):
                for x in range(9):
                    value = (value * 1664525 + 1013904223) & 0xFFFFFFFF
                    level = value % 256
                    draw.rectangle(
                        (x * 72, y * 60, x * 72 + 71, y * 60 + 59),
                        fill=(level, level, level),
                    )
            image.save(stream, format="JPEG")
            payload = stream.getvalue()
            asset, _ = prepare_upload(
                user=self.user,
                purpose=UploadAsset.Purpose.LISTING_IMAGE,
                original_name=f"{color}.jpg",
                mime_type="image/jpeg",
                size=len(payload),
            )
            store_proxy_upload(
                asset=asset,
                user=self.user,
                stream=io.BytesIO(payload),
                content_type="image/jpeg",
                content_length=len(payload),
            )
            complete_upload(asset=asset, user=self.user)
            photos.append(str(asset.pk))
        value = self.post(self.goods, photos)
        self.assertEqual(len(value["images"]), 3)
        self.assertEqual(
            UploadAsset.objects.filter(pk__in=photos, status="attached").count(), 3
        )

    def test_flash_drive_can_publish_with_one_real_photo_and_its_own_specs(self):
        from io import StringIO

        call_command("install_posting_catalog", stdout=StringIO())
        flash = Category.objects.get(slug="flash-drives")
        stream = io.BytesIO()
        Image.new("RGB", (640, 480), "red").save(stream, format="JPEG")
        payload = stream.getvalue()
        prepared = self.http.post(
            "/api/v1/uploads/prepare/",
            {
                "purpose": "listing_image",
                "name": "pendrive.jpg",
                "mimeType": "image/jpeg",
                "size": len(payload),
            },
            content_type="application/json",
            HTTP_X_CSRFTOKEN=self.csrf,
        )
        self.assertEqual(prepared.status_code, 201)
        asset_id = prepared.json()["upload"]["id"]
        uploaded = self.http.put(
            f"/api/v1/uploads/{asset_id}/content/",
            payload,
            content_type="image/jpeg",
            HTTP_X_CSRFTOKEN=self.csrf,
        )
        self.assertEqual(uploaded.status_code, 204)
        completed = self.http.post(
            f"/api/v1/uploads/{asset_id}/complete/",
            {},
            content_type="application/json",
            HTTP_X_CSRFTOKEN=self.csrf,
        )
        self.assertEqual(completed.status_code, 200)
        result = self.post(
            flash,
            [asset_id],
            attributes={"capacity_gb": "64", "interface": "USB-C"},
            condition="Brand New",
        )
        self.assertEqual(len(result["images"]), 1)
        self.assertEqual(UploadAsset.objects.get(pk=asset_id).status, "attached")
