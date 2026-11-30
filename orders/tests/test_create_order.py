import datetime
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from accounts.tests.helpers import make_user
from audit.models import AuditLog
from catalogue.tests.helpers import make_category
from orders import stock
from orders.models import FeeConfig, Order, OrderItem, SellerOrder
from orders.services import create_order
from seller.models import SellerCategory, Stock

from .helpers import ADDRESS, make_sellable_seller, make_sellable_variant

NOW = timezone.now()
PHONE = '+919876543210'


class CreateOrderBase(TestCase):
    def setUp(self):
        self.customer = make_user('buyer@example.com')
        self.food = make_category('Food')
        self.textiles = make_category('Handloom and Textiles')

    def _order(self, lines, **kwargs):
        return create_order(client_token=uuid4().hex, customer=self.customer, lines=lines, shipping_address=ADDRESS,
                            contact_phone=PHONE, now=NOW, **kwargs)

    def _stock(self, variant):
        return Stock.objects.get(variant=variant)


class HappyPathTests(CreateOrderBase):
    def setUp(self):
        super().setUp()
        self.seller_a = make_sellable_seller('makhana@example.com')
        self.seller_b = make_sellable_seller('stole@example.com')
        self.makhana = make_sellable_variant(self.seller_a, self.food, price_paise=50000, title='Makhana')
        self.stole = make_sellable_variant(self.seller_b, self.textiles, price_paise=300000, title='Pashmina')

    def test_worked_example_totals(self):
        order = self._order([
            {'variant': self.makhana, 'quantity': 1, 'seller_discount_paise': 10000},
            {'variant': self.stole, 'quantity': 1, 'platform_discount_paise': 15000},
        ])
        self.assertEqual(order.status, Order.PENDING_PAYMENT)
        self.assertEqual(order.total_paise, 325000)
        self.assertEqual(order.platform_discount_paise, 15000)
        self.assertEqual(order.seller_discount_paise, 10000)

    def test_seller_orders_split_as_in_the_plan(self):
        order = self._order([
            {'variant': self.makhana, 'quantity': 1, 'seller_discount_paise': 10000},
            {'variant': self.stole, 'quantity': 1, 'platform_discount_paise': 15000},
        ])
        a = SellerOrder.objects.get(order=order, seller=self.seller_a)
        b = SellerOrder.objects.get(order=order, seller=self.seller_b)
        self.assertEqual((a.base_paise, a.commission_paise, a.seller_payable_paise), (40000, 2000, 38000))
        self.assertEqual((b.base_paise, b.commission_paise, b.seller_payable_paise), (300000, 15000, 285000))
        self.assertEqual(order.total_paise - a.seller_payable_paise - b.seller_payable_paise, 2000)

    def test_items_are_snapshots(self):
        order = self._order([{'variant': self.makhana, 'quantity': 2}])
        item = OrderItem.objects.get(seller_order__order=order)
        self.assertEqual(item.product_title, 'Makhana')
        self.assertEqual(item.unit_price_paise, 50000)
        self.assertEqual(item.line_total_paise, 100000)
        self.assertEqual(item.hsn_code, self.makhana.hsn_code)

    def test_stock_is_reserved_not_consumed(self):
        self._order([{'variant': self.makhana, 'quantity': 3}])
        row = self._stock(self.makhana)
        self.assertEqual((row.quantity_on_hand, row.quantity_reserved), (100, 3))

    def test_expiry_is_thirty_minutes_later(self):
        order = self._order([{'variant': self.makhana, 'quantity': 1}])
        self.assertEqual(order.expires_at, NOW + datetime.timedelta(minutes=30))

    def test_audit_row_written(self):
        order = self._order([{'variant': self.makhana, 'quantity': 1}])
        self.assertTrue(AuditLog.objects.filter(action='ORDER_CREATED', target_id=str(order.pk)).exists())

    def test_order_number_format(self):
        order = self._order([{'variant': self.makhana, 'quantity': 1}])
        self.assertRegex(order.number, r'^GF-\d{6}-[0-9A-F]{6}$')

    def test_order_level_discount_is_spread_across_lines(self):
        order = self._order(
            [{'variant': self.makhana, 'quantity': 1}, {'variant': self.stole, 'quantity': 1}],
            order_platform_discount_paise=100,
        )
        self.assertEqual(order.platform_discount_paise, 100)
        self.assertEqual(order.total_paise, 350000 - 100)

    def test_fee_config_snapshot_is_stored(self):
        FeeConfig.objects.create(effective_from=NOW - datetime.timedelta(seconds=1), fee_mode='BUYER_FEE',
                                 commission_bps=500)
        order = self._order([{'variant': self.makhana, 'quantity': 1}])
        self.assertEqual(order.fee_mode, 'BUYER_FEE')
        self.assertEqual(order.buyer_fee_paise, 2500)
        self.assertEqual(order.total_paise, 52500)


class RefusalTests(CreateOrderBase):
    def setUp(self):
        super().setUp()
        self.seller = make_sellable_seller('refusals@example.com')

    def _assert_refused(self, lines, message=None, **kwargs):
        with self.assertRaises(ValidationError) as ctx:
            self._order(lines, **kwargs)
        if message:
            self.assertIn(message, ' '.join(ctx.exception.messages))
        self.assertFalse(Order.objects.exists())

    def test_empty_cart(self):
        self._assert_refused([], 'empty')

    def test_zero_quantity(self):
        variant = make_sellable_variant(self.seller, self.food)
        self._assert_refused([{'variant': variant, 'quantity': 0}], 'at least 1')

    def test_product_not_live(self):
        variant = make_sellable_variant(self.seller, self.food, product_status='SUBMITTED')
        self._assert_refused([{'variant': variant, 'quantity': 1}], 'not live')

    def test_seller_not_approved(self):
        seller = make_sellable_seller('draft@example.com', approved=False)
        variant = make_sellable_variant(seller, self.food)
        self._assert_refused([{'variant': variant, 'quantity': 1}], 'not approved')

    def test_category_not_approved_for_seller(self):
        variant = make_sellable_variant(self.seller, self.textiles, category_status=SellerCategory.UNDER_REVIEW)
        self._assert_refused([{'variant': variant, 'quantity': 1}], 'not approved for this category')

    def test_no_active_payout_account(self):
        seller = make_sellable_seller('nopayout@example.com', payout=False)
        variant = make_sellable_variant(seller, self.food)
        self._assert_refused([{'variant': variant, 'quantity': 1}], 'payout account')

    def test_no_default_ship_from(self):
        variant = make_sellable_variant(self.seller, self.food)
        self.seller.ship_from_addresses.update(is_default=False)
        self._assert_refused([{'variant': variant, 'quantity': 1}], 'ship-from')

    def test_inactive_variant(self):
        variant = make_sellable_variant(self.seller, self.food)
        variant.is_active = False
        variant.save()
        self._assert_refused([{'variant': variant, 'quantity': 1}], 'not available')

    def test_out_of_stock(self):
        variant = make_sellable_variant(self.seller, self.food, stock=2)
        self._assert_refused([{'variant': variant, 'quantity': 3}], 'Only 2')
        self.assertEqual(self._stock(variant).quantity_reserved, 0)

    def test_discount_larger_than_line(self):
        variant = make_sellable_variant(self.seller, self.food, price_paise=1000)
        self._assert_refused([{'variant': variant, 'quantity': 1, 'seller_discount_paise': 900,
                               'platform_discount_paise': 200}], 'larger than the line')

    def test_platform_discount_bigger_than_commission(self):
        variant = make_sellable_variant(self.seller, self.food, price_paise=100000)
        self._assert_refused([{'variant': variant, 'quantity': 1, 'platform_discount_paise': 20000}],
                             'larger than the platform commission')


class RollbackAndRaceTests(CreateOrderBase):
    def test_second_line_failure_releases_the_first_reservation(self):
        seller = make_sellable_seller('rollback@example.com')
        first = make_sellable_variant(seller, self.food, stock=10, title='First')
        second = make_sellable_variant(seller, self.food, stock=1, title='Second')
        with self.assertRaises(ValidationError):
            self._order([{'variant': first, 'quantity': 4}, {'variant': second, 'quantity': 5}])
        self.assertEqual(self._stock(first).quantity_reserved, 0)
        self.assertEqual(self._stock(second).quantity_reserved, 0)

    def test_two_buyers_cannot_both_take_the_last_unit(self):
        seller = make_sellable_seller('lastunit@example.com')
        variant = make_sellable_variant(seller, self.food, stock=1)
        first = self._order([{'variant': variant, 'quantity': 1}])
        self.assertEqual(first.status, Order.PENDING_PAYMENT)
        with self.assertRaises(ValidationError):
            create_order(client_token=uuid4().hex, customer=make_user('second@example.com'),
                         lines=[{'variant': variant, 'quantity': 1}], shipping_address=ADDRESS,
                         contact_phone=PHONE, now=NOW)
        row = self._stock(variant)
        self.assertEqual((row.quantity_on_hand, row.quantity_reserved), (1, 1))
        self.assertEqual(Order.objects.count(), 1)


class StockFunctionTests(CreateOrderBase):
    def setUp(self):
        super().setUp()
        seller = make_sellable_seller('stockfn@example.com')
        self.variant = make_sellable_variant(seller, self.food, stock=10)
        self.ship_from = seller.ship_from_addresses.get(is_default=True)

    def test_release_returns_reserved_stock(self):
        stock.reserve(self.variant, self.ship_from, 4)
        stock.release(self.variant, self.ship_from, 4)
        self.assertEqual(self._stock(self.variant).quantity_reserved, 0)

    def test_cannot_release_more_than_reserved(self):
        with self.assertRaises(ValidationError):
            stock.release(self.variant, self.ship_from, 1)

    def test_consume_takes_reserved_stock_off_the_shelf(self):
        stock.reserve(self.variant, self.ship_from, 3)
        stock.consume(self.variant, self.ship_from, 3)
        row = self._stock(self.variant)
        self.assertEqual((row.quantity_on_hand, row.quantity_reserved), (7, 0))

    def test_order_stock_release_and_consume(self):
        order = self._order([{'variant': self.variant, 'quantity': 2}])
        stock.release_order_stock(order)
        self.assertEqual(self._stock(self.variant).quantity_reserved, 0)
        stock.reserve(self.variant, self.ship_from, 2)
        order2 = self._order([{'variant': self.variant, 'quantity': 1}])
        stock.consume_order_stock(order2)
        self.assertEqual(self._stock(self.variant).quantity_on_hand, 9)
