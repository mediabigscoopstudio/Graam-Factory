import random
from unittest import mock
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from accounts.tests.helpers import make_user
from catalogue.tests.helpers import make_category
from orders import stock
from orders.models import FeeConfig, FeeConfigMissing, Order, OrderItem, generate_order_number
from orders.pricing import Apportionment, Line, PricingError, apportion_refund, compute_split
from orders.services import create_order
from orders.tests.helpers import ADDRESS, make_sellable_seller, make_sellable_variant

NOW = timezone.now()
PHONE = '+919876543210'


class ApportionRefundTests(SimpleTestCase):
    def test_partial_refund_components_add_up_exactly(self):
        parts = apportion_refund(100, payable_remaining=300, commission_remaining=15, discount_remaining=0)
        self.assertEqual(parts.refund, 100)
        self.assertEqual((parts.seller_reversal, parts.commission_reversal, parts.discount_reversal), (95, 5, 0))

    def test_discount_component_is_subtracted(self):
        parts = apportion_refund(50, payable_remaining=300, commission_remaining=15, discount_remaining=10)
        self.assertEqual(parts.refund, 50)
        self.assertGreaterEqual(parts.discount_reversal, 0)

    def test_refund_equal_to_remaining_cash_takes_the_remainder(self):
        parts = apportion_refund(305, payable_remaining=300, commission_remaining=15, discount_remaining=10)
        self.assertEqual(parts, Apportionment(300, 15, 10))

    def test_zero_refund(self):
        self.assertEqual(apportion_refund(0, payable_remaining=5, commission_remaining=1, discount_remaining=0),
                         Apportionment(0, 0, 0))

    def test_refund_above_remaining_is_refused(self):
        with self.assertRaises(PricingError):
            apportion_refund(306, payable_remaining=300, commission_remaining=15, discount_remaining=10)

    def test_negative_inputs_are_refused(self):
        with self.assertRaises(PricingError):
            apportion_refund(-1, payable_remaining=300, commission_remaining=15, discount_remaining=0)

    def test_sequence_of_partial_refunds_ends_exactly_at_zero(self):
        rng = random.Random(7)
        for _ in range(300):
            payable = rng.randint(1, 500000)
            commission = rng.randint(0, 50000)
            discount = rng.randint(0, 20000)
            total = payable + commission - discount
            if total <= 0:
                continue
            rem = [payable, commission, discount]
            left = total
            while left > 0:
                piece = left if rng.random() < 0.3 else rng.randint(1, left)
                if piece == left:
                    parts = apportion_refund(piece, payable_remaining=rem[0], commission_remaining=rem[1],
                                             discount_remaining=rem[2])
                    self.assertEqual((parts.seller_reversal, parts.commission_reversal, parts.discount_reversal),
                                     tuple(rem))
                else:
                    parts = apportion_refund(piece, payable_remaining=rem[0], commission_remaining=rem[1],
                                             discount_remaining=rem[2])
                    self.assertEqual(parts.refund, piece)
                    self.assertLessEqual(parts.seller_reversal, rem[0])
                    self.assertLessEqual(parts.commission_reversal, rem[1])
                    self.assertLessEqual(parts.discount_reversal, rem[2])
                rem = [rem[0] - parts.seller_reversal, rem[1] - parts.commission_reversal,
                       rem[2] - parts.discount_reversal]
                left -= piece
            self.assertEqual(rem, [0, 0, 0])


class LineSharesTests(SimpleTestCase):
    def test_line_commissions_add_up_to_the_seller_commission(self):
        lines = [Line(1, 10001, 1), Line(1, 7777, 3), Line(2, 99999, 1)]
        split = compute_split(lines)
        for seller in split.sellers:
            line_commission = sum(line.commission for line in split.lines if line.seller_id == seller.seller_id)
            line_payable = sum(line.payable for line in split.lines if line.seller_id == seller.seller_id)
            self.assertEqual(line_commission, seller.commission)
            self.assertEqual(line_payable, seller.seller_payable)


class SellerScopedDiscountTests(TestCase):
    def setUp(self):
        self.customer = make_user('scoped@example.com')
        self.seller_a = make_sellable_seller('scoped-a@example.com')
        self.seller_b = make_sellable_seller('scoped-b@example.com')
        self.a1 = make_sellable_variant(self.seller_a, make_category('Food'), price_paise=50000, title='A one')
        self.a2 = make_sellable_variant(self.seller_a, make_category('Spices and Grains'), price_paise=30000,
                                        title='A two')
        self.b1 = make_sellable_variant(self.seller_b, make_category('Handloom and Textiles'),
                                        price_paise=300000, title='B one')

    def _order(self, **kwargs):
        return create_order(
            client_token=uuid4().hex, customer=self.customer,
            lines=[{'variant': self.a1, 'quantity': 1}, {'variant': self.a2, 'quantity': 1},
                   {'variant': self.b1, 'quantity': 1}],
            shipping_address=ADDRESS, contact_phone=PHONE, now=NOW, **kwargs)

    def test_seller_a_discount_leaves_seller_b_unchanged(self):
        without = self._order()
        b_without = without.seller_orders.get(seller=self.seller_b)
        with_discount = self._order(seller_discounts={self.seller_a.pk: 10000})
        b_with = with_discount.seller_orders.get(seller=self.seller_b)
        self.assertEqual(
            (b_with.base_paise, b_with.commission_paise, b_with.seller_payable_paise),
            (b_without.base_paise, b_without.commission_paise, b_without.seller_payable_paise),
        )
        self.assertEqual(
            {item.seller_discount_paise for item in OrderItem.objects.filter(seller_order=b_with)}, {0})

    def test_seller_a_discount_is_spread_over_seller_a_lines_only(self):
        order = self._order(seller_discounts={self.seller_a.pk: 10000})
        a = order.seller_orders.get(seller=self.seller_a)
        self.assertEqual(a.seller_discount_paise, 10000)
        self.assertEqual(sum(item.seller_discount_paise for item in a.items.all()), 10000)

    def test_discount_for_a_seller_not_in_the_cart_is_refused(self):
        other = make_sellable_seller('not-in-cart@example.com')
        with self.assertRaises(ValidationError):
            self._order(seller_discounts={other.pk: 100})

    def test_platform_order_discount_spreads_across_all_lines(self):
        order = self._order(order_platform_discount_paise=3)
        self.assertEqual(order.platform_discount_paise, 3)
        shares = list(OrderItem.objects.filter(seller_order__order=order).values_list(
            'platform_discount_paise', flat=True))
        self.assertEqual(sum(shares), 3)
        self.assertEqual(len(shares), 3)


class LineOrderingTests(TestCase):
    def test_stock_is_reserved_in_variant_and_ship_from_order(self):
        seller = make_sellable_seller('ordering@example.com')
        category = make_category('Food')
        first = make_sellable_variant(seller, category, title='First')
        second = make_sellable_variant(seller, category, title='Second')
        calls = []
        real_reserve = stock.reserve

        def recording(variant, ship_from, quantity):
            calls.append(variant.pk)
            return real_reserve(variant, ship_from, quantity)

        with mock.patch('orders.stock.reserve', side_effect=recording):
            create_order(client_token=uuid4().hex, customer=make_user('order@example.com'),
                         lines=[{'variant': second, 'quantity': 1}, {'variant': first, 'quantity': 1}],
                         shipping_address=ADDRESS, contact_phone=PHONE, now=NOW)
        self.assertEqual(calls, sorted([first.pk, second.pk]))


class ShippingOnOrderTests(TestCase):
    def test_shipping_is_added_to_the_total_only(self):
        seller = make_sellable_seller('shipping@example.com')
        variant = make_sellable_variant(seller, make_category('Food'), price_paise=50000)
        order = create_order(client_token=uuid4().hex, customer=make_user('ship-buyer@example.com'),
                             lines=[{'variant': variant, 'quantity': 1}], shipping_address=ADDRESS,
                             contact_phone=PHONE, shipping_paise=5000, now=NOW)
        self.assertEqual(order.shipping_paise, 5000)
        self.assertEqual(order.total_paise, 55000)
        self.assertEqual(order.seller_orders.get().seller_payable_paise, 47500)


class CreateOrderGuardTests(TestCase):
    def setUp(self):
        self.seller = make_sellable_seller('guards@example.com')
        self.variant = make_sellable_variant(self.seller, make_category('Food'))
        self.customer = make_user('guards-buyer@example.com')

    def _create(self, **overrides):
        args = dict(client_token=uuid4().hex, customer=self.customer,
                    lines=[{'variant': self.variant, 'quantity': 1}], shipping_address=ADDRESS,
                    contact_phone=PHONE, now=NOW)
        args.update(overrides)
        return create_order(**args)

    def test_same_client_token_returns_the_same_order(self):
        token = uuid4().hex
        first = self._create(client_token=token)
        second = self._create(client_token=token)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(Order.objects.count(), 1)

    def test_retry_does_not_reserve_stock_twice(self):
        token = uuid4().hex
        self._create(client_token=token)
        self._create(client_token=token)
        self.assertEqual(stock.Stock.objects.get(variant=self.variant).quantity_reserved, 1)

    def test_missing_token_is_refused(self):
        with self.assertRaises(ValidationError):
            self._create(client_token='')

    def test_contact_phone_must_be_e164(self):
        for bad in ['9876543210', '+91 98765 43210', 'hello']:
            with self.subTest(phone=bad), self.assertRaises(ValidationError):
                self._create(contact_phone=bad)

    def test_whatsapp_phone_must_be_e164_when_given(self):
        with self.assertRaises(ValidationError):
            self._create(whatsapp_phone='98765')

    def test_missing_fee_config_is_refused(self):
        FeeConfig.objects.all().delete()
        with self.assertRaises(ValidationError):
            self._create()


class OrderNumberRetryTests(TestCase):
    def test_collision_is_retried_until_unique(self):
        seller = make_sellable_seller('numbers@example.com')
        variant = make_sellable_variant(seller, make_category('Food'))
        first = create_order(client_token=uuid4().hex, customer=make_user('num-1@example.com'),
                             lines=[{'variant': variant, 'quantity': 1}], shipping_address=ADDRESS,
                             contact_phone=PHONE, now=NOW)
        # The first candidate collides with the existing order; the second is new.
        fixed = first.number.split('-')[2]
        with mock.patch('orders.models.secrets.token_hex', side_effect=[fixed, 'ABCDEF']):
            number = generate_order_number(NOW)
        self.assertEqual(number, f"GF-{NOW:%y%m%d}-ABCDEF")
        self.assertNotEqual(number, first.number)
