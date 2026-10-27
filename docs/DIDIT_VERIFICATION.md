# Didit Brazil seller verification

Marketlift distinguishes verified seller details from verified identity for payments.
A Tier 1 badge does not prove that the applicant owns the identity, and neither
badge guarantees a seller's conduct. Stripe Connect approval remains independent.

## Backend configuration

Configure these in the **backend deployment's secure environment settings**, never
in frontend build variables, the Market table, Git, or chat:

- `DIDIT_API_KEY`: the Didit application's API key. Outbound calls use `x-api-key`
  on `https://verification.didit.me`. A proxy binding may supply this key if it
  supports that destination/header.
- `DIDIT_WEBHOOK_SECRET`: the destination's `secret_shared_key`. This must be a
  real value available to the backend process for local HMAC verification; an
  outbound-only proxy placeholder cannot work as a webhook signing key.
- `DIDIT_TIER2_WORKFLOW_ID`: the UUID of the published User Verification workflow
  described below. API key and workflow must belong to the same application.
- `DIDIT_ENVIRONMENT`: `sandbox` for development, `live` in production. Production
  refuses configuration labelled sandbox. Use an actual live application key;
  changing this label does not convert a sandbox key into a live key.

For the isolated dev domains, set `MARKETLIFT_ENV=staging` and
`DIDIT_ENVIRONMENT=sandbox`. Staging keeps secure HTTPS/cookie defaults while
accepting sandbox verification only in its separate database. Signed webhooks
and retrieved decisions must match that configured environment. Use separate
Didit credentials/workflows and Stripe test keys; never point staging at
production data. Production/prod still requires live Didit results.
- `MARKETLIFT_IDENTITY_VERIFICATION_ENABLED=true` after acceptance testing.

Set Brazil's identity provider to `didit` in **Admin > Markets**. Existing generic
provider-ready overrides cannot substitute for the required Didit configuration.
Keep `MARKETLIFT_FRONTEND_URL` set to the real marketplace origin and add that
origin to the Didit application's allowed callback origins. The callback is
`/selling/verification?verification_return=1`; it never grants approval.

Configure a V3 webhook destination at:
`https://<backend-origin>/api/v1/webhooks/didit/`
Subscribe to the explicit events described in [Didit webhook setup](DIDIT_WEBHOOKS.md).
The endpoint verifies V2 canonical JSON or the full raw-body signature, checks
only the signed body timestamp within five minutes, and commits a durable,
idempotent inbox receipt before acknowledging HTTP 200. Deprecated simple
signatures are not accepted. A Celery worker and one beat instance process the
inbox asynchronously, retrieve current session decisions, and retry failures
without relying on Didit's short delivery retry window. Configure the destination
secret in `DIDIT_WEBHOOK_SECRET` and deploy migration 0004. Follow the linked guide
for the dev destination, recovery commands, event scope and acceptance checks.

## Tier 1: seller details

The seller explicitly consents and enters first/given names, last/family names,
date of birth and CPF. Keep all given/middle names together and all surnames together.
The explicit name parts are stored alongside the combined legal name and sent
unchanged to both standalone database validation and the hosted Tier 2 workflow.
Existing clients may still submit `legalName`; those older requests retain the
legacy first-space split. New clients submit `firstName` and `lastName` together.
Deploy backend migration 0005 before deploying the updated marketplace form.
Adults only (18+), with an already verified account email. The backend checks CPF format before a billable call and sends
multipart data to `POST /v3/database-validation/`, explicitly selecting `bra_cpf`.
In production the backend also retrieves the stored session and requires its
environment to be `live`; a sandbox API key cannot grant a live badge.
Only an approved, warning-free result with all three per-field full matches and
matching submitted identity data grants the badge. Overall approval alone is not
enough. Inconclusive/partial results go to review. Temporary request failures
allow a retry; at most three attempts per seller per tier per 24 hours are allowed.

Standalone Sandbox checks return mock results without persisting a retrievable
session, even with `save_api_request=true`. In explicitly non-production environments
(`development`, `dev`, `staging`, `test`, `testing`), Tier 1 therefore requires an
immediate Approved/full_match mock with no warnings/errors and a valid request UUID.
It marks the outcome `sandbox_mock_approved` and `sandbox_standalone`; refresh
retains that outcome without calling the session endpoint. Static mock identity
fields, per-field validations and vendor_data are not live identity evidence and
are not required for this isolated test path. Sandbox results are explicitly
labelled as test data, not evidence of a real registry match. Live identity and
request-correlation checks remain strict and unchanged.
Old Sandbox attempts that already went to review after a session 404 need a scoped
test-verification reset and resubmission; their original responses were not retained.
Production continues to require the persisted live decision. Hosted Tier 2 sessions
continue to use session retrieval in both modes.

Only a masked CPF and keyed digest are stored, along with legal name, DOB,
consent time, provider reference, safe check outcomes and audit records. The
raw CPF is transmitted to Didit but is not saved or logged by this flow.
A unique identity claim prevents concurrent duplicate approvals across sellers.

## Tier 2: hosted payment identity workflow

In isolated Sandbox environments, an approved hosted session can complete the
test flow with approved liveness and document/face steps (or the configured
biometric database test route). Mock document fields do not have to identify the
Tier 1 applicant. Results are marked `sandbox_hosted`/`sandbox_identity_ownership`
and explicitly described as tests, not real identity checks. Session ID, workflow
ID, vendor data and Sandbox environment must still match. Missing/failed required
steps do not approve, and expiry still revokes test payment access. Existing
Sandbox reviews can be refreshed after deployment without a reset. Live
verification continues to require the actual identity evidence described below.

Create/publish the workflow in the Didit Business Console using Brazilian sources
actually enabled for the application. Pin its ID in the backend configuration.
Configure adult age limits, appropriate face-match thresholds (at least 80/100
for the Brazilian ID-lookup source), duplicate/blocklist checks and the failure
routing before enabling the workflow. Retain required identity/result fields in
the decision; redacted/missing evidence cannot grant approval.

The backend accepts either of these evidence paths:

1. **Hosted ID lookup** for Brazil, including the source's CPF-to-selfie comparison,
   followed by approved **Liveness** and **Face Match** steps. The lookup must
   report `outcome=match` and a face-match score >=80/100. Or use approved Database
   Validation with an enabled `bra_cpf_facial` or `bra_unico_idcloud` service returning `MATCH`, together with approved
   Liveness. Data-only `bra_cpf` does not satisfy this biometric requirement.
2. **Document fallback**, with an approved Brazilian Identity Card, Driver's
   License or Passport, approved Liveness and Face Match, and the same CPF, full
   name and DOB as Tier 1. Select exact supported CNH/CIN subtypes in the console;
   do not assume all document versions are available. If CPF is absent/redacted
   in the document's `personal_number`, this version routes to review rather
   than guessing or approving an unrelated identity.

Prefer passive liveness for the normal route. Configure provider errors or
unsupported biometric coverage to offer document capture; do not convert an
unavailable source into a definitive identity mismatch. Accepted evidence must
match Tier 1's CPF, name and DOB. Overall session approval cannot compensate for
missing or failed required feature results. A documentless biometric database
route must supply matching identity data in its `screened_data`; configure any
required questionnaire mappings accordingly.

The integration creates/reuses hosted sessions, validates the returned
`https://verify.didit.me` URL, and retrieves decisions on signed webhooks or
owner/admin refresh. Session ID, internal attempt ID (`vendor_data`) and workflow
ID must all match. The current decision is fetched instead of trusting a browser
redirect or an old webhook status. Didit document/selfie/media URLs and complete
response payloads are not copied into Marketlift's verification records.

## Administration and payment enforcement

Admin verification lists/details display the tier, consent time and safe check
outcomes. For Didit submissions, use **Refresh Didit result**; inspect detailed
provider evidence in the Didit console. Marketlift's approve mutation cannot
bypass provider checks. Inconclusive provider cases must be resolved in Didit;
rejected applicants can retry within the attempt limit.

If refresh fails, staff receive a safe diagnostic for API authentication (401),
access (403), missing session (404), rate limiting (429), timeout or connectivity.
Check the dev backend's Coolify configuration against the Didit application and
Sandbox/Live mode that created the original session. In particular, a key from a
different application cannot retrieve an existing session. A configured API key
alone does not prove that Didit accepts it. Saved Tier 1 database-validation
request IDs are also session IDs and use the same decision retrieval endpoint.
Backend warning logs include only the operation, failure category and HTTP
status, never credentials, session IDs, identity data or provider response bodies.
Sellers retain a generic unavailable message; a failed refresh does not approve
or change their verification.

Online checkout and withdrawals require a current Tier 2 grant regardless of a
category's older verified-seller flag. Suspension and provider revocation/expiry
remove payment eligibility. Revoking Tier 1 also invalidates its Tier 2 attempts;
an old Tier 2 webhook cannot restore them. Stripe onboarding does not grant either
Marketlift tier, and both Didit identity approval and Stripe capabilities are
required to receive listing payments.

**Rollout:** existing manual or Stripe-derived badges are not migrated into Tier
2. Existing payment sellers must complete the new verification before checkout or
withdrawals. Deploy the backend/migrations before deploying the marketplace and
admin clients, which query the new schema. Do not silently grandfather existing
payment access.

Set an explicit Didit retention policy, review its processor terms, and follow the
privacy request process for provider-side erasure. Database/API credentials stay
backend-only. No real applicant's identity should be used in automated tests.

## Validation and live acceptance

```bash
# Backend
uv run --frozen python manage.py migrate
uv run --frozen python manage.py check
uv run --frozen python manage.py test verifications payments.tests_commerce payments.tests_stripe_commerce

# Marketplace
pnpm typecheck
pnpm test:e2e tests/verification-tiers.spec.ts
pnpm build:vinext

# Admin
pnpm typecheck
pnpm exec next build --webpack
```

Before live activation, test the actual application/workflow with consented test
participants: matching details, name/DOB mismatch, duplicate CPF, successful
biometric lookup, document fallback, poor selfie/retake, missing CPF, unavailable
source, incorrect callback origin, signed webhook delivery/rotation, and expired
verification. Test payment gating independently of Stripe approval. Sandbox static
full-match results are not evidence of live Brazilian registry coverage.

Local automated tests use provider mocks based on the documented V3 schemas; they
cannot establish account entitlement, live coverage, production match rates or
actual provider billing. Registry queries and answered retries can be billable.

## Official references

- https://docs.didit.me/standalone-apis/database-validation
- https://docs.didit.me/core-technology/id-verification/non-doc-lookup
- https://docs.didit.me/getting-started/database-validation-pricing
- https://docs.didit.me/sessions-api/create-session
- https://docs.didit.me/sessions-api/retrieve-session
- https://docs.didit.me/reference/data-models
- https://docs.didit.me/integration/webhooks

## Reset one dev test account

Use the **dev backend container terminal** in Coolify after deploying the current
backend `dev` branch. The command refuses production environments and Didit live
mode. Do not override production environment variables to bypass those checks.

Preview:

```sh
python manage.py reset_test_verification --email seller@example.invalid
```

Apply for that exact account:

```sh
python manage.py reset_test_verification --email seller@example.invalid --apply
```

It removes only that seller's local verification attempts/identity claim and old
verification notifications, clears its two verification grants, records an audit
event, and retires pending retries for the old Didit session references. Account,
listings, plans, orders, payments and Stripe records are preserved. Old provider
references cannot match new attempts and re-grant verification. Payment identity
must be completed again before verification-gated payment functions are available.
The removed attempts no longer count against Marketlift's daily retry limit.

This does not erase Didit's own sessions or bypass its duplicate checks. Reload
the Verification page and start Tier 1 again; no database restart is needed.
A local reset does not resolve provider-side HTTP 404/application-mode mismatches.
