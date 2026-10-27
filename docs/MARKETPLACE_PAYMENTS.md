# Marketplace checkout and seller payments

Checkout eligibility is determined by the backend category policy. An explicit
policy on the category wins; otherwise the closest explicit ancestor policy is
used. When no administrator policy exists, electronics, computers, fashion and
home/furniture/appliances categories (including descendants) allow optional
checkout. Other categories retain the classified-only fallback. Vehicles,
property, services and jobs therefore stay classified unless an administrator
explicitly changes their policy.

A classified ad connects buyers and sellers through chat to arrange the sale.
It does not provide Marketlift checkout or purchase protection. The online sales
page includes expandable information explaining this distinction.

Category eligibility alone does not make a listing purchasable. The seller must
complete the required identity checks, activate Stripe Connect, enable checkout,
set a positive price and stock, and select an allowed fulfillment method. The
`sellerCheckoutEnabled` API field records the seller's saved choice independently
of the effective `checkoutEnabled` readiness result.

Brazil seller setup exposes both existing Didit stages: CPF/name/date-of-birth
verification for the seller badge, then document/liveness verification for
payment eligibility. Each stage requires explicit consent. Pending hosted
checks can be resumed and their results refreshed. Marketlift reuses the current
Tier 2 approval when gating online-payment activation; it does not start a second
Didit verification or transmit raw CPF or biometrics to the payout provider.
The payout provider may still require independent financial-compliance checks.
Stripe Connect onboarding remains separate if Stripe requires additional details.

Buyers can resume a pending Stripe-hosted checkout from My orders. The orders
screen refreshes while payment is pending. Only HTTPS checkout.stripe.com URLs
are offered. Payment approval continues to depend on authenticated provider
webhooks, never a browser redirect.

Existing backend flows cover protected settlement after delivery, disputes,
refunds and delayed transfers to connected seller accounts. The frontend now
explains refunded orders and distinguishes identity verification from Stripe
activation.

## Release verification

New connected accounts request only `configuration.recipient.capabilities.stripe_balance.stripe_transfers` first.
If Stripe explicitly returns `capability_not_available_without_other_capability`,
the adapter retries with merchant/card-payment capability using the original
versioned idempotency key, avoiding conflicts from changing request parameters.
The host onboarding link requests only configurations present on that account.
Existing connected account mappings and their requirements are preserved.
Buyer charges remain on Marketlift's platform account and seller transfers
still wait for the protected delivery settlement workflow.

Seller payment activation uses a 30-second browser deadline. Its Accounts v2
create/retrieve and Account Link calls use a separate SDK client with 3-second
connect and 6-second read timeouts and no automatic network retries. Account
creation retains the seller-scoped idempotency key for a manual retry. Other
commerce requests retain their existing SDK retry policy.

For activation failures, backend logs record `Stripe request failed` with the
operation (`create_account`, `retrieve_account`, `create_account_link`), HTTP status,
sanitized provider error code and retryable flag. Payloads, keys, account IDs and
raw provider error messages are excluded from these diagnostic entries. A Django
`CancelledError` alone does not identify a provider failure; correlate it with
these entries or the provider's API request logs in the matching test/live mode.

Deploy the backend before the frontend because the frontend requests the new
`mySellerPayoutSetupOptions` GraphQL field, as well as `sellerCheckoutEnabled`.
This change requires no database migration.
Explicit existing category policies remain authoritative; an intentional disabled
policy must be reviewed separately in the admin console.

Before declaring live checkout ready, verify the existing commerce launch flag,
Stripe secret and both webhook secrets, Didit details/payment configuration,
worker schedules for settlement release, and a provider test-mode purchase from
checkout through delivery, refund and payout. No live provider transaction or
production deployment is performed by the local regression tests.

Regression commands:

```sh
python manage.py test payments commerce.tests_flags commerce.tests_category_policy verifications --noinput
```

Frontend checks run in the marketplace repository:

```sh
pnpm typecheck
pnpm exec playwright test tests/payment-setup.spec.ts tests/commerce-checkout-gating.spec.ts tests/stripe-checkout-url.spec.ts
```
