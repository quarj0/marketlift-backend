# Account preferences: implementation and verification

## Preference delivery matrix

| Account field | Enforced by | Events |
| --- | --- | --- |
| `email_messages` | `notifications.tasks._email_enabled` | `message` |
| `email_listing_updates` | `notifications.tasks._email_enabled` | `listing`, `moderation`, `seller` |
| `email_recommendations` | recommendation sweep + email delivery | `recommendation`, `saved_search` |
| `marketing_emails` | campaign selection **and** email delivery | `marketing` only, explicit opt-in |
| `push_messages` | push delivery | `message` |
| `push_listing_updates` | push delivery | `listing`, `moderation`, `seller`, `saved_search` |
| `show_phone_to_sellers` | messaging participant serializer | shared only with sellers the buyer contacted |
| `show_online_status` | messaging presence mapper | hides realtime online indicator |
| Seller `show_phone` | public seller serializer | independent storefront phone preference |

Email delivery rechecks consent immediately before sending, including after a campaign has been queued.
Recommendation emails only select public listings from the user's country, exclude owned, viewed and saved listings, deduplicate historically recommended listings, and run no more frequently than weekly.
Saved-search alerts are classified as `saved_search` rather than generic `listing`.

## Deployment environment

Set these on **Django backend and Celery workers** for the environment:

```dotenv
RESEND_API_KEY=<resend-api-key>
MARKETLIFT_RECOMMENDATIONS_ENABLED=true
DEFAULT_FROM_EMAIL=Marketlift <noreply@marketlift.com.br>
REDIS_URL=redis://your-existing-redis-host:6379/0
MARKETLIFT_PUBLIC_API_URL=https://api-dev.marketlift.com.br
```

`MARKETLIFT_PUBLIC_API_URL` is strongly recommended so unsubscribe links point to the correct API. Without it, the backend derives URLs only for the recognized Marketlift dev and production frontend hostnames, and refuses campaigns on unknown domains. Production must use `https://api.marketlift.com.br`.

For browser push, both backend and delivery workers also need matching `MARKETLIFT_VAPID_PRIVATE_KEY` and `MARKETLIFT_VAPID_SUBJECT`. The Celery broker and result backend are derived from `REDIS_URL` by Django settings. Keep the worker and Beat running; **do not** start duplicate beat instances.

Deploy the backend first and run **migrations** before deploying the admin dashboard:

```bash
uv run python manage.py migrate --noinput
uv run python manage.py check
uv run python manage.py makemigrations --check --dry-run
uv run python manage.py test \
  notifications.tests_settings_completion \
  notifications.tests notifications.tests_web_push \
  messaging.tests sellers.tests_profile_privacy saved_searches.tests
```

Admin dashboard `dev` then exposes marketing drafts under **Settings → Notifications**.

Recommendation emails are **disabled by default at the server level** to prevent sending unanticipated bulk messages during rollout. Set `MARKETLIFT_RECOMMENDATIONS_ENABLED=true` in DEV after checking consent and enable in production only after launch approval.

## Marketing campaign safety

1. User sets **Marketing emails** on explicitly. Defaults to off.
2. Administrator with `admin` or `super_admin` role, verified with **admin MFA**, saves a plain-text draft.
3. Administrator confirms **Send to opted-in customers** explicitly.
4. Celery processes verified, active, opted-in recipients in batches of 100 with a per-user unique recipient record.
5. The email worker rechecks consent before accepting a message; users who opt out in the meantime are skipped.
6. Marketing emails contain a signed **List-Unsubscribe** link. GET only displays confirmation; POST unsubscribes without requiring login. This also supports RFC 8058 one-click POST.
7. Delivery is tracked as *queued* and *accepted by the email provider*. Neither is proof of inbox delivery.
8. Queued campaigns recover via Celery Beat each minute after broker interruption. A campaign already dispatching cannot be cancelled.

The admin may preview drafts without sending. Never test with a broad opted-in audience in a live market. Use verified staging users with explicit consent.

## Smoke-test checklist

- Toggle **Email for new messages** off, send a message from another account, verify no email; turn on, verify delivery.
- Toggle **Listing updates by email** off/on and trigger a listing status change.
- Turn **Recommendations** off and create a saved-search match, verify the saved-search email is suppressed. Turn it on and verify delivery.
- Save/view a listing, create a different public listing in the same category and country, invoke the recommendation sweep in a test environment; verify a single relevant email, no duplicate on rerun.
- Opt into **Marketing emails** with one verified staging user. Compose, save, explicitly send a small campaign from the admin panel. Confirm only opted-in verified customers were queued and a **List-Unsubscribe** header is present.
- Open unsubscribe link via GET: preference must stay on. Submit confirmation via POST: preference changes to off and future marketing emails are suppressed.
- Verify the browser Push API, VAPID registration, message and listing push toggles.
- Toggle **Show online status** off; other conversation participants must see offline even with an active WebSocket connection.
- Toggle **Allow phone sharing** off; sellers cannot see the buyer's private phone. Seller storefront phone visibility is a separate setting.

CI for this repository runs Django system checks, migration drift checks and the entire Django test suite when GitHub runners are available.
