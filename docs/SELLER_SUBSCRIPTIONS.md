# Stripe seller subscriptions

Brazilian paid seller plans use Stripe-hosted card subscriptions with automatic
monthly or yearly renewal. This is platform billing, separate from buyer checkout
and Stripe Connect seller payouts. Neither seller payment identity verification
nor a Connect recipient account is required to buy a platform plan.

## Seller flow

- Compare country-specific monthly/yearly prices and existing plan benefits.
- Explicitly consent to recurring billing before opening Stripe Checkout. The
  backend also requires consent and records its timestamp on the payment.
- Stripe handles card details, authentication and future renewals. Marketlift
  never receives raw card data.
- Only paid provider invoices grant access. Stripe billing periods are the source
  of truth; return URLs do not activate plans.
- Existing subscribers change plan/interval, update cards and view invoices in
  Stripe's billing portal. Plan changes use Stripe's proration preview and invoice
  confirmation flow. The application does not create a second subscription.
- Cancellation takes effect at period end. Sellers retain paid benefits until the
  paid period ends and can undo scheduled cancellation before then.
- Failed renewal does not grant a new period. Previously paid access continues
  only through its existing deadline, then Free limits apply. Card/invoice recovery
  is available through Stripe billing management.
- Annual subscribers receive the advertised monthly promotion credits. Credits
  reset each month, do not roll over, and cannot refresh twice in the same month.
- Billing history records each paid invoice once and links to Stripe invoices.
  Pending checkouts are confirmed automatically from Stripe.

Existing listings are not deleted when a subscription ends. New publications are
checked against the effective plan's listing limit. Legacy prepaid subscriptions
remain manageable and expire according to their existing paid periods.

## Deployment

Apply the committed payment/subscription/platform-settings migrations before
starting the updated backend. The Brazil migration changes an existing Mercado
Pago billing selection to Stripe/card; intentional disabled/mock settings are
preserved. The global payment launch flag is not enabled by this migration.

Configure `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`,
`MARKETLIFT_FRONTEND_URL`, and `MARKETLIFT_PAYMENTS_ENABLED`. Brazilian billing
must select Stripe/card in market settings, with positive monthly/yearly prices
for every active paid plan. The admin market page now offers Stripe for Brazil.
Readiness remains false when required credentials, methods or prices are missing.

The existing snapshot destination `/api/v1/webhooks/stripe/` must receive:

- `checkout.session.completed`, `checkout.session.async_payment_succeeded`,
  `checkout.session.async_payment_failed`, `checkout.session.expired`
- `invoice.paid`, `invoice.payment_failed`
- `customer.subscription.created`, `customer.subscription.updated`,
  `customer.subscription.deleted`

This destination still handles marketplace payment/transfer events. Keep the
existing separate thin Connect destination and its signing secret unchanged.
Billing events use a separate idempotency namespace and reconcile current Stripe
snapshots so late events cannot restore stale subscription state.

Run the existing Celery beat/worker subscription maintenance task. It reconciles
recurring subscriptions before expiring access, recovering missed webhooks.
Stripe-hosted billing portal configuration and recurring prices are created by the
backend; prices are specific to plan, currency, interval and configured amount.

Deploy the backend before marketplace/admin clients because they request new
subscription management fields and mutations. Verify in Stripe test mode with
an initial card purchase, a renewal (Stripe test clock), a failed renewal and
recovery, a plan/interval change with proration, cancellation and resume. No live
subscription or production deployment is created by local regression tests.

### Existing staging database repair

`platform_settings.0007_staging_brazil_billing_catalog` repairs the earlier dev
rollout where Brazil was explicitly disabled and the catalog was seeded after
market-price tables were created. It runs only in `staging`, with payments already
enabled and Stripe test credentials plus a webhook secret present. It selects
Stripe/card for Brazil and fills absent BRL plan/promotion rows from the existing
Brazil catalog. Custom and inactive price rows, global flags, other countries,
production and live-key environments are not overwritten.

If GitHub reports a failed account payment or Actions spending-limit issue before
a runner starts, CI cannot queue Coolify. Resolve GitHub account billing or deploy
the locally verified `dev` commit from the separate Coolify development app. The
new release must run migrations before these database repairs become visible.

### Promotion checkout recovery and visibility

Promotions use one-time Stripe Checkout payments. Both signed
`checkout.session.*` and `payment_intent.*` events carrying the platform billing
payment metadata reconcile the original Checkout session. Redirects alone never
mark a payment paid: its provider status, currency and amount are validated, and
repeated events create only one activation.

The seller listing return page refreshes the `promotionPayment` from Stripe.
Opening payment history also checks up to ten pending Stripe checkouts that
already have a provider session. Pending history rows update automatically;
there are no manual payment retry or status-refresh controls. Existing
paid purchases stuck pending can therefore recover without purchasing again.
The scheduled reconciliation task skips individual provider failures so one stale
checkout cannot block unrelated purchases.

Featured, Top of Search, Urgent and Homepage Featured badges are returned from
active server-side promotions. Expired, cancelled and future activations have no
effect. Homepage Featured listings are prioritized in the market's homepage feed;
regular Featured listings remain eligible. Search boosts apply to Featured and
Top of Search under relevance ordering, preserving explicit user-selected sorts.

Deploy backend and marketplace `dev` changes. Older listing APIs remain readable
during the rollout; Top of Search and Homepage Featured GraphQL badges become
available once the backend is deployed. No new database migration is required.

### Billing timeouts and failed checkout diagnostics

Billing API requests have a 45-second browser deadline because a first checkout
can create a customer, product, price and Checkout session in sequence. The
backend Stripe client uses a 3-second connection timeout, a 6-second read timeout
and no automatic network retries. A definite Stripe rejection is recorded as
failed. An ambiguous timeout remains pending for signed webhooks and read-only
reconciliation; it must never be presented as confirmed success or failure.
Successful reconciliation clears an earlier checkout failure message. Payment
history updates automatically while confirmation is pending. Checkout, billing
history and promotion returns show terminal results without retry/refresh
buttons. A pending status check never creates a Checkout session.
If reconciliation confirms an existing subscription while rejecting a second
purchase, the confirmed payment and subscription are committed before the
validation error is returned.

Stripe billing failures log the SDK operation, exception type, HTTP status,
provider error code, parameter name and Stripe request ID. Raw provider messages,
request payloads and customer data are excluded. For a repeated billing error,
use the request ID to inspect the corresponding request in the Stripe Dashboard.
Do not assume `asyncio.CancelledError` identifies a provider failure: it can also
mean the browser disconnected or reached its request deadline.

The liveness endpoint can return 200 while `/api/v1/ready/` returns 503. Check the
individual readiness results, including realtime. If only realtime fails, run
`python manage.py deployment_diagnostics` inside the deployed backend and inspect
`readiness check=realtime error_type=...` in service logs. Check that
`CHANNEL_REDIS_URL` targets the intended Redis service and that its credentials,
TLS configuration and Channels commands are supported. A passing Django cache
check alone does not verify the channel layer. Preserve the failing readiness
result until the channel round trip actually succeeds.

### Automatic confirmation and lost session IDs

The initial Pay action is protected against duplicate submissions. After that
action, the browser checks pending payments automatically and stops checking
after a terminal result. A failed status request is a connection problem, not
evidence of a failed charge. Stripe remains authoritative.

When an earlier response lost its Checkout session ID, reconciliation reads up
to 100 recent Checkout sessions for the existing billing customer and requires
the customer ID, Marketlift payment metadata and reference to match. It never
creates a customer or checkout while checking status. No match remains pending.
Signed async checkout failure events mark the payment failed after reconciliation;
a stale failure cannot override a currently paid provider snapshot. Terminal
payments cannot be reopened by a later pending snapshot.

### Increased active listing allowances

The standard Marketlift plans permit 15 Free, 50 Basic, 200 Pro and 600 Business
active listings. Existing monthly/yearly prices, market-specific prices,
promotion allocations, subscription periods and payment configuration are
unchanged. A seller's effective plan remains authoritative; deleted listings no
longer occupy a slot. Paid subscriptions receive the new allowance without a
new checkout or renewal.

The release migration `subscriptions.0005_raise_listing_allowances` raises the
four standard catalog allowances in place, preserves higher explicitly granted
limits, updates exact quota labels and records a system audit event for changes.
It does not remove any listing or lower a granted allowance on rollback. A fresh
`seed_marketplace_domain` creates missing plans with the new allowances and never
resets an existing seller plan's commercial configuration. Do not run the broad
seed command as a substitute for applying the migration to a deployed database.

Public seller storefronts may use the existing scoped GraphQL listings query
with bounded pages of up to 100 and newest sorting, which orders by timestamp
and ID. A 600-listing catalogue therefore fits in six 100-item pages rather
than changing the global response limit. The backend filters drafts, deleted
listings, inactive categories and suspended sellers from public results.
