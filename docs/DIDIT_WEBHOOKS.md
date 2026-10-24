# Didit webhook delivery and recovery

The HTTPS destination is `POST /api/v1/webhooks/didit/` on the **backend**, with
its trailing slash. For dev, configure:

`https://api-dev.marketlift.com.br/api/v1/webhooks/didit/`

In Didit Business Console → API & Webhooks, create the destination and place its
secret in the backend's secure `DIDIT_WEBHOOK_SECRET` setting. Use separate dev
and production destinations/secrets. Never put secrets in frontend variables or
chat. The destination, API key and Tier 2 workflow must belong to the same Didit
application. Dev uses `DIDIT_ENVIRONMENT=sandbox`; production requires `live`.

Subscribe to the explicit event types:

- `status.updated`
- `data.updated`
- `user.status.updated`
- `user.data.updated`
- `business.status.updated`
- `business.data.updated`
- `activity.created`
- `transaction.created`
- `transaction.status.updated`

Didit's current documentation reserves `activity.created` for subscription/test
support; live activity delivery is not yet active. Transaction events currently
fan out only for live applications, so sandbox tests cannot prove live delivery.
No wildcard subscriptions or routing are used. The older integration's explicit
`session.status.updated` alias remains accepted for compatibility.

## Authentication and acknowledgement

The endpoint captures the original request bytes, limits payloads to 1 MiB,
accepts POST without browser authentication/CSRF, and requires a valid HMAC:

- Prefer `X-Signature-V2`: HMAC-SHA256 of sorted-key, compact JSON with Unicode
  preserved (`ensure_ascii=False`). Parsing is necessary only to construct this
  authenticated representation; no event is acted on before signature validation.
- `X-Signature` authenticates the exact raw bytes before JSON parsing. A supplied
  invalid V2 signature cannot downgrade to this fallback. Corresponding
  `*-Previous` signatures support the provider's secret-rotation overlap.
- `X-Signature-Simple` is deliberately unsupported because it does not authenticate
  the full decision/envelope.

Only the **signed body** `timestamp` determines freshness (within five minutes,
including future clock skew). `X-Timestamp` is unsigned and ignored. JSON with
ambiguous duplicate keys, non-finite numbers or invalid UTF-8 is rejected.
Environment must match backend configuration; deployed staging/production also
requires an explicit environment field.

Valid supported events are committed to a PostgreSQL inbox before HTTP 200.
A unique database key deduplicates `event_id` within application/environment,
including concurrent requests and retries whose signed timestamp has changed.
Legacy events without an ID use a hash of the body excluding retry timestamp;
changed data is therefore not lost. Unknown authenticated event types receive
200 with `ignored: true`. Bad signatures return 401, malformed/stale events 400,
oversized bodies 413, and unavailable configuration/storage 503.

Acknowledgement does not wait for a provider API request or a Redis connection.
Only routing IDs, event type, provider status, provider update time and processing
metadata are retained. Full bodies, metadata, decisions, CPF, document/selfie URLs
and exception messages are neither stored in the inbox nor logged. Storage errors
log a body SHA-256 digest; processing errors log a receipt ID and safe error code.

## Background processing and deployment

Deploy migration `verifications.0004_diditwebhookevent_diditresourcestate` before
sending events. The normal web startup script applies release migrations. Keep
both a Celery worker and **one** Celery beat instance running against the same
backend settings/database/broker:

```sh
celery -A marketlift worker --loglevel=info
celery -A marketlift beat --loglevel=info
```

Beat schedules `verifications.tasks.drain_didit_webhook_events` every ten seconds.
No broker availability is needed to accept a delivery: pending rows remain in
PostgreSQL until workers recover. Row locks prevent simultaneous workers from
processing the same receipt. Receipt completion and business updates share a
transaction; crashes leave work recoverable. Processing time depends on backlog
and Didit API availability.

Session events retrieve the current authenticated decision and use the existing
session/vendor/workflow/environment binding and detailed Tier 1/Tier 2 checks.
A signed overall `Approved` status alone cannot grant a badge. Rejections, expiry,
review and resubmission follow that current decision, so late webhooks cannot
reapply an old approval. A session not yet stored locally is retried to cover
session-creation races. Existing Tier 1 revocation protections remain enforced.

KYB sessions use a separate `business_session` namespace. User, business,
transaction and activity events update independent provider resource records;
they do **not** approve seller identity, Stripe capabilities or Marketlift orders.
Those resources have no established mapping to Marketlift payment/order IDs.
Older `created_at` updates cannot overwrite a newer resource state. Data updates
without status retain the last known status. Detailed decisions/changed fields
remain available in Didit's console rather than being copied into Marketlift.

Processing retries internally with exponential backoff, starting at 30 seconds
and capped at one hour, for ten attempts. This recovery continues beyond Didit's
short delivery retry window. After exhaustion, rows remain for inspection; they
are never silently deleted. In Django admin inspect **Didit webhook events** for
`last_error`, attempts and exhausted rows, and **Didit resource states** for the
latest signed status. These views are read-only. Monitor exhausted receipts and
old unprocessed rows alongside worker/beat health.

For manual draining or recovery from a worker outage:

```sh
python manage.py process_didit_webhooks --limit 50
# After fixing configuration/provider errors, requeue an unprocessed receipt:
python manage.py process_didit_webhooks --retry-event <internal-receipt-uuid>
```

The receipt UUID above is the inbox row's `id`, not Didit's `event_id`. Completed
receipts cannot be requeued with this command.

## Acceptance check

Use Business Console's **Try Webhook** for this destination. Confirm HTTP 200,
one durable inbox row, then a processing timestamp and the matching resource state.
Repeat the same event ID with a new timestamp to confirm one receipt. For real
seller sessions, complete the hosted workflow and confirm the worker retrieves
its decision and updates the seller's tier. Test a failed provider request and
worker restart to confirm pending deliveries recover. Browser redirects cannot
substitute for this test.

If Cloudflare/WAF blocks delivery, inspect that specific path's rule. Didit
currently documents sender IP `18.203.201.92`; any allow rule should be limited to
the webhook path and retain HMAC checks. Do not disable site-wide protections.

Reference: https://docs.didit.me/integration/webhooks (reviewed 2026-10-23).
