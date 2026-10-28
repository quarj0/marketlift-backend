# Market configuration

Marketlift's marketplace domain is country-neutral. Country availability is now a **database/admin business setting**, not an environment-variable deployment decision.

`MARKETLIFT_MARKET_CODE` remains only a bootstrap and pre-migration fallback. On the first market-catalog migration, that code is enabled and made the default. After that, administrators can enable/disable countries and switch the default market without editing `.env` or restarting the application.

Supported built-in profiles:

| Code | Country | Locale | Currency | Default service-payment provider | Identity label |
| --- | --- | --- | --- | --- | --- |
| BR | Brazil | pt-BR | BRL | Stripe | CPF |
| GH | Ghana | en-GH | GHS | Paystack | Ghana Card |
| NG | Nigeria | en-NG | NGN | Paystack | NIN |
| KE | Kenya | en-KE | KES | Paystack | National ID |
| ZA | South Africa | en-ZA | ZAR | Paystack | South African ID |
| CI | Côte d’Ivoire | fr-CI | XOF | Paystack | National ID |

## Admin-managed settings

The `Market` configuration controls:

- enabled/disabled state;
- default market;
- service-payment provider;
- enabled payment methods (restricted to methods supported by the country profile);
- identity provider identifier;
- display order.

The structural country definition (ISO code, locale, currency, timezone, identity label, location mode) remains code-controlled so an admin cannot accidentally turn Ghana into a BRL/Portuguese market.

The admin GraphQL surface exposes:

- `adminMarkets`
- `updateMarket`
- `adminSellerPlanMarketPrices`
- `setSellerPlanMarketPrice`
- `adminPromotionMarketPrices`
- `setPromotionMarketPrice`

`GET /api/v1/market/` exposes the current default and every enabled market for the marketplace frontend. `GET /api/market/` is retained as a backward-compatible alias.

## Per-market prices

Seller plans and promotion products use explicit market prices. A numeric legacy price is **not** silently reused in another currency.

Example:

- Ghana Pro: GH₵150/month (starter price)
- Nigeria Pro: ₦18,000/month (starter price)
- Brazil Pro: retain the existing admin-defined BRL price

A paid plan/promotion without a price for a market is not offered there. `adminMarkets.pricingReady` and `pricingIssues` tell the admin UI what is still missing.

The original migration copies existing legacy prices only into the bootstrap/default market. The opt-in `seed_african_market_prices` command previews and then adds missing African-market plan/promotion prices without overwriting existing admin choices or enabling markets. See [African market pricing](AFRICAN_MARKET_PRICING.md).

## Secrets stay outside the database

Admin settings choose a country-supported payment provider (currently Stripe for Brazil and Paystack for supported African billing markets, with legacy Brazil alternatives), or `disabled`; credentials remain environment/secret-store values:

```env
PAYSTACK_SECRET_KEY=...
PAYSTACK_PUBLIC_KEY=...
MERCADO_PAGO_ACCESS_TOKEN=...
MERCADO_PAGO_WEBHOOK_SECRET=...
```

Seller subscription/promotion charges remain separate from optional buyer-to-seller marketplace checkout. The existing country-aware commerce flow uses Stripe Connect for Brazil and a separately gated Paystack checkout/payout flow for Ghana. Other countries must not be presented as commerce-ready until their provider onboarding, checkout, settlement and identity integration is tested.

## Identity verification

Country-specific identity provider selection is admin-managed, but provider credentials remain secrets. Identity numbers continue to be normalized, hashed and masked; plaintext identity values are not persisted.

## Search

The natural-language parser accepts BRL plus common African-market currency forms such as `GH₵6,000`, `₦1.5m`, `KSh 1.8m`, `R 25 000` and `FCFA 500000`. Search and location validation enforce enabled markets from the database catalog.
