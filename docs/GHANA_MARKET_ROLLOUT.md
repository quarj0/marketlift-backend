# Ghana marketplace development rollout

Ghana reuses the existing Marketlift listings, categories, moderation, messaging,
seller plans, online-sales policy, order lifecycle, disputes, and buyer-protection
logic. Only locale-specific payment, payout, address and identity adapters differ.

## Paystack (not Stripe Connect)

- Seller plans and promotion charges already use Paystack's existing service
  payments module. Its webhook remains `/api/v1/payments/webhooks/paystack/`.
- Buyer checkout uses `card` or `mobile_money` and charges **GHS pesewas**.
- Marketplace checkout uses the same signed Paystack webhook, with distinct
  CommercePayment records and authoritative Paystack verification.
- Seller payout recipients use bank `ghipss` or `mobile_money` Paystack
  Transfer Recipient APIs. Payout initiation is **not** payout confirmation.
  Funds are marked sent only after verifying Paystack's final transfer status.
- Checkout and withdrawals remain gated separately from plans/promotions,
  so incomplete payouts do not inadvertently enable buyer checkout.
- Refunds/chargebacks require verified settlement reconciliation before live
  online checkout can be approved; the current Ghana refund handler rejects
  automatic completion rather than prematurely crediting the buyer.

## Didit Ghana verification

- Ghana Tier 1 collects explicit consent, legal name, birth date, and Ghana
  Card PIN. The PIN is formatted and stored as a keyed digest and mask, never
  full plaintext or scanned images in Marketlift.
- Tier 2 uses the **same Didit API and signed webhook integration** as Brazil,
  but a separate Ghana-configured Didit hosted workflow, with the expected
  identity country `GHA` and a liveness/face match.
- Didit's current Ghana offering does NOT provide NIA IVSP authoritative
  biometric registry verification. In accordance with the NIA's 2026 rules,
  a Didit-only document/face match MUST remain under review and **must never
  issue a live verified seller / payment grant** until an authorized matching
  path is available.
- A Ghana live-launch identity hold is deliberate. Do not bypass it by
  toggling feature flags, changing database verification status or using mock
  Didit decisions. The dev sandbox is for technical testing only.

References:
- NIA announcement: https://nia.gov.gh/government-makes-biometric-verification-mandatory-for-ghana-card-verification-under-new-l-i-2523/
- Didit Ghana: https://didit.me/solutions/countries/ghana/
- Paystack transfers: https://paystack.com/docs/transfers/single-transfers/

## Development environment

Configure both Django backend and Celery worker/Beat with the existing shared
Redis broker, Paystack service credentials and Didit secrets.

```dotenv
MARKETLIFT_ENV=development
MARKETLIFT_MARKET_CODE=BR
MARKETLIFT_ENABLED_MARKETS=BR,GH
MARKETLIFT_PAYMENTS_ENABLED=true
PAYSTACK_SECRET_KEY=<test-secret>
PAYSTACK_PUBLIC_KEY=<test-public>
PAYSTACK_CALLBACK_URL=https://dev.marketlift.com.br/account/payments
MARKETLIFT_IDENTITY_VERIFICATION_ENABLED=true
DIDIT_API_KEY=<sandbox-key>
DIDIT_WEBHOOK_SECRET=<signed-webhook-secret>
DIDIT_TIER2_WORKFLOW_ID=<existing-brazil-workflow>
DIDIT_GH_WORKFLOW_ID=<ghana-hosted-workflow>
DIDIT_ENVIRONMENT=sandbox
MARKETLIFT_GH_COMMERCE_ENABLED=false
MARKETLIFT_GH_TRANSFERS_ENABLED=false
```

The public API and frontend may expose Ghana as a **development preview** when
Admin → Markets enables GH and selects identity provider `didit`, provider
`paystack`, and the method list `card,mobile_money`. Ghana commercial launch
readiness stays blocked until identity verification and financial reliability
requirements are met. Configure GHS seller-plan/promotion prices in Admin.

**Never** point Paystack sandbox testing at a live financial account or use
a sandbox Didit result to grant a production badge.

## Verification commands

```bash
uv run python manage.py migrate --noinput
uv run python manage.py check
uv run python manage.py makemigrations --check --dry-run
uv run python manage.py test \
  commerce.tests_ghana_paystack \
  verifications.tests_ghana_didit \
  commerce.tests_flags \
  commerce.tests_recipient_onboarding \
  verifications.tests_didit \
  platform_settings.tests_markets
```

Then test Paystack charge and transfer callbacks against the isolated dev DB
with test keys; verify duplicate webhook delivery, failed checkout, refund,
dispute, payment capture, and seller withdrawal reconciliation. Financial
capability gates stay disabled until these live sandbox checks complete.

Deploy backend `dev`, then frontend `dev` in Coolify, not `master`.
