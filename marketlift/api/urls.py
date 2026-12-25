from django.urls import include, path

from notifications.views import marketing_unsubscribe
from listings.translation_api import PublicListingTranslationsView

from .sitemaps import SitemapView
from .telemetry import WebVitalsView
from .views import health, maintenance_status, market_profile, readiness

urlpatterns = [
    path("listing-translations/", PublicListingTranslationsView.as_view(), name="public-listing-translations"),
    path("notifications/unsubscribe/<str:token>/", marketing_unsubscribe, name="marketlift-marketing-unsubscribe"),
    path("telemetry/web-vitals/", WebVitalsView.as_view(), name="web-vitals"),
    path("sitemap/", SitemapView.as_view(), name="sitemap-data"),
    path("health/", health, name="health"),
    path("health/maintenance/", maintenance_status, name="maintenance-status"),
    path("market/", market_profile, name="market-profile"),
    path("ready/", readiness, name="readiness"),
    path("delivery/", include("commerce.delivery_api")),
    path("auth/", include("marketlift.api.auth.urls")),
    path("search/", include("marketlift.api.search.urls")),
    path("locations/", include("marketlift.api.locations.urls")),
    path("messaging/", include("messaging.api.urls")),
    path("uploads/", include("uploads.api.urls")),
    path("webhooks/", include("payments.api.urls")),
]
