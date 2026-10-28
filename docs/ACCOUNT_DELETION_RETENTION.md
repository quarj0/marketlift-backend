# Account deletion requests and record retention

## Separate actions

- **Deactivate account** is reversible through authenticated support review. It disables access and hides listings; no data is erased.
- **Request account deletion** is a distinct authenticated GraphQL mutation: `requestMyAccountDeletion(confirmation: "DELETE", currentPassword: "...")`. Password-based accounts must supply their current password. Passwordless OAuth accounts must already hold a valid authenticated browser session.
- Account-deletion requests immediately disable login, hide public seller listings, clear optional public seller contact details and avatar/biography, disable notification/marketing preferences and browser push, and flush the current session.
- The request is stored as `AccountDeletionRequest`. Administrator reactivation and password-reset emails are blocked while it remains outstanding. Queued email/push messages are suppressed after deactivation.\n- Existing Stripe auto-renewal is scheduled for cancellation at period-end through a retrying Celery task; an unavailable payment provider must be reviewed until it actually confirms cancellation. The request does not promise an immediate refund or terminate transactions already owed.

## Retention review and legal holds

The new deletion request is **not** proof that the person's personal data has been erased. Marketlift's relational data includes legally and operationally sensitive payment and payout ledgers, marketplace orders, conversations (with another party), case reports, identity-verification evidence, immutable security audit events, and object storage held by Marketlift or service providers.

The daily Celery review task `accounts.tasks.review_due_account_deletions` examines due requests and moves them to `review_required`. It stores only categorical retention flags (orders, payments, unsettled funds, disputes, subscriptions, open support cases, identity verification, conversations and uploads), not record content. **It never deletes financial data or media or marks an account "fully deleted".**

A privacy reviewer must decide purpose-specific retention, verify applicable LGPD / Ghana and other local law, resolve any payment/provider subscriptions and disputes, arrange deletion/anonymization of unnecessary personal data and associated R2 objects, account for backup lifecycle, and record the external-provider outcomes before considering the data-subject request satisfied. No universal 30-day/5-year retention or blanket erasure rule is assumed.

Existing approvals, dispute decisions, chargebacks and security audit evidence must not be rewritten as if they never happened. Releasing the account's email/phone for a different registrant requires a separate, verified erasure completion workflow; don't perform that automatically on request.

## Configuration and deployment

- `MARKETLIFT_ACCOUNT_DELETION_REVIEW_DAYS`: delay (0–365 days) before the daily triage task changes a request from `requested` to `review_required`; **defaults to 0** so review is queued promptly. This delay is *not* a legal deletion deadline.
- Backend migration: `uv run python manage.py migrate --noinput`.
- Run worker and Celery Beat so `accounts.tasks.review_due_account_deletions` can execute daily.\n- `accounts.tasks.stop_recurring_billing_for_deletion` is queued immediately after the request; `accounts.tasks.recover_deletion_subscription_cancellations` retries eligible unconfirmed Stripe cancellations every 15 minutes.
- Django Admin → Accounts → Account deletion requests is read-only. Follow a verified, documented privacy-case process outside this read-only screen to carry out the actual erasure and lawful holds.

No special public domain or new payment-provider setting is required for this workflow. Do not enable this UI on a shared production database until migration and backend/frontend are deployed together.

## Tests

```bash
uv run python manage.py check
uv run python manage.py test accounts.tests_deletion_retention accounts.tests_deactivation_lifecycle
```

Test with a password account, passwordless Google session, suspended account, seller with active listings, pending paid order, and historical provider records. Verify sign-in stays rejected after a request and that public listings are hidden. No destructive database or external object-storage erasure is attempted by these tests.
