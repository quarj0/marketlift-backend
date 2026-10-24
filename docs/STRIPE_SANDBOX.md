# Stripe sandbox verification — Brazil (BRL)

Marketlift has **two independent** Stripe uses:

1. **Buyer-to-seller checkout:** Stripe Connect (separate charges and delayed
   transfers), `/api/v1/webhooks/stripe/` and
   `/api/v1/webhooks/stripe/connect/`.
2. **Seller billing:** one-time hosted Checkout for an individual paid plan
   term or listing promotion, `/api/v1/webhooks/stripe/billing/`.
   Seller plans currently **do not auto-renew**; Marketlift manages periods
   after each successfully verified one-time purchase.

## Prerequisites

Use a **separate staging database, test-mode Stripe credentials, a staging
backend and staging storefront**. Do not point tests at live listings or the
production database, and never commit Stripe keys.

Set in the **Django backend's** environment (not Cloudflare's browser-exposed
variables):

```env
STRIPE_SECRET_KEY=sk_test_REPLACE
STRIPE_WEBHOOK_SECRET=whsec_SEPARATE_BUYER_DESTINATION
STRIPE_CONNECT_WEBHOOK_SECRET=whsec_SEPARATE_ACCOUNTS_V2_THIN_DESTINATION
STRIPE_BILLING_WEBHOOK_SECRET=whsec_SEPARATE_BILLING_DESTINATION
MARKETLIFT_FRONTEND_URL=https://YOUR_STAGING_STOREFRONT
MARKETLIFT_PAYMENTS_ENABLED=false
MARKETLIFT_COMMERCE_ENABLED=false
```

Billing webhook is a dedicated **snapshot-event** destination containing
`checkout.session.completed`, `checkout.session.async_payment_succeeded`,
`checkout.session.async_payment_failed`, `checkout.session.expired`, and
`charge.refunded`. It must be signed by the **billing destination's** secret,
not by the Connect thin-event secret.

For buyer commerce, configure the existing *separate* Stripe Checkout snapshot
and Accounts v2 thin event destinations. The corresponding keys must be for
the same test-mode Stripe account.

## Local automated checks

```bash
uv run python manage.py check
uv run python manage.py test payments.tests_stripe_billing payments.tests_stripe_commerce
uv run python manage.py test payments.tests payments.tests_paystack
```

## Manual sandbox — seller plan

1. In Admin → Markets → Brazil, select **Stripe** and the **card** method.
2. Configure explicit, positive **BRL** monthly and yearly prices for each
   active paid seller plan and a BRL price for each active promotion.
3. Verify the separate billing webhook signs events correctly. Only in
   **staging**, turn on `MARKETLIFT_PAYMENTS_ENABLED=true`.
4. Log in as a test Brazil seller, go to `/selling/plan`, choose a paid plan,
   proceed to `/selling/checkout`, and pay with a Stripe test card. Confirm
   the provider-hosted page is `checkout.stripe.com`.
5. Check `/selling/payments` for a **paid** receipt, active plan, correct
   entitlement period, exact BRL amount, and a single subscription for duplicate
   Stripe event delivery.
6. Repeat with a promotion; ensure activation happens once and only when the
   payment is actually paid.
7. Test failed, expired and refunded events. Refunds trigger **finance review**
   rather than silently revoking any already-active seller entitlement.

## Manual sandbox — buyer item checkout

1. Only in staging, configure Stripe Accounts v2 seller recipient onboarding
   and test all required seller capabilities until eligible payouts are enabled.
2. Verify shipping/pickup settings, stock quantity and category commerce policy.
3. Turn on `MARKETLIFT_COMMERCE_ENABLED=true` in staging after webhook
   signatures/keys have been verified.
4. Using **distinct** buyer and seller accounts, open an eligible listing,
   purchase via `/checkout/<listing-id>`, and confirm hosted Stripe payment.
5. Check signed events, order creation, stock reservation, settlement holding,
   delivery confirmation, buyer protection release, and final seller transfer.
6. Verify retries cannot create duplicate orders/transfers; test cancellation,
   chargeback and refund cases against the sandbox.

**Never** enable the production feature flags based solely on passing build/CI:
one successful real Stripe **test-mode transaction** and signed webhook plus
the corresponding verified backend entitlements are required for each flow.

## Deployment order

1. Merge and deploy the backend admin catalog (if not already deployed).
2. Merge and deploy this seller billing backend (flags stay **false**).
3. Merge the admin pricing UI and Stripe gateway selector.
4. Merge marketplace seller checkout support.
5. Enter BRL business prices manually; set up webhook destinations/secrets.
6. Test staging end to end, then plan separately approved production enablement.
