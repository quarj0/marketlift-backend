from django.core.exceptions import ValidationError
from django.test import TestCase

from categories.models import Category, CategoryField, CategoryFieldOption
from listings.models import ListingAttribute
from listings.services import validate_listing_payload


class JobEmploymentMultiselectTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        jobs = Category.objects.create(
            slug="jobs", name="Jobs",
            pricing_mode=Category.PricingMode.OPTIONAL,
            condition_enabled=False, condition_required=False,
        )
        cls.category = Category.objects.create(
            slug="test-jobs", name="Test jobs", parent=jobs,
            pricing_mode=Category.PricingMode.OPTIONAL,
            condition_enabled=False, condition_required=False,
        )
        cls.field = CategoryField.objects.create(
            category=cls.category,
            key="employment_type",
            label="Employment type",
            field_type=CategoryField.FieldType.MULTISELECT,
            required=True,
            filterable=True,
        )
        for index, (value, label) in enumerate([
            ("full-time", "Full-time"), ("part-time", "Part-time"),
            ("remote", "Remote"),
        ]):
            CategoryFieldOption.objects.create(
                field=cls.field, value=value, label=label, sort_order=index
            )

    def validate(self, value):
        return validate_listing_payload(
            category=self.category,
            price=None,
            condition="",
            attributes={"employment_type": value},
        )

    def test_accepts_multiple_choices(self):
        result = self.validate(["full-time", "Remote"])
        self.assertEqual(result["employment_type"][1], ["full-time", "remote"])

    def test_rejects_missing_choices(self):
        with self.assertRaises(ValidationError) as caught:
            self.validate([])
        self.assertIn("employment_type", caught.exception.message_dict)

    def test_rejects_unknown_choices(self):
        with self.assertRaises(ValidationError) as caught:
            self.validate(["remote", "unsupported"])
        self.assertIn("employment_type", caught.exception.message_dict)

    def test_legacy_single_choice_is_accepted(self):
        result = self.validate("part-time")
        self.assertEqual(result["employment_type"][1], ["part-time"])

    def test_saved_multi_choice_roundtrips(self):
        record = ListingAttribute(
            field_type_snapshot="multiselect",
            text_value='["full-time", "remote"]',
        )
        self.assertEqual(record.value, ["full-time", "remote"])
        legacy = ListingAttribute(
            field_type_snapshot="multiselect",
            text_value="remote",
        )
        self.assertEqual(legacy.value, ["remote"])
