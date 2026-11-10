import json
import subprocess
import sys
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase
from graphql import GraphQLError

from marketlift.sentry_reporting import initialize_sentry, scrub_event
from marketlift.graphql.schema_class import MarketliftSchema


class ObservabilityTests(SimpleTestCase):
    def test_empty_dsn_does_not_initialize_sdk(self):
        with patch("marketlift.sentry_reporting.sentry_sdk.init") as init:
            self.assertFalse(initialize_sentry(dsn="", environment="test"))
            init.assert_not_called()

    def test_private_payloads_do_not_reach_error_report(self):
        event = {
            "user": {"email": "seller@example.invalid", "ip_address": "127.0.0.1"},
            "extra": {"celery-job": {"args": ["private-card-details"]}},
            "breadcrumbs": [{"message": "private form contents"}],
            "request": {
                "url": "https://user:password@api.example.invalid/graphql/?token=secret#private",
                "method": "POST",
                "headers": {"Authorization": "Bearer secret"},
                "data": {"password": "secret"},
                "cookies": "session=secret",
            },
            "contexts": {
                "celery": {"args": ["private"]},
                "browser": {"name": "Chrome", "version": "155", "private": "secret"},
            },
            "exception": {
                "values": [
                    {
                        "type": "RuntimeError",
                        "value": "seller@example.invalid token=secret 123.456.789-00",
                        "stacktrace": {
                            "frames": [
                                {
                                    "filename": "/app/view.py?token=secret",
                                    "vars": {"password": "secret"},
                                }
                            ]
                        },
                    }
                ]
            },
        }
        report = scrub_event(event, {})
        serialized = json.dumps(report)
        for private in [
            "seller@example.invalid",
            "secret",
            "private-card-details",
            "session=",
            "123.456.789-00",
        ]:
            self.assertNotIn(private, serialized)
        self.assertEqual(
            report["request"],
            {"url": "https://api.example.invalid/graphql/", "method": "POST"},
        )
        self.assertEqual(
            report["contexts"]["browser"], {"name": "Chrome", "version": "155"}
        )
        self.assertEqual(report["exception"]["values"][0]["type"], "RuntimeError")

    def test_graphql_only_reports_unexpected_resolver_errors(self):
        failure = RuntimeError("resolver failed")
        errors = [
            GraphQLError("validation", original_error=ValidationError("required")),
            GraphQLError("syntax"),
            GraphQLError("unexpected", original_error=failure),
        ]
        with (
            patch(
                "marketlift.graphql.schema_class.sentry_sdk.capture_exception"
            ) as capture,
            patch("strawberry.schema.Schema.process_errors"),
        ):
            MarketliftSchema.process_errors(object.__new__(MarketliftSchema), errors)
        capture.assert_called_once_with(failure)

    def test_django_500_reaches_in_memory_transport_without_request_data(self):
        # Run in a separate interpreter so Django integration patching cannot
        # affect other test cases or send anything to a real Sentry project.
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                """
import json
import django
import sentry_sdk
from django.conf import settings
from django.test import Client
from django.urls import path
from sentry_sdk.transport import Transport
from sentry_sdk.integrations.django import DjangoIntegration
class MemoryTransport(Transport):
    events = []
    def capture_envelope(self, envelope):
        for item in envelope.items:
            if item.headers.get("type") == "event": self.events.append(item.payload.json)
settings.configure(SECRET_KEY="test", DEBUG=False, ALLOWED_HOSTS=["testserver"], ROOT_URLCONF=__name__, INSTALLED_APPS=[], MIDDLEWARE=[])
from marketlift.sentry_reporting import initialize_sentry
django.setup()
transport = MemoryTransport()
original_init = sentry_sdk.init
def init_with_memory_transport(**kwargs):
    kwargs["transport"] = transport
    return original_init(**kwargs)
sentry_sdk.init = init_with_memory_transport
initialize_sentry(dsn="https://public@example.invalid/1", environment="test", release="test-release")
def explode(request): raise RuntimeError("sentry integration smoke")
urlpatterns = [path("boom/", explode)]
response = Client(raise_request_exception=False).post("/boom/?token=secret", data={"password":"secret"}, HTTP_AUTHORIZATION="Bearer secret")
sentry_sdk.flush()
assert response.status_code == 500
assert transport.events, "Django exception was not captured"
assert "secret" not in json.dumps(transport.events)
assert transport.events[0]["exception"]["values"][-1]["type"] == "RuntimeError"
from celery import Celery
app = Celery("sentry-smoke", broker="memory://", backend="cache+memory://")
app.conf.task_always_eager = True
@app.task
def task_failure(private_argument): raise RuntimeError("celery integration smoke")
task_failure.delay("private-task-argument")
sentry_sdk.flush()
assert len(transport.events) == 2, "Celery failure was not captured"
assert "private-task-argument" not in json.dumps(transport.events)
assert transport.events[-1]["exception"]["values"][-1]["value"] == "celery integration smoke"
print("captured Django and Celery failures without private request or task fields")
""",
            ],
            capture_output=True,
            text=True,
            timeout=45,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
