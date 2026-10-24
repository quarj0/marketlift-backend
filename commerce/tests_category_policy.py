from django.test import TestCase

from categories.models import Category
from commerce.policy_models import CategoryCommercePolicy
from commerce.services import resolve_category_policy


class CategoryCheckoutDefaultsTests(TestCase):
    def test_flash_drive_category_inherits_optional_electronics_checkout(self):
        root = Category.objects.create(slug="electronics", name="Electronics")
        computers = Category.objects.create(slug="computers", name="Computers", parent=root)
        storage = Category.objects.create(slug="flash-drives", name="Flash drives", parent=computers)
        policy = resolve_category_policy(storage)
        self.assertEqual(policy.mode, "optional")
        self.assertTrue(policy.shipping_allowed)
        self.assertTrue(policy.local_delivery_allowed)
        self.assertTrue(policy.pickup_allowed)
        self.assertTrue(policy.requires_verified_seller)

    def test_explicit_parent_restriction_overrides_goods_default(self):
        root = Category.objects.create(slug="electronics", name="Electronics")
        child = Category.objects.create(slug="computers", name="Computers", parent=root)
        CategoryCommercePolicy.objects.create(category=root, mode="disabled")
        self.assertEqual(resolve_category_policy(child).mode, "disabled")

    def test_leaf_override_precedes_parent_policy(self):
        root = Category.objects.create(slug="electronics", name="Electronics")
        child = Category.objects.create(slug="flash-drives", name="Flash drives", parent=root)
        CategoryCommercePolicy.objects.create(category=root, mode="enabled")
        CategoryCommercePolicy.objects.create(category=child, mode="disabled")
        self.assertEqual(resolve_category_policy(child).mode, "disabled")

    def test_inspection_and_unknown_categories_remain_classified(self):
        for slug in ["vehicles", "property", "services", "jobs", "unreviewed-category"]:
            with self.subTest(slug=slug):
                category = Category.objects.create(slug=slug, name=slug)
                self.assertEqual(resolve_category_policy(category).mode, "disabled")
