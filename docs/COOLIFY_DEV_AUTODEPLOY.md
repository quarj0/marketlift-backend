# Automatic deployment of the Marketlift development API

This procedure affects only the backend's long-lived `dev` branch and the
separate Coolify application serving `https://api-dev.marketlift.com.br`.
The `master` production deployment job remains unchanged.

## What actually builds and deploys

1. Push to `quarj0/marketlift-backend:dev`.
2. GitHub Actions **CI / verify** starts a temporary PostGIS+Redis stack and
   runs Django checks, missing-migration detection, and tests.
3. Only when `verify` succeeds, **Queue Coolify development deployment**
   authenticates to the Contabo VPS over SSH and tunnels the *localhost-only*
   Coolify API (server port 8000 to runner port 18001).
4. Before triggering anything, it fetches the Coolify application and checks
   UUID, branch=`dev`, repo=`quarj0/marketlift-backend`, and the dev API
   domain. This fails closed if the UUID targets production.
5. It queues a deployment for that one application. **Coolify, running on
   Contabo, checks out the dev branch and builds the Docker image on Contabo.**
   The Docker image already uses `Dockerfile.server` and `start_web.sh`
   applies release migrations under a PostgreSQL advisory lock.
6. Inspect Coolify's Deployments screen for **complete/healthy** status.
   An accepted trigger means **queued**, not successful.

The workflow also compares GitHub's current dev SHA to the SHA that just passed
CI and skips stale runs; it won't intentionally deploy a newer untested commit.

## One-time GitHub setup

In `quarj0/marketlift-backend` > Settings > Environments, create an environment
named exactly **`development`**. Configure deployment branch restrictions to
`dev` only. Avoid required reviewers if you want deployments to be fully
automatic. Do not put production credentials in this environment.

Under **development environment Variables**, add:

| Name | Value |
| --- | --- |
| `CONTABO_DEV_HOST` | IP/hostname of the VPS hosting Coolify |
| `COOLIFY_DEV_APP_UUID` | The **separate dev backend application** UUID in Coolify, NOT production |

Under **development environment Secrets**, add:

| Name | Value |
| --- | --- |
| `CONTABO_DEV_SSH_PRIVATE_KEY` | Private key for a limited SSH account on that Contabo VPS |
| `CONTABO_DEV_SSH_KNOWN_HOSTS` | Full SSH known_hosts entry, with the VPS fingerprint verified out-of-band |
| `COOLIFY_DEV_READ_TOKEN` | Coolify API token with `read` permission, on the team that owns the dev app |
| `COOLIFY_DEV_DEPLOY_TOKEN` | Separate Coolify **deploy**-only token on the dev app's team |

Generate the SSH key on a secure admin machine using
`ssh-keygen -t ed25519 -f ~/.ssh/marketlift_dev_gha`, then add the public
key to the target server user's `~deploy/.ssh/authorized_keys`. Store only
the **private** half as the GitHub secret. Prefer a restricted deploy identity
and an expiring token. Never paste these values into chat or source files.

On the Coolify host, enable its API under Settings > Advanced if disabled.
The existing production workflow already uses an SSH tunnel to port
`127.0.0.1:8000`; ensure this is still the correct **Coolify API** listener.
No new public port or DNS route is necessary.

### Required isolation in Coolify

The `COOLIFY_DEV_APP_UUID` application must show:

- Git repository: `quarj0/marketlift-backend` (SSH form is acceptable)
- Branch: **`dev`**
- URL/domain: **`https://api-dev.marketlift.com.br`**
- Dockerfile location: **`/Dockerfile.server`**
- Runtime environment: **`MARKETLIFT_ENV=staging`**
- Dev-only Neon database, Redis queues, R2 buckets, email sandbox, and Stripe
  test credentials — never production database or webhook secrets.

The CI job **will not trigger** unless those three Coolify identity checks
pass. The read token must be allowed to call `GET /api/v1/applications/{uuid}`;
the deploy-only token queues `POST /api/v1/deploy?uuid=...`.

## Test and troubleshoot

Push a reviewed change to `dev` or rerun the associated GitHub Actions CI
run. Open Actions > **CI**, then inspect jobs in order:

- **verify**: check, `makemigrations --check --dry-run`, unit tests.
- **Queue Coolify development deployment**: opens the SSH tunnel, validates
  the dev app, then queues it.

If **verify fails**, Coolify won't deploy. Fix the actual Django/CI failure;
do not remove the gate.

If configuration is missing, the deployment job reports the missing **name**
(not secret value). Check the *development* environment; similarly named
production variables are deliberately **not** used.

If API lookup returns 401/403, verify the Coolify read token, active team,
expiry, and API access policy. If SSH fails, inspect the deploy public key,
server `authorized_keys`, host fingerprint, and port-22 reachability.

After Coolify shows a healthy deployment, verify from Ubuntu:

```sh
curl -fsS https://api-dev.marketlift.com.br/api/v1/health/
curl -fsS https://api-dev.marketlift.com.br/api/v1/ready/
curl -is -H 'Origin: https://dev.marketlift.com.br' \
  https://api-dev.marketlift.com.br/api/v1/market/ \
  | grep -iE '^(HTTP/|access-control-allow-origin:|access-control-allow-credentials:)'
```

If the backend's `dev` branch is merged as the **head** of a PR and auto-delete
is enabled, GitHub may delete it. Use short-lived feature branches to target
`dev`, and protect the long-lived `dev` branch if possible.
