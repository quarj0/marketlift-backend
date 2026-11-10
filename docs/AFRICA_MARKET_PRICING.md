# Proposed African market launch pricing (2026)

This is an **editable introductory price list** chosen for initial testing,
not a validated competitor survey, exchange-rate pegging strategy, or statement
that every market is ready to accept money. Review local demand and payment
costs before commercial launch.

Brazil (BRL) is deliberately excluded. The existing Free, Basic, Pro and
Business benefit definitions and the four promotion products/durations remain
unchanged, so Brazil and Africa use the same marketplace features.

## Seller subscriptions

Amounts are in the **local currency** of each row. The annual price is ten
months' subscription cost (approximately two months free).

| Country | Currency | Free | Basic /mo | Basic /yr | Pro /mo | Pro /yr | Business /mo | Business /yr |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| Ghana | GHS | 0 | 39 | 390 | 99 | 990 | 249 | 2,490 |
| Nigeria | NGN | 0 | 5,500 | 55,000 | 13,500 | 135,000 | 33,000 | 330,000 |
| Kenya | KES | 0 | 699 | 6,990 | 1,599 | 15,990 | 3,999 | 39,990 |
| South Africa | ZAR | 0 | 99 | 990 | 249 | 2,490 | 599 | 5,990 |
| Côte d'Ivoire | XOF | 0 | 3,500 | 35,000 | 8,500 | 85,000 | 21,000 | 210,000 |

### Plan benefits (unchanged)

| Plan | Active listings | Monthly featured credits | Visibility weight | Other existing benefits |
|---|---:|---:|---:|---|
| Free | 5 | 0 | 1.00 | Basic seller profile |
| Basic | 25 | 0 | 1.10 | Performance statistics |
| Pro | 100 | 4 | 1.35 | Seller analytics, higher search visibility, verified-seller tools |
| Business | 300 | 12 | 1.60 | Storefront, advanced analytics, priority support |

This description summarizes `subscriptions/data/plans.json`. The database
models—not the price list—remain authoritative for benefits, limits and credits.

## One-time listing promotions

| Country | Currency | Featured (7d) | Top of Search (3d) | Urgent (7d) | Homepage Featured (3d) |
|---|---|---:|---:|---:|---:|
| Ghana | GHS | 19 | 14 | 9 | 29 |
| Nigeria | NGN | 2,500 | 1,800 | 1,000 | 4,000 |
| Kenya | KES | 350 | 250 | 150 | 650 |
| South Africa | ZAR | 49 | 35 | 20 | 79 |
| Côte d'Ivoire | XOF | 1,800 | 1,300 | 650 | 3,000 |

Durations and mechanics are read from the existing promotion catalog, not
hardcoded in the price seeder.

## Applying prices on DEV

**Preferred:** Deploy the backend and Admin `dev` commits, sign into the
development dashboard and open **Markets → Ghana** (or another African
country). Click **Review suggested prices → Fill missing prices**. The
dashboard previews all four plans and four promotions in the market's currency
before writing. No SSH command is needed. The backend restricts these writes
to development/staging and audits who applied them. It never enables a market,
changes Brazil, changes the shared plan benefits, or overwrites an existing
admin price by default. A separate **Replace existing amounts** confirmation
requires an audit reason, and still leaves active/inactive choices untouched.

The equivalent CLI remains available if deploying without the Admin UI:

Deploy the backend `dev` commit first, then:

```bash
uv run python manage.py migrate --noinput
# Only if the existing Free/Basic/Pro/Business and promotion catalogs
# are missing: seed_marketplace_domain may refresh existing catalog benefits.
# Preview. This is read-only.
uv run python manage.py seed_africa_market_prices
# Populate missing records for every African market in the isolated DEV DB.
uv run python manage.py seed_africa_market_prices --apply
# Validate complete active prices. Read-only; exits nonzero on missing prices.
uv run python manage.py seed_africa_market_prices --verify
# Or seed and verify Ghana only while testing:
uv run python manage.py seed_africa_market_prices --country GH --apply
uv run python manage.py seed_africa_market_prices --country GH --verify
```

The command **refuses all price writes when `MARKETLIFT_ENV` is `production` / `prod`** (or any value other than `development`, `dev`, `staging`, `test`, `testing`). It must be run from the isolated DEV backend whose `DATABASE_URL` points to the *development Neon database*. An environment name alone cannot protect a mistakenly shared database URL; confirm the target DB before `--apply`. `--verify` and plain preview never write.

Use `--apply --overwrite --country GH` **only** when intentionally replacing
numeric prices in an existing market. Overwriting without an explicit `--country`
is refused, and seeding refuses mismatched market currencies before writing. No command changes an existing `active`
setting, the default market, the identity or payment provider, or a country's
enabled status. Existing manual/admin prices are preserved in normal `--apply`
mode. No database migration is required for the command.

If the command reports missing plan/product catalog records, review the
current catalog before deciding to run `seed_marketplace_domain`; that
command can refresh existing global plan and product definitions.

Run regression tests:

```bash
uv run python manage.py test \
  platform_settings.tests_africa_price_seeding \
  platform_settings.tests_markets
```

Verify in Admin -> Markets -> select each country -> plan and promotion prices.
Only publish/enroll a new market when provider onboarding, verification, legal
compliance, email, support, payouts and end-to-end billing have passed.

**Important:** Prices alone do not make a market launch-ready. Paystack merchant
capabilities and settlement currencies depend on the **business's country of
registration** and approved local service configuration. A Ghanaian Paystack
secret must not be assumed to collect NGN, KES, ZAR or XOF for one merchant
account. Country-specific accounts/merchant-of-record arrangements may be
necessary. Brazil's Stripe auto-renewal should not be advertised as automatic
Paystack recurring billing unless that provider flow is actually implemented.

## Domain strategy

Use a country-neutral brand + shared application as the canonical host, such as
`example.com/gh`, `example.com/ng`, `example.com/ke`,
`example.com/za` and `example.com/ci`. Country-specific domains
(`.gh`, `.com.gh`, `.ng`, etc.) can be optional entrypoints or redirects.
Marketlift also supports a shareable **canonical-market entry link**
such as `https://example.com/?market=GH` or
`https://example.com/?market=NG` once those markets are enabled. The
frontend validates the code against the public enabled-market catalog and
remembers the choice when browsing; a disabled country remains inaccessible.
Country-specific domains can **301/302 redirect** to their corresponding
canonical entry link without serving the app on another cookie origin. This
avoids duplicating authentication across country TLDs.

**Important:** This is client-side market selection, not server-side
country-path routing or localized canonical SEO. Deep-link routing such as
`/gh/listings/...` and separate country-host deployment are not implemented.
Do not point multiple new domains at the existing app until public `Host`,
CORS, CSRF, OAuth redirect URIs, cookie scope, sitemaps and payment return
URLs are configured and tested. Do not simply switch the existing
Brazil domain or assume that a new African brand/domain has been registered.

Ghana domain registration policy is maintained at https://www.nic.gh/.
