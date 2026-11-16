# Google sign-up and login

Both marketplace authentication pages use a backend-owned OpenID Connect code
flow. Gmail and Workspace users can create an account without a password, phone
number or separate email code. Non-Gmail personal addresses require an inbox code
because Google is not authoritative for their current ownership. They complete
that step on the existing email verification page.

Google authentication grants access to a buyer account. It does not create a
seller profile, approve either Didit tier, or enable payments. Admin accounts
continue using their dedicated email-code sign-in.

## Configure dev

1. In [Google Auth Platform](https://console.cloud.google.com/auth/overview),
   configure the branding, support email, audience, privacy policy and terms
   links. Select External for a public marketplace; in Testing, add the Google
   accounts that should be able to test sign-in.
2. Create an OAuth client of type **Web application**, preferably separate from
   production. Add this exact **Authorized redirect URI**:
   `https://api-dev.marketlift.com.br/api/v1/auth/google/callback/`.
   The app uses redirects, so JavaScript origins and a frontend Google SDK are
   not required. The only scopes requested are `openid email profile`.
3. In the backend dev deployment's secret/environment settings, set:

   ```dotenv
   GOOGLE_OAUTH_CLIENT_ID=<dev web client ID>
   GOOGLE_OAUTH_CLIENT_SECRET=<dev web client secret>
   GOOGLE_OAUTH_REDIRECT_URI=https://api-dev.marketlift.com.br/api/v1/auth/google/callback/
   MARKETLIFT_FRONTEND_URL=https://dev.marketlift.com.br
   ```

4. Deploy backend `dev` with `uv sync --frozen` and
   `python manage.py migrate --noinput` to create `accounts_googleidentity`.
   Deploy marketplace `dev`. No frontend OAuth environment variables are needed.
5. `GET https://api-dev.marketlift.com.br/api/v1/auth/google/` must return
   `{"enabled":true}`. The Google button appears only when the backend is configured.
   Open `https://dev.marketlift.com.br/register` or `/login` and complete consent.

For local development use an exact registered callback such as
`http://localhost:8000/api/v1/auth/google/callback/` and frontend
`http://localhost:3001`. Keep the browser, frontend and API loopback hostnames
consistent. Plain HTTP is accepted only on loopback outside production/staging.

## Production

Use a separate production Web client and backend secret settings, callback
`https://api.marketlift.com.br/api/v1/auth/google/callback/`, and frontend
`https://marketlift.com.br`. Complete Google's audience/branding publication
requirements before allowing the general public to sign in. Configure the
production API's existing secure cookies, CORS and CSRF trusted frontend origins
normally. Register callbacks explicitly; wildcards and branch-preview domains
are not supported. Never put the client secret in `NEXT_PUBLIC_*` variables or git.

## Account linking and protection

- A unique Google `sub` identifies a returning user even if their Google email
  changes. Existing Marketlift profile fields and listings are preserved.
- Verified Gmail or Workspace emails can link to an active, already-email-verified
  Marketlift customer with the same address. A non-Gmail personal-address match
  requires an inbox code before linking. An unverified password account must
  complete its existing sign-in/verification flow first. A different Google
  subject cannot overwrite an existing binding. New non-Gmail subjects are bound
  only after the inbox code succeeds, preventing account pre-hijacking.
- Suspended, deactivated, inactive and staff accounts cannot use this flow.
  Registration-disabled mode still permits existing customers to log in.
- Terms/privacy acceptance is disclosed beside the button and recorded when a
  new account is created. Google-only accounts have unusable passwords; the
  existing email password-reset flow can establish a password later.
- CSRF-protected initiation, ten-minute session state, nonce, PKCE and atomic
  one-time state consumption protect the callback. Google's SDK verifies the ID
  token signature, audience, issuer and lifetime; the app checks the nonce,
  authorized party and verified email. Redirects use the configured frontend and
  validated local paths, never user-supplied origins.
- No Google access tokens, refresh tokens, ID tokens or provider responses are
  persisted. Only the stable subject binding and normal account/audit data remain.
  Keep reverse-proxy access logs from recording callback query strings (OAuth
  authorization codes); application logs already use route names only.

## Acceptance checks

Test a new Gmail/Workspace buyer, repeat login, an existing verified account with
listings, a non-Gmail personal address with email code, cancellation, an expired
callback, registration-disabled mode and a suspended account. Confirm the desired
`returnTo` page opens, no admin session cookie is set and neither seller
verification flag changes.

Automated checks: `uv run python manage.py test accounts.tests_google_auth` and
the marketplace `tests/google-auth.spec.ts`. These use local signed tokens and
mock provider requests; the first live Google consent test requires the configured
client credentials.

References: [OpenID Connect](https://developers.google.com/identity/openid-connect)
and [Google ID token verification](https://developers.google.com/identity/gsi/web/guides/verify-google-id-token).

## Native Android sign-in (16 November 2026)

The Flutter app uses Android's Google account chooser and exchanges the ID token
at `POST /api/v1/auth/google/native/`. It does not open the website in a WebView,
copy browser cookies, collect a Google password, or store a Google token. The API
verifies Google's signature, issuer, lifetime, server audience and authorized
presenter before applying the same customer-linking rules as the browser flow.
Non-Gmail/non-Workspace addresses still need the existing inbox verification
code. CSRF, rate limits, account availability, registration policy apply. The API validates each token exchange without
storing Google tokens; Google may return the same still-valid token on a later
account-chooser interaction. A working cache is required for the existing rate
limits.

Keep the existing **Web** OAuth settings unchanged. The native implementation
adds this **new** allowlist setting on the API host:

```env
GOOGLE_OAUTH_ANDROID_CLIENT_IDS=137095485655-h9fcdgm8ie58ja2cnjp0il6sl6jhohnp.apps.googleusercontent.com
```

This is the Android client ID supplied by the owner. Additional Android clients
(e.g. the later Play app-signing certificate) can be comma-separated. The Android
client and the Web/server client must belong to the same Google Cloud project.
The Android client must have the installed APK's exact package and signing SHA-1.
Do not replace `GOOGLE_OAUTH_CLIENT_ID` or `GOOGLE_OAUTH_CLIENT_SECRET` with Android
values. No Android client secret exists, and none is embedded in the app.

`GET /api/v1/auth/google/native/` returns `enabled` and the public Web
`serverClientId`. The Flutter app obtains its server audience from this endpoint;
no `google-services.json` or client secret is needed for this direct Google Cloud
integration. The native endpoint remains disabled if the Web ID or Android
allowlist is missing. Browser endpoints and callback/redirect configuration stay
unchanged.

### Deployment and phone test

1. Deploy these backend changes to the chosen API environment and add the
   Android allowlist setting there. Existing Web credentials must already work.
   Deployment is not performed by a local code/test run.
2. Confirm the native status endpoint returns `enabled: true`. It must never
   return a client secret. Old deployments return 404; the app hides Google
   sign-in when this endpoint is unavailable/disabled.
3. Install an APK signed with the registered certificate. This workspace's
   ignored development key is `marketlift/mobile/android/debug.keystore`, package
   `br.com.marketlift.marketlift_mobile`, SHA-1
   `10:2D:1A:6B:8C:32:9C:15:52:33:5B:EB:B7:54:3C:06:A5:63:B3:3C`.
   A CI APK or an APK built on another computer may have a different certificate.
4. On an Android device with Google Play services and a Google account, open
   Marketlift → Sign in → Continue with Google, review the terms, and choose the
   account. If the OAuth consent configuration is in Testing, add the tester's
   Google account in Google Auth Platform → Audience → Test users first.
5. Confirm the app opens Account and loads Marketlift data. Close/reopen the app
   to check that the Marketlift session persists, then sign out and try again.
   Existing verified Gmail customers must keep their existing account/listings.
6. Test account-picker cancellation: stay signed out without a fake success.
   For a third-party Google email, verify that an inbox code is required before
   sign-in. Invalid/suspended accounts must remain blocked. Avoid creating test
   users on production when an isolated staging environment is available.

Some Credential Manager configuration failures are reported by Google as
cancellation after account selection. If the chooser closes without login,
check the exact APK signing SHA-1, package, Web/server client ID and Google Cloud
project pairing. Do not weaken token validation or replace the Web audience with
an Android audience to work around a configuration error.

Local regression tests use signed test JWTs with test certificates and a local
PostGIS database; they do not represent a completed real Google/device login.
