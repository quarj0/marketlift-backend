import hashlib
import hmac
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import DatabaseError, close_old_connections, connections
from django.test import (
    Client,
    TestCase,
    TransactionTestCase,
    override_settings,
    skipUnlessDBFeature,
)
from django.utils import timezone

from .models import DiditResourceState, DiditWebhookEvent
from .tasks import drain_didit_webhook_events, process_didit_webhook_event
from .webhooks import EVENTS

SECRET = "webhook-test-secret"
URL = "/api/v1/webhooks/didit/"
CONFIG = dict(
    DIDIT_WEBHOOK_SECRET=SECRET,
    DIDIT_ENVIRONMENT="sandbox",
    IS_PRODUCTION=False,
    ALLOWED_HOSTS=["testserver"],
)


def envelope(**kwargs):
    return {
        "event_id": str(uuid4()),
        "application_id": str(uuid4()),
        "timestamp": int(time.time()),
        "created_at": int(time.time()),
        "environment": "sandbox",
        "webhook_type": "user.status.updated",
        "vendor_user_id": str(uuid4()),
        "status": "BLOCKED",
        **kwargs,
    }


def signed_post(payload=None, *, raw=None, headers=None, legacy=False, client=None):
    if raw is None:
        raw = json.dumps(payload, ensure_ascii=False).encode()
    signed = (
        raw
        if legacy
        else json.dumps(
            json.loads(raw), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    )
    key = "HTTP_X_SIGNATURE" if legacy else "HTTP_X_SIGNATURE_V2"
    return (client or Client()).post(
        URL,
        data=raw,
        content_type="application/json",
        **{
            key: hmac.new(SECRET.encode(), signed, hashlib.sha256).hexdigest(),
            **(headers or {}),
        },
    )


@override_settings(**CONFIG)
class DiditWebhookTests(TestCase):
    def test_canonical_unicode_signature_without_unsigned_header(self):
        event = envelope(metadata={"name": "João", "nested": {"z": 2, "a": 1}})
        self.assertEqual(signed_post(event).status_code, 200)
        self.assertEqual(DiditWebhookEvent.objects.count(), 1)
        self.assertEqual(drain_didit_webhook_events(), 1)
        self.assertEqual(DiditResourceState.objects.get().provider_status, "BLOCKED")

    def test_exact_raw_signature_and_no_downgrade_from_invalid_v2(self):
        raw = json.dumps(
            envelope(metadata={"name": "João"}), indent=2, ensure_ascii=True
        ).encode()
        self.assertEqual(signed_post(raw=raw, legacy=True).status_code, 200)
        self.assertEqual(
            signed_post(
                raw=raw, legacy=True, headers={"HTTP_X_SIGNATURE_V2": "0" * 64}
            ).status_code,
            401,
        )
        # Whitespace changes invalidate the raw-byte signature.
        sig = hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()
        self.assertEqual(
            self.client.post(
                URL,
                data=raw + b" ",
                content_type="application/json",
                HTTP_X_SIGNATURE=sig,
            ).status_code,
            401,
        )

    def test_previous_v2_signature_during_rotation(self):
        event = envelope()
        canonical = json.dumps(
            event, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
        previous = hmac.new(SECRET.encode(), canonical, hashlib.sha256).hexdigest()
        self.assertEqual(
            signed_post(
                event,
                headers={
                    "HTTP_X_SIGNATURE_V2": "0" * 64,
                    "HTTP_X_SIGNATURE_V2_PREVIOUS": previous,
                },
            ).status_code,
            200,
        )

    def test_signed_timestamp_only_and_signature_checked_first(self):
        stale = envelope(timestamp=int(time.time()) - 600)
        self.assertEqual(
            signed_post(
                stale, headers={"HTTP_X_TIMESTAMP": str(int(time.time()))}
            ).status_code,
            400,
        )
        self.assertEqual(
            signed_post(stale, headers={"HTTP_X_SIGNATURE_V2": "0" * 64}).status_code,
            401,
        )
        self.assertEqual(
            signed_post(
                envelope(), headers={"HTTP_X_TIMESTAMP": "untrusted"}
            ).status_code,
            200,
        )
        for stamp in (True, "123", float(time.time()), None):
            self.assertEqual(signed_post(envelope(timestamp=stamp)).status_code, 400)

    def test_deprecated_simple_signature_is_rejected(self):
        event = envelope()
        self.assertEqual(
            signed_post(
                event,
                headers={
                    "HTTP_X_SIGNATURE_V2": "",
                    "HTTP_X_SIGNATURE_SIMPLE": "0" * 64,
                },
            ).status_code,
            401,
        )

    def test_malformed_payloads_are_rejected_without_500(self):
        for raw in (
            b'{"timestamp":1,"timestamp":2}',
            b'{"a":NaN}',
            b'{"a":1e999}',
            b"[]",
            b'{"a":"\\ud800"}',
            b"{",
            b"\xff",
            b"[" * 1100,
        ):
            with self.subTest(raw=raw[:40]):
                response = self.client.post(
                    URL,
                    data=raw,
                    content_type="application/json",
                    HTTP_X_SIGNATURE_V2="0" * 64,
                )
                self.assertIn(response.status_code, (400, 401))
        self.assertEqual(
            signed_post(
                envelope(), headers={"HTTP_X_SIGNATURE_V2": "é" * 64}
            ).status_code,
            401,
        )
        self.assertEqual(signed_post(envelope(event_id=[])).status_code, 400)

    def test_environment_and_size_and_method_guards(self):
        self.assertEqual(signed_post(envelope(environment="live")).status_code, 400)
        with override_settings(IS_PRODUCTION=True):
            event = envelope()
            del event["environment"]
            self.assertEqual(signed_post(event).status_code, 400)
        self.assertEqual(
            self.client.post(
                URL, data=b"x" * (1024 * 1024 + 1), content_type="application/json"
            ).status_code,
            413,
        )
        self.assertEqual(self.client.get(URL).status_code, 405)
        with override_settings(DIDIT_WEBHOOK_SECRET=""):
            self.assertEqual(signed_post(envelope()).status_code, 503)

    def test_event_id_deduplicates_retries_with_changed_timestamp(self):
        event = envelope()
        self.assertEqual(signed_post(event).status_code, 200)
        event["timestamp"] += 1
        self.assertEqual(signed_post(event).status_code, 200)
        self.assertEqual(DiditWebhookEvent.objects.count(), 1)
        self.assertEqual(drain_didit_webhook_events(), 1)
        self.assertEqual(drain_didit_webhook_events(), 0)
        self.assertEqual(DiditWebhookEvent.objects.get().attempts, 1)

    def test_legacy_fallback_ignores_retry_timestamp_but_preserves_data_updates(self):
        event = envelope()
        del event["event_id"]
        signed_post(event)
        event["timestamp"] += 1
        signed_post(event)
        self.assertEqual(DiditWebhookEvent.objects.count(), 1)
        event["changes"] = {"status": "new"}
        signed_post(event)
        self.assertEqual(DiditWebhookEvent.objects.count(), 2)

    def test_all_nine_event_types_and_business_sessions_are_routed(self):
        for event_type, (kind, field) in EVENTS.items():
            event = envelope(webhook_type=event_type, **{field: str(uuid4())})
            self.assertEqual(signed_post(event).status_code, 200, event_type)
            self.assertEqual(
                DiditWebhookEvent.objects.get(event_id=event["event_id"]).resource_kind,
                kind,
            )
        business = envelope(
            webhook_type="status.updated",
            session_kind="business",
            business_session_id=str(uuid4()),
        )
        self.assertEqual(signed_post(business).status_code, 200)
        self.assertEqual(
            DiditWebhookEvent.objects.get(event_id=business["event_id"]).resource_kind,
            "business_session",
        )
        activity = envelope(webhook_type="activity.created")
        self.assertEqual(signed_post(activity).status_code, 200)
        self.assertEqual(
            DiditWebhookEvent.objects.get(event_id=activity["event_id"]).resource_id,
            activity["event_id"],
        )
        self.assertEqual(
            signed_post(envelope(webhook_type="user.unknown.updated")).status_code, 200
        )
        self.assertEqual(DiditWebhookEvent.objects.count(), 11)

    def test_out_of_order_entity_and_transaction_updates_do_not_roll_back_state(self):
        for event_type, field in (
            ("user.status.updated", "vendor_user_id"),
            ("transaction.status.updated", "transaction_id"),
        ):
            recent = envelope(webhook_type=event_type, **{field: str(uuid4())})
            signed_post(recent)
            drain_didit_webhook_events()
            signed_post(
                {
                    **recent,
                    "event_id": str(uuid4()),
                    "created_at": recent["created_at"] - 60,
                    "status": "ACTIVE",
                }
            )
            drain_didit_webhook_events()
            self.assertEqual(
                DiditResourceState.objects.get(
                    resource_id=recent[field]
                ).provider_status,
                "BLOCKED",
            )

    def test_payload_pii_is_not_stored(self):
        event = envelope(
            metadata={"cpf": "private-cpf"}, decision={"selfie": "private-media-url"}
        )
        signed_post(event)
        drain_didit_webhook_events()
        stored = str(list(DiditWebhookEvent.objects.values())) + str(
            list(DiditResourceState.objects.values())
        )
        self.assertNotIn("private-cpf", stored)
        self.assertNotIn("private-media-url", stored)

    def test_storage_failure_returns_retryable_503(self):
        with (
            patch(
                "verifications.webhooks.DiditWebhookEvent.objects.get_or_create",
                side_effect=DatabaseError("private-error"),
            ),
            self.assertLogs("verifications.webhooks", level="ERROR") as logs,
        ):
            self.assertEqual(signed_post(envelope()).status_code, 503)
        self.assertNotIn("private-error", str(logs.output))

    def test_failure_is_atomic_durable_and_retried_without_provider_redelivery(self):
        signed_post(envelope())

        def partial_failure(event):
            DiditResourceState.objects.create(
                application_id=event.application_id,
                environment=event.environment,
                resource_kind=event.resource_kind,
                resource_id=event.resource_id,
                provider_created_at=event.provider_created_at,
                last_event=event,
            )
            raise ValidationError("private provider response")

        with (
            patch("verifications.tasks._update_resource", side_effect=partial_failure),
            self.assertLogs("verifications.tasks", level="WARNING") as logs,
        ):
            self.assertEqual(drain_didit_webhook_events(), 0)
        self.assertNotIn("private provider response", str(logs.output))
        event = DiditWebhookEvent.objects.get()
        self.assertIsNone(event.processed_at)
        self.assertEqual(event.attempts, 1)
        self.assertEqual(event.last_error, "provider_unavailable")
        self.assertEqual(DiditResourceState.objects.count(), 0)
        self.assertEqual(drain_didit_webhook_events(), 0)
        DiditWebhookEvent.objects.update(
            next_attempt_at=timezone.now() - timedelta(seconds=1)
        )
        self.assertEqual(drain_didit_webhook_events(), 1)
        event.refresh_from_db()
        self.assertEqual(event.attempts, 2)
        self.assertEqual(event.last_error, "")

    def test_worker_interruption_leaves_receipt_available(self):
        signed_post(envelope())
        with patch("verifications.tasks._update_resource", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                drain_didit_webhook_events()
        event = DiditWebhookEvent.objects.get()
        self.assertIsNone(event.processed_at)
        self.assertEqual(event.attempts, 0)
        self.assertEqual(drain_didit_webhook_events(), 1)

    def test_exhausted_events_can_be_explicitly_requeued(self):
        signed_post(envelope())
        event = DiditWebhookEvent.objects.get()
        DiditWebhookEvent.objects.update(attempts=9)
        with patch(
            "verifications.tasks._update_resource", side_effect=RuntimeError("private")
        ):
            self.assertEqual(drain_didit_webhook_events(), 0)
        event.refresh_from_db()
        self.assertTrue(event.exhausted)
        call_command("process_didit_webhooks", retry_event=event.pk, stdout=StringIO())
        event.refresh_from_db()
        self.assertIsNotNone(event.processed_at)
        self.assertFalse(event.exhausted)

    def test_standalone_beat_has_durable_drain_schedule(self):
        from marketlift.celery import app

        self.assertEqual(
            app.conf.beat_schedule["drain-didit-webhooks"]["task"],
            "verifications.tasks.drain_didit_webhook_events",
        )


@override_settings(**CONFIG)
class DiditWebhookConcurrencyTests(TransactionTestCase):
    def test_simultaneous_deliveries_create_one_durable_receipt(self):
        event = envelope()

        def deliver(_):
            close_old_connections()
            try:
                return signed_post(event).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=3) as pool:
            self.assertEqual(list(pool.map(deliver, range(3))), [200] * 3)
        self.assertEqual(DiditWebhookEvent.objects.count(), 1)

    @skipUnlessDBFeature("has_select_for_update_skip_locked")
    def test_two_workers_cannot_process_the_same_receipt(self):
        signed_post(envelope())
        receipt_id = DiditWebhookEvent.objects.get().pk
        entered, release = Event(), Event()

        def slow_update(event):
            entered.set()
            if not release.wait(10):
                raise RuntimeError("Timed out")

        def process():
            close_old_connections()
            try:
                return process_didit_webhook_event(receipt_id)
            finally:
                connections.close_all()

        with (
            patch("verifications.tasks._update_resource", side_effect=slow_update),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            future = pool.submit(process)
            try:
                self.assertTrue(entered.wait(10))
                self.assertFalse(process_didit_webhook_event(receipt_id))
            finally:
                release.set()
            self.assertTrue(future.result(timeout=10))
        self.assertEqual(DiditWebhookEvent.objects.get().attempts, 1)
