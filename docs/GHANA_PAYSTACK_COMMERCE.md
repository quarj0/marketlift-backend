# Ghana Paystack commerce — deployment and test checklist

Marketlift routes marketplace commerce by **seller country**. Brazil remains on Stripe and Ghana uses Paystack, sharing the existing Marketlift order, shipment, ledger, buyer protection, dispute and notification workflows.

## Required Coolify development environment

Keep the existing Brazil Stripe variables unchanged. Set the following in the **development backend**:

```dotenv
MARKETLIFT_COMMERCE_ENABLED=true
MARKETLIFT_GH_COMMERCE_ENABLED=true
MARKETLIFT_PAYMENTS_ENABLED=true
PAYSTACK_SECRET_KEY=sk_test_REPLACE_WITH_REAL_KEY
PAYSTACK_PUBLIC_KEY=pk_test_REPLACE_WITH_REAL_KEY
# Keep the existing PAYSTACK_CALLBACK_URL already used for seller plan billing
DIDIT_GH_WORKFLOW_ID=REPLACE_WITH_ACTUAL_WORKFLOW_ID
```

Do not paste an API key into a frontend NEXT_PUBLIC variable. `PAYSTACK_CALLBACK_URL` is the existing service-billing callback configuration; marketplace checkout itself sends a verified return URL to the order list. Leave `MARKETLIFT_COMMERCE_PROVIDER=stripe` for Brazil. Enable Ghana in **Admin → Markets** and select `paystack` for billing, `didit` for identity. Configure country-specific plans and prices there.

Share the **same** Redis and Paystack secret with the Celery worker. Celery Beat schedules verification and settlement release; do not run two Beat instances. The Paystack Dashboard needs the signed webhook:

```text
https://api-dev.marketlift.com.br/api/v1/webhooks/paystack/
```

The same endpoint processes service payments and marketplace charges/transfers/refunds. Paystack signs the raw payload using HMAC-SHA512; Marketlift verifies it before queueing any event. Production callback: `https://api.marketlift.com.br/api/v1/webhooks/paystack/`.

Apply the new migration and check the backend after deploying:

```bash
uv run python manage.py migrate --noinput
uv run python manage.py check
uv run python manage.py makemigrations --check --dry-run
uv run python manage.py test payments.tests_ghana_marketplace payments.tests_paystack payments.tests_stripe_commerce commerce.tests_flags verifications.tests_ghana_didit
```

## Verification safety

The **reusable Didit link** (`/u/...`) is not the API workflow ID. Use `DIDIT_GH_WORKFLOW_ID` from Didit's console, so each Marketlift seller gets a distinct verified server-owned session with the expected Ghana document country `GHA` and secure callback.

**Do not use the Ghana seller-money launch flag in production until the NIA identity-compliance requirement is resolved.** Didit currently documents OCR, card document and selfie/liveness checks for Ghana; its standard Ghana workflow does not establish an authoritative NIA registry biometric match. The present backend correctly keeps such a result **under review**, not automatically approved, and does not grant Tier 2/withdrawal rights from that evidence alone. `MARKETLIFT_GH_IDENTITY_LIVE_ENABLED=false` remains the default production safety gate. A flag alone must never replace authoritative evidence.

## Transaction rules to verify in Paystack test mode

- **Buyer checkout:** Ghana seller with a verified **test** identity + active Paystack test recipient; buyers pay in **GHS** by card or Mobile Money; stock is reserved once per idempotency key.
- **Charges:** Browser callback does not mark paid. Signed webhook triggers a separate Paystack verify call, matching order reference, buyer email, amount in pesewas, and GHS before changing status.
- **Fulfillment:** Seller marks processing/shipping, buyer/rider confirms receipt, seller balance stays protected until the buyer protection window expires.
- **Withdrawal:** Available funds transfer to Ghana bank or Mobile Money. `transfer.pending` or `otp` is not paid. Only confirmed success marks settlements paid and creates ledger entries. Missing webhook is recovered through scheduled verification.
- **Refund:** Resolution first holds funds and requests an asynchronous Paystack refund; the dispute is resolved for the buyer only after `refund.processed`, with matching refund reference and amount. Failures leave funds blocked.
- **Chargebacks:** Payment dispute blocks the settlement; if already paid, it remains a financial recovery case.
- **Separation:** Brazil Stripe checkout, recipient capabilities, Pix/card methods and BRL reporting remain unchanged.

Avoid production tests with actual sellers until Paystack confirms marketplace money holding / merchant contract, refund fee treatment, compliance approval, sufficient platform balance, and transfer limits.
