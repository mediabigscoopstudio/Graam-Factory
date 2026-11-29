from django.db import IntegrityError, transaction
from django.test import TestCase

from accounts.tests.helpers import make_seller
from catalogue.tests.helpers import make_category, make_product, make_variant
from seller.models import ShipFromAddress, Stock


def make_address(seller, label='Warehouse', is_default=False):
    return ShipFromAddress.objects.create(
        seller=seller,
        label=label,
        contact_name='Sita Devi',
        phone='+919876543210',
        line1='Plot 4',
        city='Jhansi',
        state='Uttar Pradesh',
        pincode='284001',
        is_default=is_default,
    )


class ShipFromAddressTests(TestCase):
    def setUp(self):
        self.seller = make_seller('ship@example.com')

    def test_only_one_default_address_per_seller(self):
        make_address(self.seller, label='Main', is_default=True)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                make_address(self.seller, label='Second', is_default=True)

    def test_several_non_default_addresses_are_allowed(self):
        make_address(self.seller, label='A')
        make_address(self.seller, label='B')
        self.assertEqual(self.seller.ship_from_addresses.count(), 2)

    def test_defaults_are_independent_across_sellers(self):
        other = make_seller('ship-other@example.com')
        make_address(self.seller, label='Main', is_default=True)
        make_address(other, label='Main', is_default=True)  # different seller: allowed


class StockTests(TestCase):
    def setUp(self):
        seller = make_seller('stock@example.com')
        product = make_product(seller, make_category('Food'), with_variant=False, with_image=False)
        self.variant = make_variant(product)
        self.address = make_address(seller, is_default=True)

    def test_reserved_cannot_exceed_on_hand(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Stock.objects.create(variant=self.variant, ship_from=self.address,
                                     quantity_on_hand=2, quantity_reserved=3)

    def test_reserved_equal_to_on_hand_is_allowed(self):
        Stock.objects.create(variant=self.variant, ship_from=self.address,
                             quantity_on_hand=2, quantity_reserved=2)

    def test_one_stock_row_per_variant_and_location(self):
        Stock.objects.create(variant=self.variant, ship_from=self.address, quantity_on_hand=5)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Stock.objects.create(variant=self.variant, ship_from=self.address, quantity_on_hand=1)
