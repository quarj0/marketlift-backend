import io
import json
import struct
import uuid
from unittest.mock import patch
from PIL import Image
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from uploads.models import UploadAsset
from uploads.services import (
    can_access_upload,
    claim_upload,
    complete_upload,
    delete_unattached_uploads,
    prepare_upload,
    store_proxy_upload,
)

User = get_user_model()

LOCAL_UPLOAD_SETTINGS = {
    "MARKETLIFT_STORAGE_BACKENDS": {
        "default": "uploads.storage.local.LocalStorageBackend"
    },
    "MARKETLIFT_UPLOAD_STAGING_ALIAS": "default",
    "MARKETLIFT_UPLOAD_PURPOSE_ALIASES": {
        "listing_image": "default",
        "message_image": "default",
    },
}


def jpeg_bytes(*, width=4, height=4):
    buf = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(buf, format="JPEG")
    return buf.getvalue()


def mp4_bytes(duration_seconds: int):
    def box(kind: bytes, payload: bytes):
        return struct.pack(">I4s", 8 + len(payload), kind) + payload

    ftyp = box(b"ftyp", b"isom" + struct.pack(">I", 0) + b"isommp42")
    timescale = 1000
    mvhd_payload = (
        b"\x00\x00\x00\x00"
        + struct.pack(">II", 0, 0)
        + struct.pack(">II", timescale, duration_seconds * timescale)
        + b"\x00" * 80
    )
    return ftyp + box(b"moov", box(b"mvhd", mvhd_payload))


@override_settings(
    **LOCAL_UPLOAD_SETTINGS,
    MARKETLIFT_LOCAL_UPLOAD_ROOT="/tmp/marketlift-test-uploads",
)
class UploadServiceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="upload@example.com", full_name="Upload User", password="secret123"
        )

    def test_prepare_store_complete_and_claim(self):
        payload = jpeg_bytes()
        asset, target = prepare_upload(
            user=self.user,
            purpose=UploadAsset.Purpose.MESSAGE_IMAGE,
            original_name="photo.jpg",
            mime_type="image/jpeg",
            size=len(payload),
        )
        self.assertEqual(target.method, "PUT")
        store_proxy_upload(
            asset=asset,
            user=self.user,
            stream=io.BytesIO(payload),
            content_type="image/jpeg",
            content_length=len(payload),
        )
        complete_upload(asset=asset, user=self.user)
        asset.refresh_from_db()
        self.assertEqual(asset.status, UploadAsset.Status.READY)
        claim_upload(
            asset=asset, user=self.user, purpose=UploadAsset.Purpose.MESSAGE_IMAGE
        )
        asset.refresh_from_db()
        self.assertEqual(asset.status, UploadAsset.Status.ATTACHED)

    @patch("uploads.processing._validate_decodable_video_track")
    def test_listing_video_accepts_thirty_seconds(self, validate_video_track):
        payload = mp4_bytes(30)
        asset, _ = prepare_upload(
            user=self.user,
            purpose=UploadAsset.Purpose.LISTING_VIDEO,
            original_name="demo.mp4",
            mime_type="video/mp4",
            size=len(payload),
        )
        store_proxy_upload(
            asset=asset,
            user=self.user,
            stream=io.BytesIO(payload),
            content_type="video/mp4",
            content_length=len(payload),
        )
        complete_upload(asset=asset, user=self.user)
        asset.refresh_from_db()
        self.assertEqual(asset.status, UploadAsset.Status.READY)
        self.assertEqual(asset.metadata["video_duration_seconds"], 30.0)
        validate_video_track.assert_called_once_with(payload)

    @patch("uploads.processing._validate_decodable_video_track")
    def test_listing_video_rejects_more_than_thirty_seconds(self, validate_video_track):
        payload = mp4_bytes(31)
        asset, _ = prepare_upload(
            user=self.user,
            purpose=UploadAsset.Purpose.LISTING_VIDEO,
            original_name="too-long.mp4",
            mime_type="video/mp4",
            size=len(payload),
        )
        store_proxy_upload(
            asset=asset,
            user=self.user,
            stream=io.BytesIO(payload),
            content_type="video/mp4",
            content_length=len(payload),
        )
        with self.assertRaisesMessage(Exception, "30 seconds"):
            complete_upload(asset=asset, user=self.user)

    @patch("uploads.processing.subprocess.run")
    def test_listing_video_rejects_metadata_without_video_track(self, run_probe):
        run_probe.return_value.returncode = 0
        run_probe.return_value.stdout = '{"streams": []}'
        payload = mp4_bytes(10)
        asset, _ = prepare_upload(
            user=self.user,
            purpose=UploadAsset.Purpose.LISTING_VIDEO,
            original_name="metadata-only.mp4",
            mime_type="video/mp4",
            size=len(payload),
        )
        store_proxy_upload(
            asset=asset,
            user=self.user,
            stream=io.BytesIO(payload),
            content_type="video/mp4",
            content_length=len(payload),
        )
        with self.assertRaisesMessage(Exception, "decodable video track"):
            complete_upload(asset=asset, user=self.user)

    def test_rejects_mismatched_purpose(self):
        payload = jpeg_bytes()
        asset, _ = prepare_upload(
            user=self.user,
            purpose=UploadAsset.Purpose.MESSAGE_IMAGE,
            original_name="photo.jpg",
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
        with self.assertRaisesMessage(Exception, "different purpose"):
            claim_upload(
                asset=asset, user=self.user, purpose=UploadAsset.Purpose.LISTING_IMAGE
            )

    def test_failed_domain_cleanup_deletes_only_matching_unattached_uploads(self):
        payload = jpeg_bytes()
        listing_asset, _ = prepare_upload(
            user=self.user,
            purpose=UploadAsset.Purpose.LISTING_IMAGE,
            original_name="listing.jpg",
            mime_type="image/jpeg",
            size=len(payload),
        )
        message_asset, _ = prepare_upload(
            user=self.user,
            purpose=UploadAsset.Purpose.MESSAGE_IMAGE,
            original_name="message.jpg",
            mime_type="image/jpeg",
            size=len(payload),
        )

        deleted = delete_unattached_uploads(
            upload_ids=[listing_asset.id, message_asset.id],
            user=self.user,
            purpose=UploadAsset.Purpose.LISTING_IMAGE,
        )

        listing_asset.refresh_from_db()
        message_asset.refresh_from_db()
        self.assertEqual(deleted, 1)
        self.assertEqual(listing_asset.status, UploadAsset.Status.DELETED)
        self.assertEqual(message_asset.status, UploadAsset.Status.PREPARED)


@override_settings(
    **LOCAL_UPLOAD_SETTINGS,
    MARKETLIFT_LOCAL_UPLOAD_ROOT="/tmp/marketlift-listing-test-uploads",
)
class ListingUploadIntegrationTests(TestCase):
    def test_create_and_publish_forwards_video_input(self):
        from categories.models import Category
        from django.core.exceptions import ValidationError
        from sellers.models import SellerProfile

        user = User.objects.create_user(
            email="publish-video@example.com",
            full_name="Publish Video",
            password="secret123",
        )
        SellerProfile.objects.create(user=user)
        Category.objects.create(
            slug="publish-video-test",
            name="Publish Video Test",
            active=True,
            pricing_mode="optional",
            condition_enabled=False,
            condition_required=False,
        )
        video_upload_id = uuid.uuid4()
        self.client.force_login(user)

        with patch(
            "listings.graphql.mutations.create_listing",
            side_effect=ValidationError("stop after argument capture"),
        ) as create_listing_mock:
            response = self.client.post(
                "/graphql/",
                data=json.dumps(
                    {
                        "query": """
                            mutation PublishVideo($input: ListingInput!) {
                              createAndPublishListing(input: $input) { id }
                            }
                        """,
                        "variables": {
                            "input": {
                                "categoryId": "publish-video-test",
                                "title": "Listing with video",
                                "description": "A listing created and published with video.",
                                "videoUploadId": str(video_upload_id),
                            }
                        },
                    }
                ),
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["errors"][0]["extensions"]["code"],
            "LISTING_VALIDATION_ERROR",
        )
        self.assertEqual(
            create_listing_mock.call_args.kwargs["video_upload_id"],
            str(video_upload_id),
        )
        self.assertFalse(create_listing_mock.call_args.kwargs["remove_video"])

    def test_published_listing_video_is_publicly_accessible(self):
        from categories.models import Category
        from listings.models import Listing
        from sellers.models import SellerProfile

        seller_user = User.objects.create_user(
            email="video-seller@example.com",
            full_name="Video Seller",
            password="secret123",
        )
        seller = SellerProfile.objects.create(user=seller_user)
        category = Category.objects.create(
            slug="video-access-test",
            name="Video Access Test",
            active=True,
        )
        asset = UploadAsset.objects.create(
            owner=seller_user,
            purpose=UploadAsset.Purpose.LISTING_VIDEO,
            status=UploadAsset.Status.ATTACHED,
            object_key="listing_video/video-seller/demo.mp4",
            original_name="demo.mp4",
            mime_type="video/mp4",
            expected_size=100,
            expires_at=timezone.now(),
        )
        listing = Listing.objects.create(
            seller=seller,
            category=category,
            title="Listing with video",
            description="Published listing video access test.",
            city="Sao Paulo",
            status=Listing.Status.PUBLISHED,
            video_upload=asset,
        )

        self.assertTrue(can_access_upload(asset=asset))
        listing.status = Listing.Status.DRAFT
        listing.save(update_fields=("status", "updated_at"))
        self.assertFalse(can_access_upload(asset=asset))

    def test_listing_can_claim_prepared_image_upload(self):
        from categories.models import Category
        from listings.services import create_listing
        from sellers.models import SellerProfile

        user = User.objects.create_user(
            email="seller-upload@example.com",
            full_name="Seller Upload",
            password="secret123",
        )
        seller = SellerProfile.objects.create(user=user)
        category = Category.objects.create(
            slug="upload-test",
            name="Upload Test",
            active=True,
            pricing_mode="optional",
            condition_enabled=False,
            condition_required=False,
        )
        payload = jpeg_bytes(width=400, height=400)
        asset, _ = prepare_upload(
            user=user,
            purpose=UploadAsset.Purpose.LISTING_IMAGE,
            original_name="listing.jpg",
            mime_type="image/jpeg",
            size=len(payload),
        )
        store_proxy_upload(
            asset=asset,
            user=user,
            stream=io.BytesIO(payload),
            content_type="image/jpeg",
            content_length=len(payload),
        )
        complete_upload(asset=asset, user=user)

        listing = create_listing(
            seller=seller,
            category=category,
            title="Listing with upload",
            description="Description",
            state="São Paulo",
            state_code="SP",
            city="São Paulo",
            image_upload_ids=[asset.id],
        )
        media = listing.media.select_related("upload").get()
        asset.refresh_from_db()
        self.assertEqual(media.upload_id, asset.id)
        self.assertEqual(media.content_url, asset.preferred_image_url("detail"))
        self.assertEqual(asset.status, UploadAsset.Status.ATTACHED)

    def test_failed_listing_mutation_removes_completed_image_upload(self):
        from sellers.models import SellerProfile

        user = User.objects.create_user(
            email="failed-listing-upload@example.com",
            full_name="Failed Listing Upload",
            password="secret123",
        )
        SellerProfile.objects.create(user=user)
        payload = jpeg_bytes(width=400, height=400)
        asset, _ = prepare_upload(
            user=user,
            purpose=UploadAsset.Purpose.LISTING_IMAGE,
            original_name="failed-listing.jpg",
            mime_type="image/jpeg",
            size=len(payload),
        )
        store_proxy_upload(
            asset=asset,
            user=user,
            stream=io.BytesIO(payload),
            content_type="image/jpeg",
            content_length=len(payload),
        )
        complete_upload(asset=asset, user=user)
        self.client.force_login(user)

        response = self.client.post(
            "/graphql/",
            data=json.dumps(
                {
                    "query": """
                        mutation FailedListing($input: ListingInput!) {
                          createAndPublishListing(input: $input) { id }
                        }
                    """,
                    "variables": {
                        "input": {
                            "categoryId": "missing-category",
                            "title": "Listing that must fail",
                            "description": "This listing intentionally uses an invalid category.",
                            "imageUploadIds": [str(asset.id)],
                        }
                    },
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["errors"][0]["extensions"]["code"],
            "CATEGORY_NOT_FOUND",
        )
        asset.refresh_from_db()
        self.assertEqual(asset.status, UploadAsset.Status.DELETED)


@override_settings(
    MARKETLIFT_STORAGE_BUCKETS={
        "temp": "marketlift-temp",
        "public": "marketlift-public",
    },
    MARKETLIFT_PUBLIC_STORAGE_ALIAS="public",
    MARKETLIFT_PUBLIC_ASSET_BASE_URL="",
    MARKETLIFT_PRESIGNED_UPLOAD_TTL_SECONDS=900,
    MARKETLIFT_PRESIGNED_DOWNLOAD_TTL_SECONDS=300,
    MARKETLIFT_S3_ENDPOINT_URL="https://account.example.r2.cloudflarestorage.com",
    MARKETLIFT_S3_ACCESS_KEY_ID="test-access-key",
    MARKETLIFT_S3_SECRET_ACCESS_KEY="test-secret-key",
    MARKETLIFT_S3_REGION="auto",
)
class S3CompatibleStorageBackendTests(SimpleTestCase):
    def _asset(self, *, key="listing_image/user/example.jpg", mime="image/jpeg"):
        class Asset:
            object_key = key
            mime_type = mime

        return Asset()

    def _response(self, status=200, *, content=b"", headers=None, method="GET"):
        import httpx

        request = httpx.Request(
            method,
            "https://account.example.r2.cloudflarestorage.com/marketlift-public/example",
        )
        return httpx.Response(
            status,
            request=request,
            content=content,
            headers=headers or {},
        )

    def test_prepare_upload_targets_the_logical_bucket(self):
        from urllib.parse import parse_qs, urlsplit
        from uploads.storage.s3 import S3CompatibleStorageBackend

        backend = S3CompatibleStorageBackend(alias="temp")
        target = backend.prepare_upload(self._asset())
        parsed = urlsplit(target.url)
        query = parse_qs(parsed.query)

        self.assertEqual(target.method, "PUT")
        self.assertEqual(target.headers, {"Content-Type": "image/jpeg"})
        self.assertEqual(
            parsed.path,
            "/marketlift-temp/listing_image/user/example.jpg",
        )
        self.assertEqual(query["X-Amz-Algorithm"], ["AWS4-HMAC-SHA256"])
        self.assertEqual(query["X-Amz-Expires"], ["900"])
        self.assertEqual(query["X-Amz-SignedHeaders"], ["content-type;host"])
        self.assertIn("X-Amz-Signature", query)

    def test_store_read_stat_and_delete_stay_on_the_selected_bucket(self):
        from unittest.mock import patch
        from uploads.storage.s3 import S3CompatibleStorageBackend

        backend = S3CompatibleStorageBackend(alias="public")
        asset = self._asset()
        responses = [
            self._response(200, method="PUT"),
            self._response(
                200,
                headers={
                    "content-length": "5",
                    "content-type": "image/jpeg",
                    "x-amz-meta-sha256": "abc123",
                },
                method="HEAD",
            ),
            self._response(200, content=b"hello", method="GET"),
            self._response(204, method="DELETE"),
        ]
        with patch(
            "uploads.storage.s3.httpx.request", side_effect=responses
        ) as request:
            info = backend.store(asset, io.BytesIO(b"hello"))
            stat = backend.stat(asset)
            opened = backend.open(asset).read()
            backend.delete(asset)

        self.assertEqual(info.size, 5)
        self.assertEqual(stat.size, 5)
        self.assertEqual(opened, b"hello")
        urls = [call.args[1] for call in request.call_args_list]
        self.assertTrue(urls)
        self.assertTrue(all("/marketlift-public/" in url for url in urls))
        put_headers = request.call_args_list[0].kwargs["headers"]
        self.assertEqual(
            put_headers["cache-control"], "public, max-age=31536000, immutable"
        )
        self.assertIn("authorization", put_headers)

    def test_public_base_url_avoids_signed_get_url(self):
        from uploads.storage.s3 import S3CompatibleStorageBackend

        backend = S3CompatibleStorageBackend(alias="public")
        asset = self._asset(key="seller avatars/user one/avatar.jpg")
        with override_settings(
            MARKETLIFT_PUBLIC_ASSET_BASE_URL="https://assets.example.com"
        ):
            url = backend.access_url(asset)
        self.assertEqual(
            url,
            "https://assets.example.com/seller%20avatars/user%20one/avatar.jpg",
        )


@override_settings(
    ALLOWED_HOSTS=["testserver"],
    MARKETLIFT_STORAGE_BACKENDS={
        "default": "uploads.storage.s3.S3CompatibleStorageBackend"
    },
    MARKETLIFT_UPLOAD_STAGING_ALIAS="default",
    MARKETLIFT_STORAGE_BUCKETS={"default": "test-staging"},
    MARKETLIFT_S3_ENDPOINT_URL="https://storage.example.invalid",
    MARKETLIFT_S3_ACCESS_KEY_ID="test-access",
    MARKETLIFT_S3_SECRET_ACCESS_KEY="test-secret",
)
class S3UploadFallbackTests(TestCase):
    def setUp(self):
        from django.test import Client
        from uploads.storage import get_storage_backend

        get_storage_backend.cache_clear()
        self.addCleanup(get_storage_backend.cache_clear)

        self.user = User.objects.create_user(email="fallback@example.invalid")
        self.http = Client(enforce_csrf_checks=True)
        self.http.force_login(self.user)
        self.csrf = self.http.get("/api/v1/auth/csrf/").json()["csrfToken"]
        self.payload = jpeg_bytes()
        response = self.http.post(
            "/api/v1/uploads/prepare/",
            data=json.dumps(
                {
                    "purpose": "listing_image",
                    "name": "test.jpg",
                    "mimeType": "image/jpeg",
                    "size": len(self.payload),
                }
            ),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=self.csrf,
        )
        self.assertEqual(response.status_code, 201)
        self.prepared = response.json()
        self.url = self.prepared["fallbackUrl"]

    @patch("uploads.storage.s3.httpx.request")
    def test_unreachable_browser_target_can_upload_through_authenticated_api(
        self, request
    ):
        import httpx

        request.return_value = httpx.Response(200)
        self.assertTrue(
            self.prepared["target"]["url"].startswith(
                "https://storage.example.invalid/"
            )
        )
        response = self.http.put(
            self.url,
            self.payload,
            content_type="image/jpeg",
            HTTP_X_CSRFTOKEN=self.csrf,
        )
        self.assertEqual(response.status_code, 204)
        request.assert_called_once()
        self.assertEqual(request.call_args.args[0], "PUT")
        self.assertEqual(request.call_args.kwargs["content"], self.payload)
        self.assertIn("authorization", request.call_args.kwargs["headers"])
        asset = UploadAsset.objects.get(pk=self.prepared["upload"]["id"])
        self.assertEqual(asset.actual_size, len(self.payload))
        self.assertEqual(asset.status, UploadAsset.Status.PREPARED)

    @patch("uploads.storage.s3.httpx.request")
    def test_fallback_requires_csrf_and_ownership(self, request):
        self.assertEqual(
            self.http.put(
                self.url, self.payload, content_type="image/jpeg"
            ).status_code,
            403,
        )
        other = User.objects.create_user(email="other-fallback@example.invalid")
        self.http.force_login(other)
        csrf = self.http.get("/api/v1/auth/csrf/").json()["csrfToken"]
        self.assertEqual(
            self.http.put(
                self.url, self.payload, content_type="image/jpeg", HTTP_X_CSRFTOKEN=csrf
            ).status_code,
            403,
        )
        self.http.logout()
        self.assertEqual(
            self.http.put(
                self.url, self.payload, content_type="image/jpeg"
            ).status_code,
            401,
        )
        request.assert_not_called()

    @patch("uploads.storage.s3.httpx.request")
    def test_fallback_rejects_wrong_type_and_wrong_size_before_storage(self, request):
        for body, mime in [
            (self.payload, "image/png"),
            (self.payload + b"extra", "image/jpeg"),
            (b"short", "image/jpeg"),
        ]:
            with self.subTest(mime=mime, size=len(body)):
                response = self.http.put(
                    self.url, body, content_type=mime, HTTP_X_CSRFTOKEN=self.csrf
                )
                self.assertEqual(response.status_code, 400)
        request.assert_not_called()

    @patch("uploads.services.get_storage_backend")
    def test_missing_length_cannot_cause_unbounded_reads(self, backend):
        from django.core.exceptions import ValidationError

        asset = UploadAsset.objects.get(pk=self.prepared["upload"]["id"])
        stream = io.BytesIO(self.payload + b"extra")
        with self.assertRaises(ValidationError):
            store_proxy_upload(
                asset=asset, user=self.user, stream=stream, content_type="image/jpeg"
            )
        self.assertEqual(stream.tell(), asset.expected_size + 1)
        backend.return_value.store.assert_not_called()
