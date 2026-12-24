"""Bounded public-read cache and background lease/budget protocol.

No engine invocation occurs in this module. Only public Listing rows supply
text, and direct provider requests may only consume a reserved field payload.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Coalesce, Length
from django.utils import timezone

from .models import Listing
from .translation_models import (
    ListingDisplayTranslation as Row,
    ListingTranslationBudget as Budget,
)
from .translation_policy import (
    ListingSnapshot,
    current_key,
    source_for_target,
    normalize_locale,
    validate_listing_ids,
    valid_display_text,
)

MAX_ATTEMPTS = 3
LEASE_SECONDS = 45
MAX_DAILY_UNITS = 8000
# Local estimate is deliberately conservative, not a provider billing meter.
# Cloudflare Workers Free account exhaustion must independently reject requests.
RETRY_SECONDS = 60
BUDGET_SCOPE = "listing-display"


@dataclass(frozen=True)
class Lease:
    row_id: int
    listing_id: uuid.UUID
    target_locale: str
    field: str
    engine_revision: str
    source_digest: str
    token: uuid.UUID


@dataclass(frozen=True)
class ReservedField:
    status: str
    text: str | None = None
    source_lang: str | None = None


def _utc_day(now: datetime):
    return now.astimezone(UTC).date()


def _next_day(now: datetime):
    now = now.astimezone(UTC)
    return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


def _reservation_units(text: str) -> int:
    # Upfront reservation uses input bytes plus generous output-token allowance,
    # at twice the documented model unit rate, rounded up. The API exposes no
    # output-token cap, so this is a secondary cap, not a no-charge guarantee.
    return ((len(text.encode("utf-8")) + 4096) * 64 + 999) // 1000


def _bounded_public():
    return (
        Listing.objects.public()
        .alias(translation_description_length=Length("description"))
        .filter(translation_description_length__lte=5000)
    )


def _snapshot(row: dict) -> ListingSnapshot:
    return ListingSnapshot(row["id"], row["title"], row["description"], True)


def _locked_listing(id: uuid.UUID, *, skip_locked=False):
    # Consistent lock order: listing -> translation row -> budget. Do not hold
    # any database lock while performing network I/O.
    return (
        Listing.objects.select_for_update(of=("self",), skip_locked=skip_locked)
        .filter(pk=id)
        .values("id")
        .first()
    )


def _current(id: uuid.UUID) -> ListingSnapshot | None:
    listing = (
        _bounded_public().filter(pk=id).values("id", "title", "description").first()
    )
    return _snapshot(listing) if listing else None


def _reset(row: Row, key, field, source, now):
    row.source_digest = key.source_digest
    row.engine_revision = key.engine_revision
    row.state = (
        Row.State.PENDING
        if source_for_target(field, getattr(source, field), row.target_locale)
        else Row.State.ORIGINAL
    )
    row.translated_text = None
    row.attempts = 0
    row.next_attempt_at = now if row.state == Row.State.PENDING else None
    row.lease_token = None
    row.lease_until = None
    row.reserved_units_in_lease = 0
    row.save()


@transaction.atomic
def lookup_public_batch(
    ids: object, target_locale: object, *, enabled: bool, engine_revision: str, now=None
):
    """Return metadata/ready display translations for requested visible IDs only."""
    locale = normalize_locale(target_locale)
    requested = validate_listing_ids(ids)
    now = now or timezone.now()
    # Input has no caller-supplied text, country override, credentials or ID
    # scope. Exact public predicate is the same one used by real listing reads.
    # The endpoint can reuse additional canonical market scoping if introduced.
    queryset = _bounded_public().filter(id__in=requested).order_by("pk")
    if enabled:
        # A slow edit must not stall page rendering. Missing locked rows just
        # mean there is no translation result; existing listing data remains.
        queryset = queryset.select_for_update(of=("self",), skip_locked=True)
    items = list(queryset.values("id", "title", "description"))
    rows = (
        {
            (r.listing_id, r.field): r
            for r in Row.objects.select_for_update().filter(
                listing_id__in=[x["id"] for x in items], target_locale=locale
            )
        }
        if enabled
        else {}
    )
    response = {}
    for item in items:
        source = _snapshot(item)
        key = current_key(source, locale, engine_revision)
        record = {
            "listingId": str(source.listing_id),
            "sourceRevision": key.source_digest,
            "targetLocale": locale,
            "fields": {},
        }
        for field in ("title", "description"):
            if not enabled:
                record["fields"][field] = {"state": "original", "text": None}
                continue
            row = rows.get((source.listing_id, field))
            if row is None:
                row = Row(
                    listing_id=source.listing_id, target_locale=locale, field=field
                )
                _reset(row, key, field, source, now)
            elif (
                row.source_digest != key.source_digest
                or row.engine_revision != key.engine_revision
            ):
                _reset(row, key, field, source, now)
            valid = row.state == Row.State.TRANSLATED and valid_display_text(
                field, getattr(source, field), row.translated_text
            )
            if row.state == Row.State.TRANSLATED and not valid:
                _terminal(row, Row.State.ORIGINAL)
            record["fields"][field] = {
                "state": (
                    "translated"
                    if valid
                    else (
                        "pending"
                        if (
                            row.state in (Row.State.PENDING, Row.State.RUNNING)
                            or (
                                row.state == Row.State.RETRY
                                and row.next_attempt_at is not None
                                and row.next_attempt_at <= now
                            )
                        )
                        else "original"
                    )
                ),
                "text": row.translated_text if valid else None,
            }
        response[str(source.listing_id)] = record
    return [response[str(x)] for x in requested if str(x) in response]


def _due(now):
    return Q(
        state__in=[Row.State.PENDING, Row.State.RETRY], next_attempt_at__lte=now
    ) | Q(state=Row.State.RUNNING, lease_until__lte=now)


def claim_next(*, engine_revision: str, enabled: bool, now=None) -> Lease | None:
    if not enabled:
        return None
    now = now or timezone.now()
    # The outer read is bounded; each candidate must be acquired under normal
    # listing-first locks. Lease recheck, not an offer, grants authority.
    candidates = list(
        Row.objects.filter(_due(now), engine_revision=engine_revision)
        .annotate(due_at=Coalesce("next_attempt_at", "lease_until"))
        .order_by("due_at", "pk")
        .values("pk", "listing_id")[:20]
    )
    for candidate in candidates:
        with transaction.atomic():
            if not _locked_listing(candidate["listing_id"], skip_locked=True):
                continue
            row = (
                Row.objects.select_for_update(skip_locked=True)
                .filter(_due(now), pk=candidate["pk"], engine_revision=engine_revision)
                .first()
            )
            if not row:
                continue
            current = _current(row.listing_id)
            if not current or current.source_digest != row.source_digest:
                row.delete()
                continue
            if row.attempts >= MAX_ATTEMPTS:
                _terminal(row, Row.State.ORIGINAL)
                continue
            row.state = Row.State.RUNNING
            row.lease_token = uuid.uuid4()
            row.lease_until = now + timedelta(seconds=LEASE_SECONDS)
            row.next_attempt_at = None
            row.attempts += 1
            row.reserved_units_in_lease = 0
            row.save()
            return Lease(
                row.pk,
                row.listing_id,
                row.target_locale,
                row.field,
                row.engine_revision,
                row.source_digest,
                row.lease_token,
            )
    return None


def _matches(row, lease, now):
    return (
        row is not None
        and row.state == Row.State.RUNNING
        and row.lease_token == lease.token
        and row.lease_until is not None
        and row.lease_until > now
        and row.listing_id == lease.listing_id
        and row.field == lease.field
        and row.target_locale == lease.target_locale
        and row.engine_revision == lease.engine_revision
        and row.source_digest == lease.source_digest
    )


def _terminal(row, state, text=None, due=None):
    row.state = state
    row.translated_text = text if state == Row.State.TRANSLATED else None
    row.next_attempt_at = due
    row.lease_token = None
    row.lease_until = None
    row.reserved_units_in_lease = 0
    row.save()


@transaction.atomic
def reserve_and_load(
    lease: Lease, *, daily_cap: int, enabled: bool, now=None
) -> ReservedField:
    """Reserve once per exact lease before any provider call; charge attempts."""
    if (
        not enabled
        or not isinstance(daily_cap, int)
        or isinstance(daily_cap, bool)
        or not 0 < daily_cap <= MAX_DAILY_UNITS
    ):
        return ReservedField("unavailable")
    clock = (lambda: now) if now is not None else timezone.now
    if not _locked_listing(lease.listing_id):
        return ReservedField("stale")
    row = Row.objects.select_for_update().filter(pk=lease.row_id).first()
    now = clock()
    if not _matches(row, lease, now) or row.reserved_units_in_lease:
        return ReservedField("stale")
    current = _current(lease.listing_id)
    if not current or current.source_digest != lease.source_digest:
        row.delete()
        return ReservedField("stale")
    text = getattr(current, lease.field)
    source_lang = source_for_target(lease.field, text, lease.target_locale)
    if not source_lang:
        _terminal(row, Row.State.ORIGINAL)
        return ReservedField("original")
    budget, _ = Budget.objects.get_or_create(scope=BUDGET_SCOPE, day=_utc_day(now))
    budget = Budget.objects.select_for_update().get(pk=budget.pk)
    # Budget row waits may outlive the claim or roll across a UTC day.
    fresh = clock()
    if not _matches(row, lease, fresh) or _utc_day(fresh) != budget.day:
        return ReservedField("stale")
    current = _current(lease.listing_id)
    if not current or current.source_digest != lease.source_digest:
        row.delete()
        return ReservedField("stale")
    units = _reservation_units(text)
    if budget.reserved_units + units > daily_cap:
        # No provider call and no provider attempt taken. Wait until next
        # day regardless of public traffic and preserve prior charge count.
        row.attempts -= 1
        _terminal(row, Row.State.RETRY, due=_next_day(fresh))
        return ReservedField("budget")
    budget.reserved_units += units
    budget.save(update_fields=["reserved_units"])
    row.reserved_units_in_lease = units
    row.save(update_fields=["reserved_units_in_lease", "updated_at"])
    return ReservedField("reserved", text, source_lang)


@transaction.atomic
def complete(
    lease: Lease, *, outcome: str, translated_text: str | None, now=None
) -> bool:
    """Reject stale/replaced/retired workers before writing derived data."""
    clock = (lambda: now) if now is not None else timezone.now
    if not _locked_listing(lease.listing_id):
        return False
    row = Row.objects.select_for_update().filter(pk=lease.row_id).first()
    now = clock()
    if not _matches(row, lease, now) or not row.reserved_units_in_lease:
        return False
    current = _current(lease.listing_id)
    if not current or current.source_digest != lease.source_digest:
        row.delete()
        return False
    if outcome == "translated" and valid_display_text(
        lease.field, getattr(current, lease.field), translated_text
    ):
        _terminal(row, Row.State.TRANSLATED, text=translated_text)
    elif outcome == "retry" and row.attempts < MAX_ATTEMPTS:
        _terminal(
            row,
            Row.State.RETRY,
            due=now + timedelta(seconds=RETRY_SECONDS * row.attempts),
        )
    else:
        _terminal(row, Row.State.ORIGINAL)
    return True


def purge_nonpublic(*, limit=100) -> int:
    """Bounded storage cleanup of private/removed/suspended listings.

    Integrate into normal deletion/erasure/suspension paths in production,
    plus a periodic sweep for changes across related account/category rows.
    Scope checks on every read/claim/reservation/commit deny visibility even
    before this cleanup runs.
    """
    if not 1 <= limit <= 500:
        raise ValueError("Invalid purge batch size")
    candidates = list(
        Row.objects.annotate(
            visible=Exists(_bounded_public().filter(pk=OuterRef("listing_id")))
        )
        .filter(visible=False)
        .order_by("pk")
        .values("pk", "listing_id")[:limit]
    )
    count = 0
    for candidate in candidates:
        with transaction.atomic():
            if not _locked_listing(candidate["listing_id"], skip_locked=True):
                continue
            row = (
                Row.objects.select_for_update(skip_locked=True)
                .filter(pk=candidate["pk"])
                .first()
            )
            if row and _current(candidate["listing_id"]) is None:
                row.delete()
                count += 1
    return count


@transaction.atomic
def invalidate_listing_translations(listing_id):
    """Erase obsolete derivatives without touching a newer valid revision."""
    if not _locked_listing(listing_id):
        return
    current = _current(listing_id)
    rows = Row.objects.filter(listing_id=listing_id)
    if current:
        rows = rows.exclude(source_digest=current.source_digest)
    rows.delete()
