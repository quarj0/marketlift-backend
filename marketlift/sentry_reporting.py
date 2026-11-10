"""Optional, error-only Sentry reporting with restricted request context."""

from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

import sentry_sdk
from sentry_sdk.integrations.celery import CeleryIntegration
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.integrations.logging import LoggingIntegration


def clean_url(value: str) -> str:
    try:
        url = urlsplit(value)
        # Omit userinfo as well as query strings/fragments.
        host = url.hostname or ""
        if url.port:
            host += f":{url.port}"
        return urlunsplit((url.scheme, host, url.path, "", ""))
    except ValueError:
        return "[invalid-url]"


def redact(value: str) -> str:
    value = re.sub(
        r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", "[email]", value, flags=re.I
    )
    value = re.sub(r"Bearer\s+[^\s,;]+", "Bearer [redacted]", value, flags=re.I)
    value = re.sub(
        r"((?:password|token|secret|authorization|api[_-]?key)=)[^\s&]+",
        r"\1[redacted]",
        value,
        flags=re.I,
    )
    return re.sub(r"\b\d{3}\.\d{3}\.\d{3}-\d{2}\b", "[cpf]", value)


def scrub_event(event, hint):
    for key in ("user", "extra", "breadcrumbs"):
        event.pop(key, None)
    request = event.get("request")
    if request:
        event["request"] = {key: request[key] for key in ("method",) if key in request}
        if request.get("url"):
            event["request"]["url"] = clean_url(request["url"])
    if event.get("message"):
        event["message"] = redact(event["message"])
    # Logging arguments and Celery task details can contain payment/identity data.
    event.pop("logentry", None)
    if event.get("contexts"):
        event["contexts"] = {
            key: {
                field: context[field]
                for field in ("name", "version")
                if field in context
            }
            for key, context in event["contexts"].items()
            if key in {"browser", "os", "runtime"} and isinstance(context, dict)
        }
    for exception in event.get("exception", {}).get("values", []):
        if exception.get("value"):
            exception["value"] = redact(exception["value"])
        exception.get("mechanism", {}).pop("data", None)
        for frame in exception.get("stacktrace", {}).get("frames", []):
            frame.pop("vars", None)
            for key in ("filename", "abs_path"):
                if frame.get(key):
                    frame[key] = clean_url(frame[key])
    return event


def initialize_sentry(*, dsn: str, environment: str, release: str = "") -> bool:
    if not dsn:
        return False
    sentry_sdk.init(
        dsn=dsn,
        environment=environment,
        release=release or None,
        send_default_pii=False,
        include_local_variables=False,
        max_request_body_size="never",
        traces_sample_rate=0,
        profiles_sample_rate=0,
        enable_logs=False,
        send_client_reports=False,
        auto_session_tracking=False,
        auto_enabling_integrations=False,
        integrations=[
            DjangoIntegration(),
            CeleryIntegration(propagate_traces=False),
            LoggingIntegration(level=None, event_level=None),
        ],
        before_breadcrumb=lambda breadcrumb, hint: None,
        before_send=scrub_event,
    )
    sentry_sdk.set_tag("service", "backend")
    return True
