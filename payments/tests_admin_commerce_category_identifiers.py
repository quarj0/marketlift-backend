"""The admin commerce policy editor sends category UUIDs, public clients use slugs."""

from django.test import TestCase

from categories.models import Category
from commerce.graphql.category_lookup import get_commerce_category


class CommerceCategoryIdentifierTests(TestCase):
    def setUp(self):
        self.category = Category.objects.create(
            slug="electronics-marketlift-commerce",
            name="Electronics",
        )

    def test_admin_uuid_identifier_resolves(self):
        self.assertEqual(
            get_commerce_category(str(self.category.id)).pk,
            self.category.pk,
        )

    def test_public_slug_identifier_resolves(self):
        self.assertEqual(
            get_commerce_category(self.category.slug, select_parent=True).pk,
            self.category.pk,
        )

    def test_unknown_identifier_still_returns_does_not_exist(self):
        with self.assertRaises(Category.DoesNotExist):
            get_commerce_category("category-does-not-exist")
