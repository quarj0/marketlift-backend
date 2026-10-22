# Marketlift payment verification (no production charges)

There are **two independent** payment systems:

| Market | Feature | Gateway | Production status |
| --- | --- | --- | --- |
| Brazil (BR/BRL) | Buyer purchases from checkout-enabled sellers | Stripe Checkout + Connect | Enabled only when `MARKETLIFT_COMMERCE_ENABLED=true` and Stripe keys/webhook secrets exist |
| Ghana (GH/GHS) | Seller subscription and listing promotions | Paystack | Enabled only when `MARKETLIFT_PAYMENTS_ENABLED=true` and Paystack is configured |
| Brazil (BR/BRL) | Seller subscription/promotions | None | **Disabled** after Mercado Pago retirement; do not show Paystack checkout to BR users |

## Configuration preflight — safe to run in backend runtime

The following reports whether credentials are present **without printing their values**:

```bash
python - <<'PY'
import os
names = (
    "MARKETLIFT_COMMERCE_ENABLED",
    "MARKETLIFT_COMMERCE_PROVIDER",
    "STRIPE_SECRET_KEY",
    "STRIPE_WEBHOOK_SECRET",
    "STRIPE_CONNECT_WEBHOOK_SECRET",
    "MARKETLIFT_PAYMENTS_ENABLED",
    "PAYSTACK_SECRET_KEY",
)
for name in names:
    value = os.environ.get(name, "")
    if "SECRET" in name or name.endswith("_KEY"):
        state = "configured" if value else "MISSING"
        if name in {"STRIPE_SECRET_KEY", "PAYSTACK_SECRET_KEY"} and value:
            state += " (test mode)" if value.startswith("sk_test_") else " (LIVE/unknown mode)"
    else:
        state = value or "(unset)"
    print(f"{name}: {state}")
PY
```

For any **Stripe sandbox** test use `sk_test_` keys, Stripe test-mode webhook signing secrets, a separate test seller/buyer, and an isolated staging database. Do **not** enable sandbox checkout against the production order database.

### Stripe buyer checkout — staging only

1. Set `MARKETLIFT_COMMERCE_ENABLED=true`, `MARKETLIFT_COMMERCE_PROVIDER=stripe`, `STRIPE_SECRET_KEY=sk_test_...`, and test-mode webhook signing secrets.
2. Configure Stripe webhooks to POST to staging `/api/v1/webhooks/stripe/` and `/api/v1/webhooks/stripe/connect/`.
3. Activate a Brazilian seller's Stripe Connect test account. Check its recipient transfer capability is active and its requirements are cleared.
4. Configure an **enabled** commerce category, a verified seller, and a published listing with positive fixed price, available stock, and pickup or another permitted fulfillment method.
5. Verify `listingCommerce.reasons` is empty before trying checkout. A published listing alone does not enable checkout.
6. Use a different test buyer to initiate Stripe Checkout. Test both card and Pix separately; Pix requires Stripe account eligibility and BRL.
7. Confirm webhook signature verification, idempotency, exactly-once stock reduction, order state transitions and **no seller payout before delivery/protection release**. Test declined card, expired checkout, duplicate webhook and invalid webhook signature.
8. Verify return from hosted checkout on both regular Safari and iOS Home Screen PWA. Do not infer successful payment merely from a browser return URL; the verified server webhook is authoritative.

### Paystack seller plans — staging Ghana only

1. Set `MARKETLIFT_PAYMENTS_ENABLED=true`, `PAYSTACK_SECRET_KEY=sk_test_...` and use a GH seller and a paid plan.
2. Configure the Paystack test webhook to staging `/api/v1/webhooks/paystack/`.
3. Test card and supported mobile-money checkout, success and failure webhooks, signature checks, repeated webhook delivery, and duplicate idempotency keys.
4. Verify subscription activation happens only after server-verified payment.
5. Test Brazil explicitly returns payment-disabled; do not silently route BRL charges through Paystack.

**Release gate:** Pass backend tests, migrations, callback/webhook validation and a human-reviewed sandbox payment before making any payment configuration live.
