# Posting catalog v5

The marketplace posting flow uses a versioned catalog covering 146 categories,
with category-specific fields, English/Portuguese search aliases and explicit
photo requirements. Computer storage includes flash drives, memory cards,
external drives, SSDs and hard disks. Retired generic fields stay in the database
for historical attribute references but are excluded from new posting forms.

## Deploy on dev

Deploy the backend dev branch first. `scripts/start_web.sh` runs `migrate_release`,
which applies the category metadata/release migrations and invokes
`install_posting_catalog` under the existing PostgreSQL release lock. The
installer is transactional and records version 5 only when it succeeds. A later
restart skips it, preserving subsequent admin customization.

For a deployment using a custom startup command, run:

```sh
python manage.py migrate_release
```

To inspect an initial install without keeping changes (after schema migration):

```sh
python manage.py install_posting_catalog --dry-run
```

The installer preserves existing listings and their category/attribute snapshots.
Used legacy categories are retained under the corresponding section. Unused
legacy roots are disabled. Existing images, custom fields and dynamic dependent
catalogs on retained field keys are preserved.

Deploy/reload the dev frontend after the backend release. During a rolling
upgrade, the category client retries without the new metadata if the older API
schema does not support it; the new catalog appears after the backend upgrade.

## Photos

`Category.minimum_images` is authoritative in both the GraphQL tree and backend
publication validation. The frontend reads `minimumImages` from the selected
category, falling back to an explicit ancestor policy and then the platform
minimum for custom categories. Category admin can change this between 0 and 3;
zero is reserved by the bundled catalog for text-first jobs/services.

- 1: flash drives, memory cards, small accessories, books, packaged products.
- 2: phones, computers, most goods, pets and smaller property categories.
- 3: vehicles, buildings and large machinery.
- 0: jobs, professional services and construction services.

File content, size, image-quality and duplicate-image checks still apply. Photo
maximums remain controlled by the existing category/platform policy.

## Seller flow

1. Item, category, location and the required photos.
2. Relevant details and price. Core facts remain visible; optional technical
   specifications can be expanded.
3. Review and publish.

Category recommendations match title phrases against category names and aliases.
They require the seller to click; no category is changed automatically. Search
matches full category paths and bilingual item aliases.

The catalog does not change storage providers or credential configuration.

## Startup timing and health checks

Initial installation preloads existing categories, fields and options and writes
changes in bulk. Progress is logged before each stage so a slow database or a
failed release can be distinguished from the web server startup. Both fresh and
existing catalog installs have a regression budget of fewer than 60 database
requests, including the 3,604 bundled options. Installation remains atomic; a
failure rolls back the release marker and all catalog changes for a safe retry.

The Docker health check allows a 90-second startup grace period and six retries.
It checks the same `PORT` as the web process (default 8000). Migrations and catalog
installation still finish before Daphne starts accepting traffic. Keep the
health check enabled; a startup failure still prevents an unhealthy rollout.

## Correcting a published listing's category

Sellers may correct the category of the same item from Edit listing. The editor
shows the full selected path, requires confirmation for a published listing, and
clears category-specific answers when a different category is selected. The new
category's required fields and photo limits are validated before committing.
Invalid corrections roll back without changing the listing or commerce settings.

A successful correction keeps the listing ID, URL, publication status and existing
promotion expiry dates. It records `listing.category_changed` with the old and new
category slugs. Online checkout is disabled so the seller must review fulfillment
and checkout against the new category policy. Ordinary edits within the same
category preserve the existing checkout preference. Category corrections do not
allow rejected or removed listings to bypass the existing editing restrictions.

## Real listing editor persistence check

The opt-in `listings.tests_edit_browser` test runs a Django HTTP server on port
8123 against a temporary PostGIS test database and local temporary upload storage.
It launches Playwright from the sibling marketplace checkout and never mocks API
responses. It needs Node/Playwright, Chromium, Pillow and ffmpeg installed.

Start the frontend separately with `NEXT_PUBLIC_MARKETLIFT_API_URL=http://127.0.0.1:8123`
and `NEXT_PUBLIC_SITE_URL=http://127.0.0.1:3101`, using either Next dev or a production
build followed by Next start on port 3101. Then, from the backend:

```sh
MARKETLIFT_RUN_BROWSER_TESTS=1 python manage.py test listings.tests_edit_browser --noinput
```

Set `MARKETLIFT_FRONTEND_DIR` if the marketplace isn't a sibling `marketlift`
checkout. Use `MARKETLIFT_EDIT_DEVICE=desktop` for desktop; the default emulates
Pixel 7. Optional failure screenshots/progress go to `/tmp/marketlift-edit-artifacts`
or `MARKETLIFT_EDIT_TEST_ARTIFACTS`.

The matrix saves/reloads general fields, condition choices, location, media,
category and the versioned flash-drive schema, then combines the edits and makes
consecutive saves without reload. It checks real HTTP mutation results, database
state, upload bytes and browser errors. Normal backend test runs skip this suite.
