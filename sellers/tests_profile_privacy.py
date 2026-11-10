import importlib
from types import SimpleNamespace

from django.apps import apps
from django.db import connection
from django.test import TestCase

from accounts.models import User
from accounts.services import update_profile
from sellers.graphql.mappers import seller_to_type
from sellers.models import SellerProfile, SellerSettings


class UnifiedProfilePrivacyTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="private@example.com",
            full_name="Private Legal Name",
            phone="+5511999999999",
            state="São Paulo",
            state_code="SP",
            city="São Paulo",
            bio="Private account note",
        )
        self.seller = SellerProfile.objects.create(
            user=self.user,
            display_name="Public Shop",
            public_phone="+5521999999999",
            public_location={
                "state": "Rio de Janeiro",
                "state_code": "RJ",
                "city": "Rio de Janeiro",
            },
            bio="Public shop biography",
        )
        self.client.force_login(self.user)

    def mutate(self, data):
        return self.client.post(
            "/graphql/",
            {
                "query": "mutation EditPublic($input: SellerProfileInput!) { updateMySellerProfile(input: $input) { id name phone bio location { stateCode city } } }",
                "variables": {"input": data},
            },
            content_type="application/json",
        ).json()

    def test_new_seller_does_not_publish_private_contact_location_or_name(self):
        self.seller.public_phone = ""
        self.seller.public_location = {}
        self.seller.display_name = ""
        result = seller_to_type(self.seller)
        self.assertIsNone(result.phone)
        self.assertEqual(result.location.city, "")
        self.assertEqual(result.name, "Seller")
        self.assertNotEqual(result.name, self.user.email)

    def test_private_updates_do_not_change_published_details(self):
        update_profile(
            user=self.user,
            data={
                "full_name": "Changed Legal Name",
                "phone": "+5531999999999",
                "bio": "Changed private note",
                "state": "Minas Gerais",
                "state_code": "MG",
                "city": "Belo Horizonte",
            },
        )
        self.seller.refresh_from_db()
        result = seller_to_type(self.seller)
        self.assertEqual(result.name, "Public Shop")
        self.assertEqual(result.phone, "+5521999999999")
        self.assertEqual(result.location.city, "Rio de Janeiro")
        self.assertEqual(result.bio, "Public shop biography")

    def test_public_editor_does_not_mutate_private_account(self):
        result = self.mutate(
            {
                "displayName": "New Shop",
                "publicPhone": "+5541999999999",
                "publicLocation": {
                    "state": "Paraná",
                    "stateCode": "PR",
                    "city": "Curitiba",
                },
                "bio": "New public biography",
                "showPhone": False,
            }
        )
        self.assertNotIn("errors", result)
        self.user.refresh_from_db()
        self.assertEqual(self.user.full_name, "Private Legal Name")
        self.assertEqual(self.user.phone, "+5511999999999")
        self.assertEqual(self.user.city, "São Paulo")
        self.assertEqual(self.user.bio, "Private account note")
        self.seller.refresh_from_db()
        self.assertEqual(self.seller.public_phone, "+5541999999999")
        self.assertIsNone(seller_to_type(self.seller).phone)
        owner = self.client.post(
            "/graphql/",
            {"query": "{ mySellerProfile { phone bio } }"},
            content_type="application/json",
        ).json()
        self.assertEqual(owner["data"]["mySellerProfile"]["phone"], "+5541999999999")

    def test_owner_editor_is_authenticated_and_public_query_respects_visibility(self):
        SellerSettings.objects.create(user_profile=self.seller, show_phone=False)
        self.client.logout()
        response = self.client.post(
            "/graphql/",
            {"query": "{ mySellerProfile { phone } }"},
            content_type="application/json",
        ).json()
        self.assertIn("errors", response)
        response = self.client.post(
            "/graphql/",
            {
                "query": "query($id: ID!) { seller(id:$id) { name phone bio location { city } } }",
                "variables": {"id": str(self.seller.pk)},
            },
            content_type="application/json",
        ).json()
        public = response["data"]["seller"]
        self.assertIsNone(public["phone"])
        self.assertEqual(public["name"], "Public Shop")
        self.assertNotIn(self.user.email, str(public))
        self.assertNotIn(self.user.phone, str(public))
        self.assertNotIn(self.user.full_name, str(public))

    def test_validation_errors_do_not_partially_change_public_details(self):
        for invalid in [
            {"publicPhone": "invalid"},
            {"publicLocation": {"stateCode": "SP"}},
            {"bio": "x" * 241},
        ]:
            with self.subTest(invalid=invalid):
                response = self.mutate(
                    {"displayName": "Must not save", "showPhone": False, **invalid}
                )
                self.assertIn("errors", response)
                self.seller.refresh_from_db()
                self.assertEqual(self.seller.display_name, "Public Shop")

    def test_public_fields_can_be_cleared_without_clearing_account_details(self):
        response = self.mutate({"publicPhone": "", "publicLocation": {}, "bio": ""})
        self.assertNotIn("errors", response)
        self.assertIsNone(response["data"]["updateMySellerProfile"]["phone"])
        self.user.refresh_from_db()
        self.assertEqual(self.user.phone, "+5511999999999")
        self.assertEqual(self.user.city, "São Paulo")

    def test_backfill_preserves_previously_public_details_without_publishing_private_bio(
        self,
    ):
        self.seller.public_phone = ""
        self.seller.public_location = {}
        self.seller.display_name = ""
        self.seller.bio = ""
        self.seller.save()
        migration = importlib.import_module(
            "sellers.migrations.0008_sellerprofile_bio_sellerprofile_public_location_and_more"
        )
        migration.preserve_public_details(apps, SimpleNamespace(connection=connection))
        self.seller.refresh_from_db()
        self.assertEqual(self.seller.public_phone, self.user.phone)
        self.assertEqual(self.seller.public_location["city"], self.user.city)
        self.assertEqual(self.seller.display_name, self.user.full_name)
        self.assertEqual(self.seller.bio, "")
