from django.conf import settings
from django.contrib import admin
from django.urls import include, path
from django.views.decorators.cache import never_cache
from commerce.stripe_webhooks import stripe_connect_webhook, stripe_webhook
from payments.stripe_billing_webhook import stripe_billing_webhook
from marketlift.api.views import market_profile
from marketlift.graphql.schema import schema
from marketlift.graphql.views import MarketliftGraphQLView
from verifications.webhooks import didit_webhook

urlpatterns = [
    path("api/v1/webhooks/didit/", didit_webhook, name="didit-webhook"),
    path("admin/", admin.site.urls),
    path("api/v1/webhooks/stripe/", stripe_webhook, name="stripe-webhook"),
    path("api/v1/webhooks/stripe/billing/", stripe_billing_webhook, name="stripe-billing-webhook"),
    path(
        "api/v1/webhooks/stripe/connect/",
        stripe_connect_webhook,
        name="stripe-connect-webhook",
    ),
    # Canonical public API remains versioned under /api/v1/. Keep the older
    # market-capabilities URL as a compatibility alias so deployed clients do
    # not receive a 404 during the multi-market migration.
    path("api/market/", market_profile, name="market-profile-compat"),
    path("api/v1/", include("marketlift.api.urls")),
    path(
        "graphql/",
        never_cache(
            MarketliftGraphQLView.as_view(
                schema=schema,
                graphql_ide=(
                    "graphiql" if settings.MARKETLIFT_GRAPHQL_IDE_ENABLED else None
                ),
                # Public server-rendered frontend queries use GET. Strawberry still
                # rejects mutations over GET; POST mutations retain CSRF protection.
                allow_queries_via_get=True,
            )
        ),
        name="graphql",
    ),
]
