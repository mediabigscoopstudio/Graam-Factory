from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase

from catalogue.claims import CLAIMS
from catalogue.gst import ALLOWED_GST_SLABS, validate_gst_rate
from catalogue.models import Category, CategoryDocumentRequirement
from catalogue.services import validate_category_depth
from catalogue.validators import validate_applies_when, validate_claims

from .helpers import make_category, make_document_type


class CategoryDepthTests(TestCase):
    def test_two_levels_are_allowed(self):
        food = make_category('Food')
        pickles = make_category('Pickles', parent=food)
        validate_category_depth(pickles)  # no exception

    def test_third_level_is_rejected(self):
        food = make_category('Food')
        pickles = make_category('Pickles', parent=food)
        spicy = Category(name='Spicy', slug='spicy', parent=pickles)
        with self.assertRaises(ValidationError):
            validate_category_depth(spicy)

    def test_third_level_is_rejected_by_clean(self):
        food = make_category('Food')
        pickles = make_category('Pickles', parent=food)
        spicy = Category(name='Spicy', slug='spicy', parent=pickles)
        with self.assertRaises(ValidationError):
            spicy.clean()

    def test_category_with_children_cannot_become_a_subcategory(self):
        food = make_category('Food')
        make_category('Pickles', parent=food)
        other_top = make_category('Other')
        food.parent = other_top
        with self.assertRaises(ValidationError):
            validate_category_depth(food)

    def test_self_parent_is_rejected_by_database(self):
        food = make_category('Food')
        food.parent = food
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                food.save()


class RequirementRuleTests(TestCase):
    def test_applies_when_accepts_empty_and_valid_entity_types(self):
        validate_applies_when({})
        validate_applies_when({'entity_type': ['SHG']})

    def test_applies_when_rejects_unknown_keys_and_types(self):
        for bad in [{'region': ['X']}, {'entity_type': []}, {'entity_type': ['NOT_A_TYPE']}, ['SHG']]:
            with self.subTest(value=bad), self.assertRaises(ValidationError):
                validate_applies_when(bad)

    def test_applies_to_respects_entity_type(self):
        category = make_category('Kids')
        requirement = CategoryDocumentRequirement.objects.create(
            category=category,
            document_type=make_document_type('SHG_REGISTRATION'),
            applies_when={'entity_type': ['SHG']},
        )

        class Seller:
            entity_type = 'SHG'

        class Individual:
            entity_type = 'PROPRIETOR'

        self.assertTrue(requirement.applies_to(Seller()))
        self.assertFalse(requirement.applies_to(Individual()))

    def test_empty_applies_when_always_applies(self):
        category = make_category('Kids')
        requirement = CategoryDocumentRequirement.objects.create(
            category=category, document_type=make_document_type('BIS_CERT')
        )

        class AnySeller:
            entity_type = ''

        self.assertTrue(requirement.applies_to(AnySeller()))

    def test_one_requirement_per_category_and_document(self):
        category = make_category('Food')
        document_type = make_document_type('FSSAI_LICENCE')
        CategoryDocumentRequirement.objects.create(category=category, document_type=document_type)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                CategoryDocumentRequirement.objects.create(category=category, document_type=document_type)


class ClaimAndGstTests(TestCase):
    def test_known_claims_are_accepted(self):
        validate_claims(list(CLAIMS))

    def test_unknown_claim_is_rejected(self):
        with self.assertRaises(ValidationError):
            validate_claims(['MIRACLE_CURE'])

    def test_gst_rate_range_is_enforced(self):
        validate_gst_rate(0)
        validate_gst_rate(40)
        for bad in [-1, 41]:
            with self.subTest(rate=bad), self.assertRaises(ValidationError):
                validate_gst_rate(bad)

    def test_gst_slab_outside_list_is_allowed_with_warning(self):
        unusual = max(r for r in range(41) if r not in ALLOWED_GST_SLABS)
        with self.assertLogs('catalogue.gst', level='WARNING'):
            validate_gst_rate(unusual)  # must not raise
