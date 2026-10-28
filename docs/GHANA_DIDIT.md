# Ghana: Didit seller identity verification

Marketlift already has a country-aware Didit hosted Tier 1/Tier 2 workflow for Ghana, separate from its Brazilian CPF workflow. The seller's country is `GH`, and the session's `expected_details.id_country` is `GHA`.

## Linking the Ghana workflow

The public `https://verify.didit.me/u/...` link is a *reusable workflow entry URL*, **not** the per-seller session URL or the workflow ID required by the API.

1. In the Didit business console, open the Ghana-capable workflow behind your reusable link. Verify that it includes the appropriate Ghana Card, document, selfie and liveness checks.
2. Copy the actual **workflow ID** from the Didit console. Configure the **development backend** with it as `DIDIT_GH_WORKFLOW_ID` (not the `/u/...` URL).
3. Existing `DIDIT_API_KEY`, `DIDIT_ENVIRONMENT` and `DIDIT_WEBHOOK_SECRET` must correspond to the application/environment that owns the workflow. Keep the existing Brazil `DIDIT_TIER2_WORKFLOW_ID` unchanged.
4. In Marketlift Admin → Markets → Ghana, select `didit` as identity provider and ensure Ghana is enabled for development.
5. Marketlift creates **one backend-owned session per seller** via Didit `POST /v3/session/`; its `vendor_data` refers to the specific verification attempt. The signed webhook and backend session refresh are the source of truth—never authorize a seller merely because their browser returned from Didit.

Example development configuration (values are illustrative):

```dotenv
MARKETLIFT_MARKET_CODE=GH
MARKETLIFT_ENABLED_MARKET_CODES=BR,GH
MARKETLIFT_IDENTITY_VERIFICATION_ENABLED=true
DIDIT_API_KEY=<existing-didit-api-key>
DIDIT_ENVIRONMENT=live
DIDIT_GH_WORKFLOW_ID=<actual-ghana-workflow-id>
DIDIT_WEBHOOK_SECRET=<matching-webhook-secret>
```

**Do not set `MARKETLIFT_GH_IDENTITY_LIVE_ENABLED=true` to bypass outstanding legal review.** The flag is an explicit production compliance launch gate, not a replacement for source-of-truth Ghana Card verification. In the current Ghana path an approved Didit document + selfie/liveness result is held as `Under review` and does **not** automatically grant Tier 2 verified/payout eligibility. This is deliberate, because document/selfie validation is not proof of an authorized real-time NIA biometric identity match. The current NIA requirements must be resolved with Didit/NIA before enabling automated Ghana approval.

Reference: NIA, *Government Makes Biometric Verification Mandatory For Ghana Card Verification Under New L.I. 2523*, https://nia.gov.gh/government-makes-biometric-verification-mandatory-for-ghana-card-verification-under-new-l-i-2523/

## Testing

From the backend repository in the development environment:

```bash
uv run python manage.py check
uv run python manage.py test \
    verifications.tests_ghana_didit \
    platform_settings.tests_readiness \
    verifications.tests_didit
```

Verify that a Ghana Tier 2 session is created with the correct workflow, the secure redirect opens, the webhook reports progress, approval does not falsely label an NIA-verified identity, and Brazil still uses its separate workflow.

Marketplace checkout and transfers through Paystack are a **separate unfinished integration**. Paystack seller-plan/promotion billing does not automatically implement protected listing purchases or withdrawals.
