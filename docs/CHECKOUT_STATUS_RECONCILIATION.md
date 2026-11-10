# Marketplace checkout status reconciliation

Marketlift orders must follow the actual payment provider outcome, not the
return URL or an elapsed timer alone. A completed Stripe Checkout Session with
`payment_status=unpaid` (e.g. asynchronous Pix) remains pending until paid
or conclusively expired. Ghana Paystack charges are reconciled by reference
with currency, amount and payer checks.

## What changed

- Missed Stripe checkout webhooks: retrieve the Checkout Session from Stripe;
  confirm the session ID, Marketlift order ID/reference, total, currency and
  buyer before approving the order. Approved payments create the existing
  settlement and ledger entries.
- Expired Stripe sessions: mark payment cancelled, order cancelled, restore
  reserved inventory once, block the settlement and clear stale checkout links.
- Ghana Paystack payments: continue to use the verified transaction endpoint.
  Final failed/abandoned charges take the same safe terminal path.
- Legacy records: if a past webhook marked payment failed/cancelled but left
  the order pending, repair the order and settlement *without* restoring stock
  again (legacy webhook may already have returned it). Audit historical
  inventory separately if necessary.
- Buyer order page: a logged-in buyer may explicitly refresh their own order
  via `refreshMyOrderPayment`; requests are throttled in shared cache. Stripe
  expired links stop being offered even before background reconciliation runs.

Unknown remote states, unavailable provider APIs, or sessions with inconsistent
amounts/references **do not** trigger order cancellation or buyer payment
approval. They require retry or financial review.

## Deploy on development first

1. Deploy the backend `dev` branch.
2. Run checks/tests:

```bash
uv run python manage.py check
uv run python manage.py test \
  payments.tests_checkout_reconciliation \
  payments.tests_ghana_marketplace \
  payments.tests_stripe_commerce \
  accounts.tests_partial_profile
```

3. Restart **both** the Celery worker and the single Celery beat scheduler.
   The new `payments.tasks.reconcile_pending_commerce_checkouts` runs every
   180 seconds and processes a bounded, rotating batch. No new environment
   variables or database migrations are needed.
4. Test a Stripe checkout that is still open (must stay pending), a Stripe
   checkout that has expired (must cancel), one that was paid but had its
   webhook delayed (must become paid), and both successful and failed Ghana
   Paystack payments. Check the order page after selecting **Check payment
   status**.
5. If the task reports `uncertain`, inspect logs for
   `checkout_reconciliation_unavailable`; never convert uncertain provider
   results into automatic cancellations.

Account profile country selection is independent of the header's temporary
market selector. Buyers may switch to an enabled market and their read-only
settings currency follows the saved country. Existing seller accounts are
market-bound and must be migrated by support; silently changing a seller's
country would corrupt country-specific verification and payout mappings.
