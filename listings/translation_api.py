"""Bounded, public, display-only translations for known listing IDs."""

from io import BytesIO

from django.db import DatabaseError
from rest_framework.exceptions import ParseError
from rest_framework.parsers import JSONParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from marketlift.security.rate_limit import enforce_rate_limit

from .translation_policy import normalize_locale, validate_listing_ids
from .translation_provider import ENGINE_REVISION, configured_provider
from .translation_store import lookup_public_batch


class BoundedJSONParser(JSONParser):
    def parse(self, stream, media_type=None, parser_context=None):
        data = stream.read(4097)
        if len(data) > 4096:
            raise ParseError("Translation request exceeds bounds")
        return super().parse(BytesIO(data), media_type, parser_context)


class PublicListingTranslationsView(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)
    parser_classes = (BoundedJSONParser,)

    def finalize_response(self, request, response, *args, **kwargs):
        result = super().finalize_response(request, response, *args, **kwargs)
        result["Cache-Control"] = "private, no-store"
        return result

    def post(self, request):
        enforce_rate_limit(request, "public-listing-translations", limit=60, window=60)
        # Do not parse arbitrary large bodies even if no provider is configured.
        if request.META.get("CONTENT_LENGTH"):
            try:
                if int(request.META["CONTENT_LENGTH"]) > 4096:
                    return Response(
                        {"detail": "Invalid translation request"}, status=413
                    )
            except ValueError:
                return Response({"detail": "Invalid translation request"}, status=400)
        payload = request.data
        try:
            if not isinstance(payload, dict) or set(payload) != {
                "listingIds",
                "targetLocale",
                "mode",
            }:
                raise ValueError("Invalid translation request")
            ids = validate_listing_ids(payload["listingIds"])
            locale = normalize_locale(payload["targetLocale"])
            mode = payload["mode"]
            if mode not in ("summary", "detail") or (
                mode == "detail" and len(ids) != 1
            ):
                raise ValueError("Invalid translation mode")
        except (ValueError, TypeError):
            return Response({"detail": "Invalid translation request"}, status=400)
        if configured_provider() is None:
            return Response({"translations": []})

        try:
            rows = lookup_public_batch(
                [str(x) for x in ids],
                locale,
                enabled=True,
                engine_revision=ENGINE_REVISION,
            )
        except DatabaseError:
            return Response({"translations": []})
        translations = []
        for row in rows:
            item = {
                key: row[key] for key in ("listingId", "sourceRevision", "targetLocale")
            }
            pending = False
            for field in ("title", "description"):
                value = row["fields"][field]
                if value["state"] == "translated":
                    text = value["text"]
                    if field == "description" and mode == "summary":
                        text = text[:500]
                        # Match the JavaScript UTF-16 client limit.
                        while len(text.encode("utf-16-le")) // 2 > 500:
                            text = text[:-1]
                    item[field] = text
                elif value["state"] == "pending":
                    pending = True
            if pending:
                item["pending"] = True
            if pending or "title" in item or "description" in item:
                translations.append(item)
        return Response({"translations": translations})
