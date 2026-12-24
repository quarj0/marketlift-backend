# Optional public listing translations

Marketplace cards and details may show machine-translated title and description
for English and Brazilian Portuguese. The originals remain authoritative. Editing,
moderation, payment, account data, location, tags, private listings, and search
indexing are unchanged. Missing, ambiguous, overlong, contact/secret-like,
unsupported, expired, or untranslatable fields stay original. Local lexical
detection is intentionally conservative, especially for short or mixed-language
titles. Machine translation is not human-certified; users can view the original.

## API and storage

`POST /api/v1/listing-translations/` accepts three fields only:
`listingIds` (max 20 canonical UUID strings; one ID for detail),
`targetLocale` (`en` or `pt-BR`) and `mode` (`summary` or `detail`).
The API checks the exact standard public listing scope, never accepts arbitrary
user text, uses the existing anonymous rate guard, bounds bodies to 4 KiB and
replies private/no-store. No provider calls happen on page requests. Original
listing payloads carry nullable `translationRevision`, SHA-256 of UTF-8
compact JSON array [title, description] before search excerpts are truncated.
A response has `translations` entries with listingId, sourceRevision,
targetLocale and optional title, description, pending:true. Clients must check
the exact revision, locale and ID. Pending means actionable queued/active work,
not deferred until tomorrow. Cache rows are unique per listing/locale/field;
revisions and engine changes invalidate stale rows. Celery workers lease each
field, recheck public visibility and revision before reserving and completing,
and never retain a result for a revoked/stale listing. A bounded cleanup task
purges hidden, deleted, and oversized listings. Normal source edits invalidate
derivatives after commit. Listings and seller-written text remain available on
translation failure.

## Commissioning: remain off until verified free-only

Do **not** enable this against a Workers Paid account, even when its advertised
free allocation is unused. Workers AI currently provides 10,000 free neurons
per account/day (UTC), shared with other models and applications; paid accounts
can incur charges above that. Cloudflare does not expose an output token limit
for the M2M100 endpoint. This implementation's local budget is a conservative
secondary reservation, not authoritative billing accounting or a guarantee on
paid accounts.

An operator must independently verify a dedicated Workers **Free** account
which rejects excess requests, no paid gateway balance or automatic paid
overage, and approved seller-content processing and privacy disclosure. Keep
the account on Free for the service lifetime; disable translation before moving
to Paid. Verify Cloudflare account-level exhaustion and real request/response
contract using only authorized synthetic text, then configure the same
account-scope restricted Workers AI inference token and settings in API and
worker infrastructure:

- `MARKETLIFT_TRANSLATION_ACCOUNT_ID` — dedicated verified Free account ID.
- `MARKETLIFT_TRANSLATION_API_TOKEN` — restricted secret; never public/browser.
- `MARKETLIFT_TRANSLATION_FREE_ACCOUNT_CONFIRMED` — default false; set true only
  following the independent account and privacy checks above.
- `MARKETLIFT_TRANSLATION_DAILY_UNITS` — maximum 8000; local UTC-day cap for
  attempted calls, never reset by engine revision changes. Invalid settings
  refuse translation. This is local reservation units only, not quoted neurons.

Every attempt (including timeouts or uncertain failures) atomically reserves
`ceil((UTF8 input bytes + 4096) * 64 / 1000)` units before outbound inference;
the formula includes a generous output token allowance and roughly double the
published model unit rate. Field payloads are limited to 1800 UTF-8 bytes.
The output response is bounded to 96 KiB in the HTTP client. None of these
limits constrains the provider's remote generation or total shared account
consumption. Only independently verified free-only account exhaustion protects
against paid overage. At default cap the deliberately conservative reservations
allow roughly 21–30 field attempts/day, not a guaranteed allocation or product
SLA. Cached translations don't consume additional provider usage. When the local
cap is exhausted the field remains original and deferred to the next UTC day.
Never refund uncertain attempts or upgrade automatically.

Provider: [M2M100 specification](https://developers.cloudflare.com/workers-ai/models/m2m100-1.2b/)
and [Workers AI pricing](https://developers.cloudflare.com/workers-ai/platform/pricing/).
Direct fixed HTTPS endpoint only; no gateway, redirects, arbitrary host or
source-language default. Provider response and exceptions are sanitized; raw
seller text and credentials aren't logged. No credentials or live provider
requests are supplied by this patch. Existing source text is never overwritten.
Deploy migration before enabling any new API/worker code. Deploy backend first,
then compatible frontend. Keep original fallback if commissioning is incomplete.

### Throughput tuning after review

The initial safety profile is intentionally much smaller than the provider's
theoretical free capacity. It is **not** 500 listings per day. Before tuning,
run only authorized synthetic English/Portuguese title and description samples
covering short and worst permitted input lengths in the dedicated Workers Free
account; measure actual Cloudflare dashboard neuron deltas, output sizes, error
behavior and concurrent account usage. Validate that exhaustion returns a
rejection rather than charges. Compare those measurements to the reserved units
and select a reviewed, still-conservative reserve model with daily headroom,
retry accounting, and unchanged account-level Free protection. Do not relax
the cap, enable paid usage, or advertise a listing/day capacity based on
unverified theoretical token pricing.
