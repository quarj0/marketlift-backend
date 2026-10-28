# Account closure, recovery, and personal-data erasure

**Marketlift policy agreed for all enabled markets:** deleting/closing a user account
is **recoverable** and **does not itself authorize permanent erasure of personal
information**. There is **no automatic personal-data purge 30/90 days after closure**.
Purpose limitation, applicable privacy laws, statutory retention requirements and
verified user privacy requests still govern what may lawfully be kept.

## Three different actions

1. **Temporary deactivation** (`deactivateMyAccount`). Disables access and hides
   published listings; a staff member may reactivate after verifying the owner.
   No user records are erased.
2. **Delete/close my account (recoverable)** (`closeMyAccount`, confirmation
   `DELETE` plus current password on password-based accounts). Logs out the
   user, blocks sign-in, removes listings from public results, disables current
   Web Push subscriptions, and preserves the original user, email, phone,
   seller, listings, messages, profile, verification and transaction records.
   A closed account's email/phone **remains reserved**, preventing another
   person from taking over the same historical account. Existing recurring
   Stripe subscription renewal is cancelled at period end with retry; already
   earned buyer/seller obligations are unaffected. No automatic erasure job
   runs for these accounts.
3. **Request permanent personal-data erasure** (legacy-named
   `requestMyAccountDeletion`, confirmation `DELETE`; UI explicitly labels
   it as a *separate erasure request*). Disables account access, public contact
   details and optional marketing/public profile; stores `AccountDeletionRequest`
   and starts a privacy review. The review identifies data that can lawfully be
   erased/anonymized and records that must remain due to payment, fraud,
   disputes, regulatory requirements, backup obligations or legal holds. It
   **does not claim deletion has already taken place**. If the account has
   previously been closed, users can request erasure via verified support.

## Recover a closed account

The public API is **not** the ordinary password reset endpoint:

- `POST /api/v1/auth/account-recovery/request/` with
  `{"email":"example@example.com"}`. Always returns a generic response,
  even when the account doesn't exist, is open, suspended or has an erasure
  request. Only an owner-closed account with a previously verified email gets
  the six-digit code. Requests are throttled by IP and hashed email identifier.
- `POST /api/v1/auth/account-recovery/confirm/` with
  `{"email":"example@example.com","code":"123456"}`. Each code expires after
  **15 minutes**, is stored as an HMAC digest, has at most **five attempts**,
  and is single-use. Successful confirmation restores the **same** account
  (no new user, seller, listing or payment IDs). It does not automatically sign
  in the browser. The customer signs in with the existing password or Google
  identity.
- New browser push subscriptions must be deliberately re-enabled by the user.
  Closed recurring Stripe subscriptions do not automatically renew upon
  recovery. Staff cannot bypass owner-email verification for closed accounts.
- Suspended, staff/admin, unverified registration and personal-data erasure
  accounts cannot self-recover through this endpoint. Such cases require
  appropriate verified support/privacy procedures.

The recovery-code **15-minute validity is not an account-data retention
deadline**. An owner may request recovery later while the account and its
records lawfully exist; retention of specific data remains subject to applicable
privacy rights and legal duties.

## Scheduled tasks and retention safeguards

- `accounts.tasks.recover_closed_account_subscription_cancellations` every
  15 minutes retries unconfirmed recurring Stripe cancellations for owner-closed
  Brazil seller accounts. Ghana Paystack plans are one-time charges; no Stripe
  cancellation is created for them.
- `MARKETLIFT_ACCOUNT_DELETION_REVIEW_DAYS` (default 0) changes only the
  delay before **explicit erasure requests** enter review. It is **not** an
  automatic deletion timer and does **not** govern recoverable closures.
- `accounts.tasks.review_due_account_deletions` classifies explicit erasure
  requests into categorical record-hold reasons. It **never** deletes the User
  row, orders, identity evidence, conversation records or R2 objects.
- The privacy reviewer must record decisions/authorizations and resolve legal
  holds and external provider deletion before claiming erasure completion.
  No default cross-country five-year or 30-day expiry is invented.
- If a user already closed their account, a separately authenticated privacy
  support request is the current path for initiating erasure.

## Deploy and test (dev before production)

```bash
uv run python manage.py migrate --noinput
uv run python manage.py check
uv run python manage.py test \
  accounts.tests_recoverable_closure \
  accounts.tests_deletion_retention \
  accounts.tests_deactivation_lifecycle
```

Deploy the backend before the frontend's new mutations and recovery pages.
Restart Celery workers and Beat after deploying the backend. The new recovery
workflow requires the existing email provider (`DEFAULT_FROM_EMAIL` / Resend)
to send codes; there is no new recovery secret or purge timer environment
variable. SMTP/delivery acceptance and real provider cancellation must be
verified in dev. No tests here prove live email delivery, external erasure or
third-party provider cancellation.
