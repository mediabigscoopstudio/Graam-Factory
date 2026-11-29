from django.db import IntegrityError, transaction
from django.test import TestCase

from .helpers import make_approved_seller, make_category, make_image, make_product, make_variant


class VariantConstraintTests(TestCase):
    def setUp(self):
        self.seller = make_approved_seller('constraints@example.com')
        self.product = make_product(self.seller, make_category('Food'), with_variant=False, with_image=False)

    def _assert_refused(self, **overrides):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                make_variant(self.product, **overrides)

    def test_price_must_be_positive(self):
        self._assert_refused(price_paise=0)

    def test_mrp_cannot_be_below_price(self):
        self._assert_refused(price_paise=50000, mrp_paise=49999)

    def test_mrp_equal_to_price_is_allowed(self):
        make_variant(self.product, price_paise=50000, mrp_paise=50000)

    def test_mrp_may_be_null(self):
        make_variant(self.product, price_paise=50000, mrp_paise=None)

    def test_weight_must_be_positive(self):
        self._assert_refused(weight_grams=0)

    def test_each_dimension_must_be_positive(self):
        for field in ['length_mm', 'width_mm', 'height_mm']:
            with self.subTest(field=field):
                self._assert_refused(**{field: 0})

    def test_sku_is_unique(self):
        make_variant(self.product, sku='UNIQUE-1')
        self._assert_refused(sku='UNIQUE-1')


class ImageConstraintTests(TestCase):
    def setUp(self):
        self.seller = make_approved_seller('images@example.com')
        self.product = make_product(self.seller, make_category('Food'), with_variant=False, with_image=False)

    def test_only_one_primary_image_per_product(self):
        make_image(self.product, is_primary=True, sort_order=0)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                make_image(self.product, is_primary=True, sort_order=1)

    def test_many_non_primary_images_are_allowed(self):
        make_image(self.product, is_primary=False, sort_order=0)
        make_image(self.product, is_primary=False, sort_order=1)
        self.assertEqual(self.product.images.count(), 2)


class ProductSlugTests(TestCase):
    def test_slug_is_unique_per_seller_not_globally(self):
        seller_a = make_approved_seller('slug-a@example.com')
        seller_b = make_approved_seller('slug-b@example.com')
        category = make_category('Food')
        make_product(seller_a, category, title='Mango Pickle')
        make_product(seller_b, category, title='Mango Pickle')  # different seller: allowed
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                make_product(seller_a, category, title='Mango Pickle')
