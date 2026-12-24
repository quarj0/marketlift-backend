"""Workers AI translation adapter. No network on a listing/page request."""

from __future__ import annotations

import json
import re
import time

import httpx
from django.conf import settings

from .translation_policy import ProviderField, detect_source_language

ENGINE_REVISION = "cf-m2m100-v1"
MODEL = "@cf/meta/m2m100-1.2b"
LANGUAGES = {"en": "en", "pt-BR": "pt"}
MAX_RESPONSE = 96 * 1024


class TranslationUnavailable(Exception):
    """Safe error with no provider body, source text, token or headers."""


class CloudflareTranslationProvider:
    def __init__(self, account_id, api_token, *, _transport=None):
        if not re.fullmatch(r"[a-f0-9]{32}", account_id) or not api_token:
            raise ValueError("Translation provider configuration invalid")
        self._url = (
            f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{MODEL}"
        )
        self._token = api_token
        self._transport = _transport

    def __call__(self, text, source_lang, target_locale):
        target = LANGUAGES.get(target_locale)
        if (
            source_lang not in {"en", "pt"}
            or target is None
            or source_lang == target
            or detect_source_language(text) != source_lang
            or not 0 < len(text.encode("utf-8")) <= 1800
        ):
            raise TranslationUnavailable("Translation input unavailable")
        try:
            started = time.monotonic()
            with httpx.Client(
                timeout=httpx.Timeout(5.0, connect=2.0),
                follow_redirects=False,
                trust_env=False,
                transport=self._transport,
            ) as client:
                with client.stream(
                    "POST",
                    self._url,
                    headers={
                        "Authorization": f"Bearer {self._token}",
                        "Accept-Encoding": "identity",
                    },
                    json={
                        "text": text,
                        "source_lang": source_lang,
                        "target_lang": target,
                    },
                ) as response:
                    if response.status_code != 200:
                        raise TranslationUnavailable("Translation provider unavailable")
                    chunks = bytearray()
                    for chunk in response.iter_raw():
                        if (
                            time.monotonic() - started > 8
                            or len(chunks) + len(chunk) > MAX_RESPONSE
                        ):
                            raise TranslationUnavailable(
                                "Translation response exceeds bounds"
                            )
                        chunks.extend(chunk)
            data = json.loads(chunks)
            result = (
                data.get("result")
                if isinstance(data, dict) and data.get("success") is True
                else None
            )
            translated = (
                result.get("translated_text") if isinstance(result, dict) else None
            )
            if not isinstance(translated, str) or not translated.strip():
                raise TranslationUnavailable("Translation result unavailable")
            return ProviderField(translated, source_lang)
        except Exception:
            # Do not propagate provider raw exception (which may contain content).
            raise TranslationUnavailable("Translation provider unavailable") from None


def configured_provider():
    # Infrastructure attestation MUST be based on a real Workers Free account.
    # Account-level shared allocations and uncapped remote output make a local
    # estimate insufficient for safely running against Workers Paid accounts.
    if not getattr(settings, "MARKETLIFT_TRANSLATION_FREE_ACCOUNT_CONFIRMED", False):
        return None
    cap = getattr(settings, "MARKETLIFT_TRANSLATION_DAILY_UNITS", 0)
    if not isinstance(cap, int) or isinstance(cap, bool) or not 0 < cap <= 8000:
        return None
    try:
        return CloudflareTranslationProvider(
            settings.MARKETLIFT_TRANSLATION_ACCOUNT_ID,
            settings.MARKETLIFT_TRANSLATION_API_TOKEN,
        )
    except (AttributeError, TypeError, ValueError):
        return None
