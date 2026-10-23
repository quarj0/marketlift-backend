import hashlib
import hmac
import json
import logging
import math
import re
import time
from uuid import UUID

from django.conf import settings
from django.db import DatabaseError
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .models import DiditWebhookEvent

logger = logging.getLogger(__name__)
EVENTS = {
    "status.updated": ("session", "session_id"),
    "data.updated": ("session", "session_id"),
    "user.status.updated": ("user", "vendor_user_id"),
    "user.data.updated": ("user", "vendor_user_id"),
    "business.status.updated": ("business", "vendor_business_id"),
    "business.data.updated": ("business", "vendor_business_id"),
    "activity.created": ("activity", "activity_id"),
    "transaction.created": ("transaction", "transaction_id"),
    "transaction.status.updated": ("transaction", "transaction_id"),
}


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _json(raw):
    def invalid_constant(value):
        raise ValueError("Non-finite JSON number")

    def finite_float(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("Non-finite JSON number")
        return number

    payload = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_object,
        parse_constant=invalid_constant,
        parse_float=finite_float,
    )
    if not isinstance(payload, dict):
        raise ValueError("Expected an object")
    return payload


def _matches(secret, message, signatures):
    expected = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    return any(
        isinstance(signature, str)
        and re.fullmatch(r"[0-9a-fA-F]{64}", signature)
        and hmac.compare_digest(expected, signature.lower())
        for signature in signatures
    )


def _identifier(value, limit=160):
    if not isinstance(value, str) or not re.fullmatch(
        r"[A-Za-z0-9_.:-]{1,%d}" % limit, value
    ):
        raise ValueError("Invalid identifier")
    return value


def _uuid(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("Invalid UUID")
    return str(UUID(value))


@csrf_exempt
@require_POST
def didit_webhook(request):
    secret = settings.DIDIT_WEBHOOK_SECRET
    if not secret:
        return JsonResponse({"error": "Webhook not configured"}, status=503)
    raw = request.body
    if len(raw) > 1024 * 1024:
        return JsonResponse({"error": "Payload too large"}, status=413)
    try:
        # V2 authenticates canonical JSON, so parsing here is solely for signature
        # verification. No timestamp, routing or decision is trusted at this point.
        v2 = [
            request.headers.get(key, "")
            for key in ("X-Signature-V2", "X-Signature-V2-Previous")
        ]
        if any(v2):
            payload = _json(raw)
            canonical = json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            ).encode()
            valid = _matches(secret, canonical, v2)
        else:
            # Legacy full signature authenticates EXACT bytes before JSON parsing.
            valid = _matches(
                secret,
                raw,
                [
                    request.headers.get("X-Signature", ""),
                    request.headers.get("X-Signature-Previous", ""),
                ],
            )
            if valid:
                payload = _json(raw)
        if not valid:
            return JsonResponse({"error": "Invalid signature"}, status=401)
        stamp = payload.get("timestamp")
        if type(stamp) is not int or abs(time.time() - stamp) > 300:
            raise ValueError("Invalid signed timestamp")
        # X-Timestamp is unsigned and deliberately never used for freshness.
        environment = payload.get(
            "environment",
            settings.DIDIT_ENVIRONMENT if not settings.IS_PRODUCTION else None,
        )
        if (
            environment not in {"live", "sandbox"}
            or environment != settings.DIDIT_ENVIRONMENT
        ):
            raise ValueError("Unexpected environment")
        webhook_type = payload.get("webhook_type")
        if not isinstance(webhook_type, str):
            raise ValueError("Invalid event type")
        # Retain the old integration's explicit alias, without wildcard routing.
        if webhook_type == "session.status.updated":
            webhook_type = "status.updated"
        if webhook_type not in EVENTS:
            return JsonResponse({"received": True, "ignored": True})
        event_id = _uuid(payload.get("event_id"))
        application_id = _uuid(payload.get("application_id"))
        kind, field = EVENTS[webhook_type]
        resource_id = payload.get(field)
        if kind == "session" and (
            payload.get("session_kind") == "business"
            or payload.get("business_session_id")
        ):
            kind, resource_id = (
                "business_session",
                payload.get("business_session_id") or resource_id,
            )
        if kind == "activity" and not resource_id:
            resource_id = event_id
        resource_id = _identifier(resource_id)
        status = payload.get("status", "")
        if not isinstance(status, str) or (
            status and not re.fullmatch(r"[A-Za-z_ -]{1,64}", status)
        ):
            raise ValueError("Invalid status")
        created_at = payload.get("created_at", stamp)
        if type(created_at) is not int or not 0 <= created_at <= 9223372036854775807:
            raise ValueError("Invalid creation timestamp")
        # Stable across retries, which have newly signed timestamps. Old envelopes
        # without event_id use the stable full body so changed data is not dropped.
        identity = event_id or json.dumps(
            {k: v for k, v in payload.items() if k != "timestamp"},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        key = hashlib.sha256(
            f"{environment}:{application_id}:{identity}".encode()
        ).hexdigest()
    except (
        ValueError,
        TypeError,
        AttributeError,
        OverflowError,
        RecursionError,
        UnicodeError,
    ):
        return JsonResponse({"error": "Invalid payload"}, status=400)
    try:
        # The unique database constraint atomically deduplicates concurrent delivery.
        # No provider API or broker call belongs in the acknowledgement path.
        DiditWebhookEvent.objects.get_or_create(
            deduplication_key=key,
            defaults={
                "event_id": event_id,
                "application_id": application_id,
                "environment": environment,
                "webhook_type": webhook_type,
                "resource_kind": kind,
                "resource_id": resource_id,
                "provider_status": status,
                "provider_created_at": created_at,
            },
        )
    except DatabaseError:
        logger.error(
            "didit_webhook_persistence_failed body_sha256=%s",
            hashlib.sha256(raw).hexdigest(),
        )
        return JsonResponse({"error": "Webhook storage unavailable"}, status=503)
    return JsonResponse({"received": True})
