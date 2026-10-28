# Africa market launch pricing (initial proposal, October 2026)

**These are proposed starter prices, not live FX conversions or price-market research.** The operator can edit every amount in Admin → Markets without redeployment. Existing admin prices are preserved by the seed command unless explicitly overwritten. No market is enabled automatically; provider onboarding and identity readiness remain required.

## Seller subscription prices

The Free plan is free in every market. All paid annual plans are **10 times the monthly fee** (equivalent to two months free). The existing **plan entitlements are shared across all markets**: prices change, features do not.

| Market | Currency | Basic / month | Pro / month | Business / month | Basic / year | Pro / year | Business / year |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Ghana | GHS | 60 | 150 | 350 | 600 | 1,500 | 3,500 |
| Nigeria | NGN | 9,000 | 18,000 | 42,000 | 90,000 | 180,000 | 420,000 |
| Kenya | KES | 750 | 1,800 | 4,200 | 7,500 | 18,000 | 42,000 |
| South Africa | ZAR | 100 | 220 | 500 | 1,000 | 2,200 | 5,000 |
| Côte d'Ivoire | XOF | 4,000 | 9,000 | 20,000 | 40,000 | 90,000 | 200,000 |

**Brazil is deliberately excluded**. Existing BRL prices and Stripe subscriptions remain unchanged.

### Shared plan features

| Plan | Active listing limit | Included promotion credits | Other existing benefits |
| --- | ---: | ---: | --- |
| Free | 5 | 0 | Standard visibility and basic seller profile |
| Basic | 25 | 0 | Enhanced visibility and basic statistics as configured |
| Pro | 100 | 4 per month | Priority visibility, analytics, verified-seller tools |
| Business | 300 | 12 per month | Storefront, advanced analytics, priority support |

The backend owns actual limits and authorization. For example, listing media count is a **platform-level** setting rather than an entitlement unique to Basic, and the marketplace's media cap may be lower than legacy Basic-plan copy. Do not advertise an unavailable photo allowance. Annual plans continue receiving their monthly credit allotment on the existing refresh cycle.

## One-time listing promotions

| Market | Featured (7d) | Top of Search (3d) | Urgent (7d) | Homepage Featured (3d) |
| --- | ---: | ---: | ---: | ---: |
| Ghana (GHS) | 30 | 25 | 15 | 45 |
| Nigeria (NGN) | 3,500 | 2,500 | 1,800 | 5,000 |
| Kenya (KES) | 320 | 220 | 140 | 480 |
| South Africa (ZAR) | 40 | 30 | 18 | 60 |
| Côte d'Ivoire (XOF) | 1,600 | 1,200 | 700 | 2,500 |

Duration and features are the existing global promotion products, not unique codepaths per market.

## Deploy and configure on DEV

1. Deploy the Marketlift backend `dev` code to the **dev** app. No new migration or payment-provider environment variable is required for pricing itself.
2. Ensure the shared plan and promotion products are already present. If missing, seed the core catalog first using the existing `seed_marketplace_domain` command, but review it because it also updates some existing plan/category fields.
3. Preview prices without writes:
   ```sh
   uv run python manage.py seed_african_market_prices
   ```
4. Fill missing price rows for all five African markets:
   ```sh
   uv run python manage.py seed_african_market_prices --apply
   ```
   Or Ghana only:
   ```sh
   uv run python manage.py seed_african_market_prices --market GH --apply
   ```
5. Go to Admin → Markets to review prices, pricing readiness and each country's payment/identity setup. Adjust market amounts with the existing price editors.

The command is **idempotent** and **does not overwrite** existing market price rows, even intentionally inactive ones. To replace existing numeric values for one explicit market, use `--market GH --apply --overwrite`; inactive prices remain inactive. It never switches the default market, enables a country, changes plan benefits or touches Brazil.

Active paid plans created after the seed need explicit per-market prices in the admin; readiness intentionally fails when required prices are missing.

Regression test:
```sh
uv run python manage.py test platform_settings.tests_african_prices platform_settings.tests_markets
```

## Payment-provider and launch note

Seeding pricing is **not** enabling billing or taking real payments. Ghana's Paystack and Didit setup must pass live checks separately. Paystack's public support page identifies Nigeria, Ghana, South Africa and Kenya as the supported merchant-registration markets (check current eligibility, credentials and methods separately for each). **Côte d'Ivoire is pricing-ready only** until its payment provider/merchant onboarding is independently verified. Never activate a market merely because it has a complete price table.

Provider sources:
- https://support.paystack.com/en/articles/2130562
- https://support.paystack.com/en/articles/2130690

## Domain structure

**No need for six separate backend deployments.** Prefer a new **country-neutral brand domain** (illustrative: `brand.example`) serving paths `/gh/`, `/ng/`, `/ke/`, `/za/`, `/ci/`. Local country domains (`.gh`, `.com.gh`, `.ng`, etc.) may redirect to the canonical country path, or be mapped directly with matching canonical/`hreflang` rules. Do not register or configure the placeholder domain.

The current marketplace implements market selection through the public market capabilities endpoint and a browser selection; **country-path routing and canonical SEO are not implemented just by purchasing domains**. Implement and test that route mapping, login cookie scope, redirects and international SEO after a primary domain has been selected. Preserve Brazil's current `marketlift.com.br` until Brazil migration plans are final.

References:
- https://developers.google.com/search/docs/specialty/international/managing-multi-regional-sites
- https://www.nic.gh/documents/GH_Registration_Domain_Name_Policy.pdf
