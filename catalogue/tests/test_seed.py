from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from catalogue.constants import WHOLE_SELLER_MANDATORY
from catalogue.models import Category, CategoryDocumentRequirement, DocumentType, ProductVariant
from catalogue.seed import seed_catalogue


class SeedCatalogueTests(TestCase):
    def test_first_run_creates_expected_rows(self):
        counts = seed_catalogue()
        self.assertEqual(counts[('DocumentType', 'created')], 15)
        self.assertEqual(counts[('Category', 'created')], 8)
        self.assertEqual(counts[('CategoryDocumentRequirement', 'created')], 26)

    def test_second_run_changes_nothing(self):
        seed_catalogue()
        counts_before = (
            DocumentType.objects.count(),
            Category.objects.count(),
            CategoryDocumentRequirement.objects.count(),
        )
        counts = seed_catalogue()
        self.assertEqual(counts.get(('DocumentType', 'created'), 0), 0)
        self.assertEqual(counts.get(('Category', 'created'), 0), 0)
        self.assertEqual(counts.get(('CategoryDocumentRequirement', 'created'), 0), 0)
        self.assertEqual(counts.get(('CategoryDocumentRequirement', 'updated'), 0), 0)
        self.assertEqual(
            counts_before,
            (
                DocumentType.objects.count(),
                Category.objects.count(),
                CategoryDocumentRequirement.objects.count(),
            ),
        )

    def test_management_command_prints_counts_and_is_idempotent(self):
        out = StringIO()
        call_command('seed_catalogue', stdout=out)
        self.assertIn('DocumentType: created 15', out.getvalue())
        out_again = StringIO()
        call_command('seed_catalogue', stdout=out_again)
        self.assertIn('DocumentType: created 0', out_again.getvalue())

    def test_every_seeded_requirement_needs_verification(self):
        seed_catalogue()
        self.assertTrue(CategoryDocumentRequirement.objects.exists())
        self.assertFalse(CategoryDocumentRequirement.objects.filter(needs_verification=False).exists())

    def test_two_level_categories_are_seeded(self):
        seed_catalogue()
        pickles = Category.objects.get(slug='pickles-and-preserves')
        self.assertEqual(pickles.parent.name, 'Food')

    def test_food_rules_apply_to_food_subcategories(self):
        seed_catalogue()
        pickles = Category.objects.get(slug='pickles-and-preserves')
        self.assertTrue(
            CategoryDocumentRequirement.objects.filter(
                category=pickles, document_type__code='FSSAI_LICENCE', is_mandatory=True
            ).exists()
        )

    def test_shg_documents_apply_only_to_shg_sellers_in_every_category(self):
        seed_catalogue()
        shg_rows = CategoryDocumentRequirement.objects.filter(
            document_type__code__in=['SHG_REGISTRATION', 'GROUP_RESOLUTION']
        )
        self.assertEqual(shg_rows.count(), 16)
        for row in shg_rows:
            self.assertEqual(row.applies_when, {'entity_type': ['SHG']})

    def test_whole_seller_documents_are_not_category_requirements(self):
        seed_catalogue()
        for code in WHOLE_SELLER_MANDATORY:
            with self.subTest(code=code):
                self.assertFalse(CategoryDocumentRequirement.objects.filter(document_type__code=code).exists())

    def test_no_gst_rates_or_hsn_codes_are_seeded(self):
        seed_catalogue()
        self.assertFalse(ProductVariant.objects.exists())
