"""End-to-end preference and delivery regression coverage (no external mail sent)."""
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import AccountSettings, User
from categories.models import Category
from listings.models import Listing, RecentlyViewedListing, SavedListing
from notifications.marketing import (
    create_campaign, dispatch_campaign_batch, queue_campaign, unsubscribe_url,
)
from notifications.models import (
    MarketingCampaign, MarketingCampaignRecipient, Notification,
    RecommendationHistory,
)
from notifications.recommendations import recommend_for_user
from notifications.tasks import _deliver_notification_email_once, _email_enabled
from saved_searches.models import SavedSearch
from saved_searches.services import process_saved_search
from sellers.models import SellerProfile


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    MARKETLIFT_FRONTEND_URL="https://dev.marketlift.com.br",
    ANYMAIL={"RESEND_API_KEY": "test-key-do-not-send"},
)
class SettingsDeliveryIntegrationTests(TestCase):
    def user(self, name, *, verified=True, marketing=False, recommended=True):
        user = User.objects.create_user(
            email=f"{name}@example.com", password="test-pass",
            full_name=name, country_code="BR",
            email_verified_at=timezone.now() if verified else None,
        )
        AccountSettings.objects.create(
            user=user, marketing_emails=marketing,
            email_recommendations=recommended,
        )
        return user

    def listing(self, owner, category, title="New listing", status="published", country="BR"):
        seller = SellerProfile.objects.create(user=owner, display_name=owner.full_name)
        return Listing.objects.create(
            seller=seller, category=category, title=title,
            description="Item details", city="Sao Paulo", state="SP",
            state_code="SP", status=status, country_code=country,
            published_at=timezone.now(),
        )

    def test_recommendations_are_relevant_nonrepeating_and_weekly(self):
        buyer = self.user("buyer")
        owner = self.user("owner")
        category = Category.objects.create(slug="phones-recs", name="Phones", active=True)
        old = self.listing(owner, category, "Saved phone")
        upcoming = Listing.objects.create(
            seller=old.seller, category=category, title="Fresh phone",
            description="New", city="Sao Paulo", state="SP",
            state_code="SP", status="published", country_code="BR",
            published_at=timezone.now(),
        )
        SavedListing.objects.create(user=buyer, listing=old)
        first = recommend_for_user(user=buyer)
        self.assertIsNotNone(first)
        self.assertEqual(first.notification_type, "recommendation")
        self.assertEqual(first.data["listingId"], str(upcoming.pk))
        self.assertEqual(RecommendationHistory.objects.filter(user=buyer).count(), 1)
        self.assertIsNone(recommend_for_user(user=buyer))
        # With time advanced, the same listing is not recommended a second time.
        self.assertIsNone(recommend_for_user(user=buyer, now=timezone.now() + timedelta(days=8)))

    def test_recommendations_respect_disabled_preference(self):
        buyer = self.user("no-rec", recommended=False)
        owner = self.user("rec-owner")
        category = Category.objects.create(slug="gadgets-no-rec", name="Gadgets")
        SavedListing.objects.create(user=buyer, listing=self.listing(owner, category))
        self.assertIsNone(recommend_for_user(user=buyer))
        self.assertEqual(Notification.objects.filter(user=buyer).count(), 0)

    def test_saved_search_alert_uses_recommendations_email_preference(self):
        user = self.user("search", recommended=False)
        owner = self.user("search-owner")
        category = Category.objects.create(slug="saved-search-test", name="Electronics")
        result_listing = self.listing(owner, category)
        search = SavedSearch.objects.create(
            user=user, name="Accessories", criteria={"q": "phone"},
            active=True, alerts_enabled=True,
        )
        with patch("saved_searches.services.matching_listings", return_value=[result_listing]):
            process_saved_search(search)
        item = Notification.objects.get(user=user)
        self.assertEqual(item.notification_type, "saved_search")
        self.assertFalse(_email_enabled(item))
        # Existing push preferences for listing alerts still govern saved-search push.
        from notifications.services import push_enabled_for_notification
        self.assertTrue(push_enabled_for_notification(item))

    def test_messaging_and_listing_email_toggles_are_applied_at_delivery(self):
        user = self.user("toggles")
        prefs = user.settings
        prefs.email_messages = False
        prefs.email_listing_updates = False
        prefs.save(update_fields=("email_messages", "email_listing_updates"))
        message = Notification.objects.create(
            user=user, notification_type="message", title="Message", body="Hello"
        )
        listing = Notification.objects.create(
            user=user, notification_type="listing", title="Listing", body="Status update"
        )
        self.assertEqual(_deliver_notification_email_once(str(message.pk)), "preference-disabled")
        self.assertEqual(_deliver_notification_email_once(str(listing.pk)), "preference-disabled")
        self.assertEqual(len(mail.outbox), 0)

    def test_marketing_opt_in_audience_and_idempotent_batch(self):
        admin = self.user("admin")
        opted = self.user("opted", marketing=True)
        self.user("not-opted", marketing=False)
        self.user("unverified", verified=False, marketing=True)
        campaign = create_campaign(
            actor=admin, subject="Marketlift announcement",
            body="An exciting announcement for Marketlift subscribers.",
        )
        with self.captureOnCommitCallbacks(execute=False):
            queue_campaign(actor=admin, campaign_id=campaign.pk)
            self.assertEqual(dispatch_campaign_batch(campaign.pk), 1)
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, MarketingCampaign.Status.DISPATCHED)
        self.assertEqual(
            list(MarketingCampaignRecipient.objects.filter(campaign=campaign).values_list("user_id", flat=True)),
            [opted.pk],
        )
        self.assertEqual(dispatch_campaign_batch(campaign.pk), 0)
        self.assertEqual(Notification.objects.filter(notification_type="marketing").count(), 1)

    def test_unsubscribe_is_confirmed_by_post_not_link_prefetch(self):
        admin = self.user("mailer")
        opted = self.user("receives", marketing=True)
        note = Notification.objects.create(
            user=opted, title="News", body="This is the news",
            notification_type="marketing",
        )
        self.assertEqual(_deliver_notification_email_once(str(note.pk)), "sent")
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertIn("List-Unsubscribe", msg.extra_headers)
        self.assertIn("List-Unsubscribe-Post", msg.extra_headers)
        self.assertIn("Unsubscribe:", msg.body)
        url = unsubscribe_url(opted)
        path = url.removeprefix("https://api-dev.marketlift.com.br")
        self.assertTrue(path.startswith("/api/v1/notifications/unsubscribe/"))
        self.assertEqual(self.client.get(path).status_code, 200)
        opted.settings.refresh_from_db()
        self.assertTrue(opted.settings.marketing_emails)
        self.assertEqual(self.client.post(path).status_code, 200)
        opted.settings.refresh_from_db()
        self.assertFalse(opted.settings.marketing_emails)
        self.assertEqual(self.client.post(path).status_code, 200)
        self.assertEqual(len(mail.outbox), 1)

    def test_marketing_opt_out_between_queue_and_email_suppresses_delivery(self):
        opted = self.user("late-opt-out", marketing=True)
        note = Notification.objects.create(
            user=opted, title="Campaign", body="Please read",
            notification_type="marketing",
        )
        opted.settings.marketing_emails = False
        opted.settings.save(update_fields=("marketing_emails", "updated_at"))
        self.assertEqual(_deliver_notification_email_once(str(note.pk)), "preference-disabled")
        self.assertEqual(len(mail.outbox), 0)

    def test_marketing_without_settings_row_is_not_assumed_opted_in(self):
        unconfigured = User.objects.create_user(
            email="no-account-settings@example.com",
            full_name="No preferences", password="test-pass",
            email_verified_at=timezone.now(),
        )
        msg = Notification.objects.create(
            user=unconfigured, title="Marketing", body="No consent",
            notification_type="marketing",
        )
        self.assertEqual(_deliver_notification_email_once(str(msg.pk)), "preference-disabled")
        self.assertEqual(len(mail.outbox), 0)
