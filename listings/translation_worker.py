"""Bounded background worker, no configured external provider."""

from .translation_policy import interpret_provider_field
from .translation_store import claim_next, reserve_and_load, complete


def process_one(*, enabled, engine_revision, daily_cap, provider=None):
    if not enabled or provider is None:
        return False
    lease = claim_next(enabled=True, engine_revision=engine_revision)
    if lease is None:
        return False
    reservation = reserve_and_load(lease, daily_cap=daily_cap, enabled=True)
    if reservation.status != "reserved" or reservation.text is None:
        return True
    try:
        # Production adapter must enforce a short bounded timeout and fixed
        # configured endpoint. No credentials or content in exceptions/logs.
        response = provider(
            reservation.text, reservation.source_lang, lease.target_locale
        )
        outcome, translated = interpret_provider_field(
            lease.field, reservation.text, lease.target_locale, response
        )
    except Exception:
        outcome, translated = "retry", None
    complete(lease, outcome=outcome, translated_text=translated)
    return True
