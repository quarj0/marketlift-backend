"""Real Marketlift API fixtures: no customer records or external provider calls."""

import json
from unittest.mock import Mock, patch

import httpx
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import (
    Client,
    SimpleTestCase,
    TestCase,
    TransactionTestCase,
    override_settings,
)
from django.utils import timezone

from categories.models import Category
from sellers.models import SellerProfile

from .models import (
    Listing,
    ListingDisplayTranslation as Row,
    ListingTranslationBudget as Budget,
)
from .translation_policy import ProviderField, detect_source_language, display_revision
from .translation_provider import (
    CloudflareTranslationProvider,
    ENGINE_REVISION,
    TranslationUnavailable,
    configured_provider,
)
from .translation_store import (
    claim_next,
    complete,
    lookup_public_batch,
    purge_nonpublic,
    reserve_and_load,
)
from .translation_worker import process_one


class TranslationProviderTests(SimpleTestCase):
    def test_detection_does_not_assume_ui_language(self):
        self.assertEqual(detect_source_language("Mesa usada em bom estado"), "pt")
        self.assertEqual(detect_source_language("Used table in good condition"), "en")
        for text in ("Samsung S24", "123", "Mesa used em good condition"):
            self.assertIsNone(detect_source_language(text))

    @override_settings(
        MARKETLIFT_TRANSLATION_FREE_ACCOUNT_CONFIRMED=False,
        MARKETLIFT_TRANSLATION_ACCOUNT_ID="a" * 32,
        MARKETLIFT_TRANSLATION_API_TOKEN="fake-token",
    )
    def test_provider_requires_free_account_attestation(self):
        self.assertIsNone(configured_provider())

    @override_settings(
        MARKETLIFT_TRANSLATION_FREE_ACCOUNT_CONFIRMED=True,
        MARKETLIFT_TRANSLATION_DAILY_UNITS=8001,
        MARKETLIFT_TRANSLATION_ACCOUNT_ID="a" * 32,
        MARKETLIFT_TRANSLATION_API_TOKEN="fake-token",
    )
    def test_invalid_cap_refuses_provider(self):
        self.assertIsNone(configured_provider())

    def test_exact_fixed_provider_request(self):
        def response(request):
            self.assertEqual(
                str(request.url),
                "https://api.cloudflare.com/client/v4/accounts/"
                + "a" * 32
                + "/ai/run/@cf/meta/m2m100-1.2b",
            )
            self.assertEqual(request.headers["authorization"], "Bearer fake-token")
            self.assertEqual(
                json.loads(request.content),
                {"text": "Mesa usada", "source_lang": "pt", "target_lang": "en"},
            )
            payload = json.dumps(
                {"success": True, "result": {"translated_text": "Used table"}}
            ).encode()
            return httpx.Response(200, stream=httpx.ByteStream(payload))

        provider = CloudflareTranslationProvider(
            "a" * 32, "fake-token", _transport=httpx.MockTransport(response)
        )
        self.assertEqual(
            provider("Mesa usada", "pt", "en"), ProviderField("Used table", "pt")
        )

    def test_redirect_failure_malformed_and_large_response_fail_closed(self):
        for status, body, headers in (
            (302, b"", {"Location": "https://example.test/"}),
            (429, b"quota exhausted", {}),
            (200, b'{"success":true,"result":{"request_id":"async"}}', {}),
            (200, b"x" * 100_000, {}),
        ):
            calls = []

            def response(request):
                calls.append(request)
                return httpx.Response(
                    status, headers=headers, stream=httpx.ByteStream(body)
                )

            provider = CloudflareTranslationProvider(
                "a" * 32, "fake-token", _transport=httpx.MockTransport(response)
            )
            with self.assertRaisesRegex(
                TranslationUnavailable, "^Translation provider unavailable$"
            ):
                provider("Mesa usada", "pt", "en")
            self.assertEqual(len(calls), 1)

    def test_ambiguous_or_same_language_never_calls_provider(self):
        provider = CloudflareTranslationProvider(
            "a" * 32,
            "fake-token",
            _transport=httpx.MockTransport(
                lambda req: self.fail("unexpected provider call")
            ),
        )
        for text, source, target in (
            ("Samsung S24", "pt", "en"),
            ("Mesa usada", "pt", "pt-BR"),
            ("Mesa usada", "en", "pt-BR"),
        ):
            with self.assertRaises(TranslationUnavailable):
                provider(text, source, target)


@override_settings(
    MARKETLIFT_TRANSLATION_FREE_ACCOUNT_CONFIRMED=True,
    MARKETLIFT_TRANSLATION_DAILY_UNITS=8000,
    MARKETLIFT_TRANSLATION_ACCOUNT_ID="a" * 32,
    MARKETLIFT_TRANSLATION_API_TOKEN="fake-token",
)
class ListingTranslationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client(enforce_csrf_checks=True)
        self.user = get_user_model().objects.create_user(
            email="translation-fixture@example.test", full_name="Fixture"
        )
        self.seller = SellerProfile.objects.create(user=self.user)
        self.category = Category.objects.create(
            slug="translation-fixture", name="Translation fixture"
        )
        self.listing = self.make_listing("Mesa usada", "Produto em bom estado.")

    def make_listing(self, title, description, **extra):
        values = {
            "seller": self.seller,
            "category": self.category,
            "city": "Fixture",
            "status": Listing.Status.PUBLISHED,
            "title": title,
            "description": description,
        }
        values.update(extra)
        return Listing.objects.create(**values)

    def request(self, listings=None, locale="en", mode="summary", **extra):
        ids = [
            str(item.pk)
            for item in (listings if listings is not None else (self.listing,))
        ]
        return self.client.post(
            "/api/v1/listing-translations/",
            data=json.dumps(
                {"listingIds": ids, "targetLocale": locale, "mode": mode, **extra}
            ),
            content_type="application/json",
        )

    def lookup(self, *listings, locale="en"):
        return lookup_public_batch(
            [str(item.pk) for item in listings],
            locale,
            enabled=True,
            engine_revision=ENGINE_REVISION,
        )

    def run_field(self, provider, cap=8000):
        return process_one(
            enabled=True,
            engine_revision=ENGINE_REVISION,
            daily_cap=cap,
            provider=provider,
        )

    def test_public_no_csrf_pending_translation_cache_revision_and_original(self):
        response = self.request()
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["Cache-Control"])
        item = response.json()["translations"][0]
        self.assertEqual(
            item,
            {
                "listingId": str(self.listing.pk),
                "sourceRevision": display_revision(
                    self.listing.title, self.listing.description
                ),
                "targetLocale": "en",
                "pending": True,
            },
        )
        provider = Mock(
            side_effect=lambda text, source, target: ProviderField(
                "Used table" if text == "Mesa usada" else "Product in good condition.",
                source,
            )
        )
        self.assertTrue(self.run_field(provider))
        self.assertTrue(self.run_field(provider))
        self.assertFalse(self.run_field(provider))
        translated = self.request(mode="detail").json()["translations"][0]
        self.assertEqual(translated["title"], "Used table")
        self.assertEqual(translated["description"], "Product in good condition.")
        self.assertNotIn("pending", translated)
        self.assertEqual(self.request(locale="pt-BR").json(), {"translations": []})
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.title, "Mesa usada")
        self.assertEqual(provider.call_count, 2)
        self.assertEqual(self.request().json()["translations"], [translated])
        self.assertEqual(provider.call_count, 2)

    def test_english_to_portuguese_and_ambiguous_original(self):
        listing = self.make_listing("Used table", "Product in good condition.")
        item = self.request([listing], locale="pt-BR").json()["translations"][0]
        self.assertTrue(item["pending"])
        provider = Mock(
            side_effect=lambda text, source, target: ProviderField(
                "Mesa usada" if text == "Used table" else "Produto em bom estado.",
                source,
            )
        )
        self.assertTrue(self.run_field(provider))
        self.assertTrue(self.run_field(provider))
        self.assertEqual(
            self.request([listing], locale="pt-BR").json()["translations"][0]["title"],
            "Mesa usada",
        )
        self.assertTrue(
            all(call.args[1:] == ("en", "pt-BR") for call in provider.call_args_list)
        )
        ambiguous = self.make_listing("Samsung S24", "123")
        self.assertEqual(self.request([ambiguous]).json(), {"translations": []})

    def test_scope_private_inactive_suspended_retired_deleted_and_oversized(self):
        inactive_user = get_user_model().objects.create_user(
            email="inactive-fixture@example.test", full_name="Fixture", is_active=False
        )
        suspended_user = get_user_model().objects.create_user(
            email="suspended-fixture@example.test", full_name="Fixture"
        )
        retired = Category.objects.create(
            slug="translation-retired", name="Retired", active=False
        )
        others = [
            self.make_listing(
                "Mesa usada", "Produto em bom estado.", status=Listing.Status.DRAFT
            ),
            self.make_listing(
                "Mesa usada",
                "Produto em bom estado.",
                seller=SellerProfile.objects.create(user=inactive_user),
            ),
            self.make_listing(
                "Mesa usada",
                "Produto em bom estado.",
                seller=SellerProfile.objects.create(
                    user=suspended_user, is_suspended=True
                ),
            ),
            self.make_listing("Mesa usada", "Produto em bom estado.", category=retired),
            self.make_listing(
                "Mesa usada", "Produto em bom estado.", seller_deleted_at=timezone.now()
            ),
            self.make_listing("Mesa usada", "Produto em bom estado.", category=None),
            self.make_listing("Mesa usada", "x" * 5001),
        ]
        rows = self.request([self.listing, *others]).json()["translations"]
        self.assertEqual([row["listingId"] for row in rows], [str(self.listing.pk)])
        self.assertEqual(Row.objects.count(), 2)

    def test_contact_fields_skip_provider_and_keep_original(self):
        Listing.objects.filter(pk=self.listing.pk).update(
            description="Produto em bom estado. seller@example.test"
        )
        self.request()
        provider = Mock(return_value=ProviderField("Used table", "pt"))
        self.assertTrue(self.run_field(provider))
        provider.assert_called_once_with("Mesa usada", "pt", "en")
        self.assertFalse(self.run_field(provider))
        translated = self.request().json()["translations"][0]
        self.assertNotIn("description", translated)

    def test_budget_reserved_once_and_defers_without_pending(self):
        self.request()
        lease = claim_next(enabled=True, engine_revision=ENGINE_REVISION)
        reservation = reserve_and_load(lease, daily_cap=8000, enabled=True)
        self.assertEqual(reservation.status, "reserved")
        initial = Budget.objects.get().reserved_units
        self.assertGreater(initial, 0)
        self.assertEqual(
            reserve_and_load(lease, daily_cap=8000, enabled=True).status, "stale"
        )
        self.assertTrue(
            complete(
                lease, outcome="translated", translated_text="Safe synthetic result"
            )
        )
        other = claim_next(enabled=True, engine_revision=ENGINE_REVISION)
        self.assertEqual(
            reserve_and_load(other, daily_cap=initial, enabled=True).status, "budget"
        )
        self.assertEqual(Budget.objects.get().reserved_units, initial)
        self.assertNotIn("pending", self.request().json()["translations"][0])
        deferred = Row.objects.get(pk=other.row_id)
        self.assertEqual(deferred.attempts, 0)
        self.assertGreater(deferred.next_attempt_at, timezone.now())

    def test_revision_edit_and_revoke_before_reserve_or_complete(self):
        self.request()
        lease = claim_next(enabled=True, engine_revision=ENGINE_REVISION)
        before = display_revision(self.listing.title, self.listing.description)
        Listing.objects.filter(pk=self.listing.pk).update(
            description="Produto em excelente estado."
        )
        self.assertEqual(
            reserve_and_load(lease, daily_cap=8000, enabled=True).status, "stale"
        )
        after = self.request().json()["translations"][0]["sourceRevision"]
        self.assertNotEqual(before, after)
        lease = claim_next(enabled=True, engine_revision=ENGINE_REVISION)
        self.assertEqual(
            reserve_and_load(lease, daily_cap=8000, enabled=True).status, "reserved"
        )
        SellerProfile.objects.filter(pk=self.seller.pk).update(is_suspended=True)
        self.assertFalse(
            complete(
                lease, outcome="translated", translated_text="Safe synthetic result"
            )
        )
        self.assertEqual(self.request().json(), {"translations": []})
        self.assertEqual(purge_nonpublic(), 1)
        self.assertEqual(Row.objects.count(), 0)

    def test_disabled_no_row_and_invalid_request(self):
        with override_settings(MARKETLIFT_TRANSLATION_FREE_ACCOUNT_CONFIRMED=False):
            self.assertEqual(self.request().json(), {"translations": []})
            self.assertEqual(Row.objects.count(), 0)
        self.assertEqual(
            self.request(text="do not accept arbitrary content").status_code, 400
        )
        self.assertEqual(self.request(locale="fr").status_code, 400)
        self.assertEqual(
            self.request(
                mode="detail",
                listings=[self.listing, self.make_listing("Used table", "New product")],
            ).status_code,
            400,
        )

    def test_graphql_and_compact_search_expose_full_source_revision(self):
        from marketlift.api.search.serializers import serialize_search_listing

        full = "Produto em bom estado. " * 30
        Listing.objects.filter(pk=self.listing.pk).update(description=full)
        self.listing.refresh_from_db()
        expected = display_revision(self.listing.title, full)
        response = self.client.get(
            "/graphql/",
            {
                "query": "query($id: String!) { listing(id: $id) { id translationRevision description } }",
                "variables": json.dumps({"id": str(self.listing.pk)}),
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertNotIn("errors", payload)
        self.assertEqual(payload["data"]["listing"]["translationRevision"], expected)
        compact = serialize_search_listing(self.listing)
        self.assertEqual(len(compact["description"]), 500)
        self.assertEqual(compact["translationRevision"], expected)
        self.assertNotEqual(
            display_revision(self.listing.title, compact["description"]), expected
        )

    def test_save_callback_invalidates_old_derivative(self):
        self.request()
        self.run_field(Mock(return_value=ProviderField("Used table", "pt")))
        self.assertEqual(Row.objects.count(), 2)
        with self.captureOnCommitCallbacks(execute=True):
            self.listing.title = "Mesa nova"
            self.listing.save(update_fields=["title"])
        self.assertEqual(Row.objects.count(), 0)
        self.request()
        self.assertEqual(Row.objects.count(), 2)


class TranslationConcurrentBudgetTest(TransactionTestCase):
    def test_concurrent_workers_share_single_daily_budget(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from django.db import connections
        from .translation_store import _reservation_units

        user = get_user_model().objects.create_user(
            email="translation-concurrent@example.test", full_name="Fixture"
        )
        seller = SellerProfile.objects.create(user=user)
        category = Category.objects.create(
            slug="translation-concurrent", name="Fixture"
        )
        listings = [
            Listing.objects.create(
                title="Mesa usada",
                description="Produto em bom estado.",
                seller=seller,
                category=category,
                city="Fixture",
                status=Listing.Status.PUBLISHED,
            )
            for _ in range(2)
        ]
        for listing in listings:
            lookup_public_batch(
                [str(listing.pk)], "en", enabled=True, engine_revision=ENGINE_REVISION
            )
        barrier = Barrier(2)
        cap = _reservation_units("Produto em bom estado.")

        def attempt():
            try:
                barrier.wait(timeout=5)
                lease = claim_next(enabled=True, engine_revision=ENGINE_REVISION)
                return lease, reserve_and_load(lease, daily_cap=cap, enabled=True)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1, f2 = pool.submit(attempt), pool.submit(attempt)
            first, second = f1.result(timeout=10), f2.result(timeout=10)
        self.assertNotEqual(first[0].row_id, second[0].row_id)
        self.assertEqual({first[1].status, second[1].status}, {"reserved", "budget"})
        self.assertLessEqual(Budget.objects.get().reserved_units, cap)
