# Sentry setup

Sentry error reporting is installed in the marketplace, admin, and Django/Celery
backend. It remains **off until a DSN is supplied**. The organization is
`marketlift-company-ltda`.

## Create the projects

In [Sentry projects](https://sentry.io/organizations/marketlift-company-ltda/projects/),
create or select these projects:

| App | Suggested project | Platform |
| --- | --- | --- |
| Marketplace | `marketlift-marketplace` | Next.js |
| Admin console | `marketlift-admin` | Next.js |
| API and workers | `marketlift-backend` | Django |

For each project, copy its DSN from **Settings → Projects → project → Client Keys
(DSN)**. A DSN is browser-visible routing information; it is not an authentication
token. Set actual values in the hosting environment, not in tracked files.

## Frontend deployment settings

Apply these to each frontend, using that frontend's project DSN:

```dotenv
NEXT_PUBLIC_SENTRY_DSN=<project DSN>
NEXT_PUBLIC_SENTRY_ENVIRONMENT=staging
NEXT_PUBLIC_SENTRY_RELEASE=<git commit SHA>
SENTRY_DSN=<same DSN, or a separate server project DSN>
SENTRY_ENVIRONMENT=staging
SENTRY_RELEASE=<same git commit SHA>
```

`NEXT_PUBLIC_*` values must exist **during the build**. Changing them requires a
rebuild. Supply the server variables at runtime too. Use `production` on live
services and `staging` on dev/staging services. The marketplace and admin errors
have distinct `service` tags even when a single DSN is used.

For private source-map uploads, add these **build-only secrets/settings**:

```dotenv
SENTRY_ORG=marketlift-company-ltda
SENTRY_PROJECT=<frontend project slug>
SENTRY_AUTH_TOKEN=<Sentry build integration token>
```

Never use `NEXT_PUBLIC_SENTRY_AUTH_TOKEN`. Without all three upload settings,
builds still work and errors still report, but private source maps are not
uploaded. Uploaded maps are deleted from generated frontend assets. Set the
release consistently between build and runtime. Next.js builds are verified;
the separate experimental Vinext/Cloudflare build is not verified by this setup.

## Backend deployment settings

In Coolify, add these to the API **and Celery worker** environments:

```dotenv
SENTRY_DSN=<backend project DSN>
SENTRY_ENVIRONMENT=staging
SENTRY_RELEASE=<backend git commit SHA>
```

Redeploy/restart the API and workers after installing the updated dependencies.
No database migration is needed. Ordinary GraphQL validation/permission errors
are excluded; unexpected resolver exceptions are reported even with HTTP 200.

## What is collected

This integration reports errors and stack traces, service/release/environment,
and browser/OS/runtime versions. Replay, performance tracing, profiling,
automatic session reports, structured logs, metrics and breadcrumbs are not
sent. Build-plugin telemetry is off. Request bodies, cookies, headers, user
objects, URL queries/fragments, local variables, and task details are removed.
Email addresses, formatted CPFs, bearer tokens and credential assignments in
exception text are redacted. This is defense in depth, not a guarantee that
arbitrary exception messages cannot contain personal data: application code
should never put identity documents, payment details, credentials, or user-entered
content into exception messages. Do not add Sentry user/form payloads casually.

## Verification

Both frontend privacy suites run with Node 22.18+/24:

```sh
node --test security/sentry-privacy.test.mjs
```

The marketplace's opt-in `tests/sentry.spec.ts` checks a real browser error
against a local intercepted envelope transport. Build with the **local test DSN**
`http://public@127.0.0.1:8123/1`, then run that test with
`MARKETLIFT_TEST_SENTRY=1`. Never use a real project DSN for this local mock test.
Backend tests use an in-memory transport:

```sh
SENTRY_DSN= python manage.py test marketlift.tests.test_observability marketlift.graphql.tests_errors --noinput
```

Local tests prove capture and scrubbing; they do not prove ingestion into the
organization. After configuring real DSNs, trigger one controlled error from a temporary
application button on a local or controlled test page, then remove the trigger:

```tsx
<button onClick={() => { throw new Error("Marketlift Sentry setup verification"); }}>
  Verify error reporting
</button>
```

Use an actual application callback: browser developer-console errors can be
sandboxed and may not exercise the app's global handlers.

Use no personal data in the test error. Confirm environment, release, stack
frames, and browser version. Source-map verification requires an uploaded map
and a matching release. No public error-trigger endpoint is added to the apps.

## Verified live connection — 25 October 2026

The supplied Next.js project (ID `4512316324577360`, EU ingestion) is shared by
the marketplace and admin, distinguished by `service` tags. The Django/Celery
project is `4512316337881168`, also using EU ingestion. Actual DSNs are stored in
ignored local environment files and deployment settings, not in tracked source.

Controlled errors from temporary routes in the running marketplace, admin and
Django applications passed through their actual SDK initialization. All three
envelopes received HTTP 200 from Sentry ingestion, with environment
`setup-verification`. Temporary error routes were then removed. This confirms
delivery, not authenticated issue lookup or frontend source-map readability.
Those checks require the pending Sentry setup authorization.

The user also received the Django verification email and shared its traceback,
confirming server-side processing and readable Python frames (`verify_failure`,
line 12). This was an intentional test, not a real application defect. The
temporary trigger file is removed from the shipped source. Frontend source-map
upload/inspection still needs authenticated build credentials; a DSN cannot
perform those management operations.
