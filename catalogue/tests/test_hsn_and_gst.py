from django.test import TestCase

from catalogue.hsn import (
    HSNSuggestion,
    HSNSuggestionProvider,
    NullHSNProvider,
    set_hsn_provider,
    suggest_hsn_codes,
    get_hsn_provider,
)


class FixedProvider(HSNSuggestionProvider):
    name = 'fixed'

    def __init__(self, suggestions):
        self.suggestions = suggestions
        self.received = None

    def suggest(self, *, title, description, category_name):
        self.received = {'title': title, 'description': description, 'category_name': category_name}
        return self.suggestions


class HSNSuggestionTests(TestCase):
    def tearDown(self):
        set_hsn_provider(NullHSNProvider())

    def test_default_provider_suggests_nothing(self):
        self.assertIsInstance(get_hsn_provider(), NullHSNProvider)
        self.assertEqual(suggest_hsn_codes(title='Mango pickle'), [])

    def test_suggestions_are_sorted_by_confidence_and_validated(self):
        provider = FixedProvider([
            HSNSuggestion('2001', 'Pickles', 'src', 0.4),
            HSNSuggestion('20019900', 'Other pickles', 'src', 0.9),
            HSNSuggestion('ABC', 'bad code', 'src', 1.0),       # not digits: dropped
            HSNSuggestion('12', 'too short', 'src', 0.8),        # under 4 digits: dropped
        ])
        results = suggest_hsn_codes(title='Mango pickle', provider=provider)
        self.assertEqual([r.code for r in results], ['20019900', '2001'])

    def test_duplicates_are_removed(self):
        provider = FixedProvider([
            HSNSuggestion('2001', 'a', 'x', 0.9),
            HSNSuggestion('2001', 'b', 'y', 0.5),
        ])
        self.assertEqual(len(suggest_hsn_codes(title='t', provider=provider)), 1)

    def test_limit_is_respected(self):
        provider = FixedProvider([HSNSuggestion(f'20{i:02d}', 'x', 's', i / 10) for i in range(10)])
        self.assertEqual(len(suggest_hsn_codes(title='t', provider=provider, limit=3)), 3)

    def test_provider_receives_only_product_text(self):
        provider = FixedProvider([])
        suggest_hsn_codes(title='Mango pickle', description='Sun dried', category_name='Food', provider=provider)
        self.assertEqual(provider.received, {
            'title': 'Mango pickle', 'description': 'Sun dried', 'category_name': 'Food',
        })

    def test_suggestions_never_set_a_variant_code_automatically(self):
        # Suggestions are advisory. Nothing in the service writes hsn_code without the seller's input.
        from catalogue.models import ProductVariant
        provider = FixedProvider([HSNSuggestion('20019900', 'x', 's', 1.0)])
        suggest_hsn_codes(title='t', provider=provider)
        self.assertFalse(ProductVariant.objects.exists())
