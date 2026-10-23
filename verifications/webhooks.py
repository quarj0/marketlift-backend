import hashlib
import hmac
import json
import time

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .didit_services import refresh
from .models import VerificationSubmission


@csrf_exempt
@require_POST
def didit_webhook(request):
    secret = settings.DIDIT_WEBHOOK_SECRET
    if not secret:
        return JsonResponse({"error": "Webhook not configured"}, status=503)
    if len(request.body) > 1024 * 1024:
        return JsonResponse({"error": "Payload too large"}, status=413)
    try:
        payload = json.loads(request.body)
        stamp = int(request.headers.get("X-Timestamp", ""))
        if (
            not isinstance(payload, dict)
            or abs(time.time() - stamp) > 300
            or payload.get("timestamp") != stamp
        ):
            raise ValueError("Invalid timestamp")
        canonical = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
    except (ValueError, TypeError, UnicodeDecodeError):
        return JsonResponse({"error": "Invalid payload"}, status=400)
    signature = hmac.new(secret.encode(), canonical, hashlib.sha256).hexdigest()
    # Previous signatures support Didit's 24-hour signing-secret rotation window.
    if not any(
        hmac.compare_digest(signature, request.headers.get(header, ""))
        for header in ("X-Signature-V2", "X-Signature-V2-Previous")
    ):
        return JsonResponse({"error": "Invalid signature"}, status=401)
    if (
        settings.IS_PRODUCTION
        and payload.get("environment") != settings.DIDIT_ENVIRONMENT
    ):
        return JsonResponse(
            {"error": "Unexpected verification environment"}, status=400
        )
    if payload.get("webhook_type") not in {
        "status.updated",
        "data.updated",
        "session.status.updated",
    }:
        return JsonResponse({"received": True})
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or len(session_id) > 160:
        return JsonResponse({"error": "Invalid session"}, status=400)
    item = VerificationSubmission.objects.filter(
        provider="didit", provider_reference=session_id
    ).first()
    if not item:
        return JsonResponse({"received": True})
    # Deduplicate successfully handled deliveries; failed API retrievals remain retryable.
    key = "didit:webhook:" + hashlib.sha256(request.body).hexdigest()
    if cache.get(key):
        return JsonResponse({"received": True})
    try:
        refresh(
            item
        )  # Fresh authenticated decision; never approve from browser/webhook status alone.
    except ValidationError:
        return JsonResponse({"error": "Verification update unavailable"}, status=503)
    cache.set(key, True, timeout=600)
    return JsonResponse({"received": True})
