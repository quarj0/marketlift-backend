# African market launch pricing

**Status:** Suggested starting prices, not real-time FX conversions. Review commercial levels before the public launch.

No Brazil prices, existing custom prices, plan benefit limits, market enablement, or payment settings are changed. The Free plan remains free and annual billing equals ten months of monthly billing (two months saved).

## Seller subscriptions

| Market | Currency | Basic monthly | Pro monthly | Business monthly | Basic yearly | Pro yearly | Business yearly |
|---|---|---:|---:|---:|---:|---:|---:|
| Ghana | GHS | 49 | 119 | 249 | 490 | 1,190 | 2,490 |
| Nigeria | NGN | 6,000 | 14,000 | 30,000 | 60,000 | 140,000 | 300,000 |
| Kenya | KES | 600 | 1,400 | 3,000 | 6,000 | 14,000 | 30,000 |
| South Africa | ZAR | 99 | 219 | 449 | 990 | 2,190 | 4,490 |
| Côte d'Ivoire | XOF | 2,900 | 6,500 | 14,000 | 29,000 | 65,000 | 140,000 |

## Listing promotion products

| Market | Featured / 7 days | Top Search / 3 days | Urgent / 7 days | Homepage / 3 days |
|---|---:|---:|---:|---:|
| Ghana (GHS) | 25 | 20 | 12 | 39 |
| Nigeria (NGN) | 3,000 | 2,500 | 1,500 | 4,500 |
| Kenya (KES) | 250 | 200 | 120 | 400 |
| South Africa (ZAR) | 39 | 29 | 19 | 59 |
| Côte d'Ivoire (XOF) | 1,500 | 1,000 | 650 | 2,200 |

Existing benefits stay global: Free has 5 active listings; Basic 25; Pro 100 with 4 promotion credits per month; Business 300 with 12 promotion credits per month. Other visibility, analytics and storefront benefits remain unchanged. Global image upload limit is currently 3–6; the old Basic plan description of 10 images is an outdated claim, not an actual extra entitlement.

## Apply in dev

Migration platform_settings.0008_african_market_price_catalog seeds missing prices for existing plans/products. It never enables countries, touches Brazil or overwrites an admin-entered price.

Preview first, then use the safe country-price command. If the plan and promotion definition rows do not exist yet, choose --bootstrap-catalog to add **only missing** standard definitions; do not run the older seed_marketplace_domain just to create prices, as it updates existing plan definitions.

    uv run python manage.py seed_market_prices
    uv run python manage.py seed_market_prices --market GH --apply
    uv run python manage.py seed_market_prices --apply --bootstrap-catalog
    uv run python manage.py test platform_settings.tests_african_pricing platform_settings.tests_markets

Without --apply, seed_market_prices only previews. --apply inserts missing country rows and preserves existing custom/inactive prices. --bootstrap-catalog also preserves existing seller plan features and promotion definitions. Adjust pricing later in Admin -> Markets -> country -> Plan prices / Promotion prices.

The amounts are major currency units. The Paystack API uses scaled subunits; XOF must still be multiplied by 100 for transport even though prices have no decimal fraction.

No extra environment variables are required for the price catalog. Payment-provider readiness remains independent: country-specific merchant setup, webhooks, identity requirements and banking/payout eligibility must be confirmed before enabling each market.

## Country domains

Prefer one independent pan-African brand domain and the market selector initially. Optional future routes such as example.com/gh, /ng, /ke, /za and /ci need route and SEO implementation; they are **not** implemented just by creating new DNS records. Country domains can redirect to those paths. The existing Brazil .com.br address may remain separate during a planned migration.
