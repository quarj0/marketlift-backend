from django.contrib.auth import get_user_model
from django.test import TestCase

from accounts.services import update_profile


class PartialProfileUpdateTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            email="partial-profile@example.com",
            password="testpass123",
            full_name="Original Name",
            phone="+5511999999999",
        )

    def test_updating_one_profile_field_preserves_unsubmitted_fields(self):
        original_email = self.user.email
        original_name = self.user.full_name
        original_phone = self.user.phone
        original_country = self.user.country_code

        updated = update_profile(
            user=self.user,
            data={"bio": "Updated bio only"},
        )
        updated.refresh_from_db()

        self.assertEqual(updated.bio, "Updated bio only")
        self.assertEqual(updated.email, original_email)
        self.assertEqual(updated.full_name, original_name)
        self.assertEqual(updated.phone, original_phone)
        self.assertEqual(updated.country_code, original_country)

    def test_updating_name_does_not_require_location_fields(self):
        updated = update_profile(
            user=self.user,
            data={"full_name": "Changed Name"},
        )
        updated.refresh_from_db()

        self.assertEqual(updated.full_name, "Changed Name")
        self.assertEqual(updated.state, "")
        self.assertEqual(updated.city, "")

    def test_blank_phone_explicitly_clears_phone_without_touching_other_fields(self):
        original_email = self.user.email
        original_name = self.user.full_name

        updated = update_profile(user=self.user, data={"phone": ""})
        updated.refresh_from_db()

        self.assertIsNone(updated.phone)
        self.assertEqual(updated.email, original_email)
        self.assertEqual(updated.full_name, original_name)

    def test_buyer_can_change_account_country_and_currency_to_ghana(self):
        from accounts.services import get_account_settings
        from marketlift.markets.service import invalidate_market_cache
        from platform_settings.market_catalog import ensure_market_catalog
        from platform_settings.models import Market

        ensure_market_catalog()
        Market.objects.filter(code="GH").update(is_enabled=True)
        invalidate_market_cache()
        try:
            settings_row = get_account_settings(self.user)
            self.assertEqual(settings_row.currency, "BRL")
            update_profile(
                user=self.user,
                data={
                    "country_code": "GH", "state": "",
                    "state_code": "", "city": "", "district": "",
                },
            )
            self.user.refresh_from_db()
            settings_row.refresh_from_db()
            self.assertEqual(self.user.country_code, "GH")
            self.assertEqual(settings_row.currency, "GHS")
            self.assertEqual(self.user.city, "")
        finally:
            invalidate_market_cache()

    def test_country_switch_does_not_split_existing_seller_account(self):
        from django.core.exceptions import ValidationError
        from marketlift.markets.service import invalidate_market_cache
        from platform_settings.market_catalog import ensure_market_catalog
        from platform_settings.models import Market
        from sellers.models import SellerProfile

        ensure_market_catalog()
        Market.objects.filter(code="GH").update(is_enabled=True)
        invalidate_market_cache()
        seller = SellerProfile.objects.create(
            user=self.user, country_code="BR", display_name="Market Seller",
        )
        try:
            with self.assertRaises(ValidationError):
                update_profile(user=self.user, data={"country_code": "GH"})
            self.user.refresh_from_db()
            seller.refresh_from_db()
            self.assertEqual(self.user.country_code, "BR")
            self.assertEqual(seller.country_code, "BR")
        finally:
            invalidate_market_cache()
