import random
from django.test import SimpleTestCase

from orders.pricing import (BUYER_FEE, SELLER_COMMISSION, Line, PricingError, commission_for,
                            compute_split, round_half_up, spread_proportionally)


class WorkedExampleTests(SimpleTestCase):
    """Plan section 5: Makhana (Seller A, ₹500, ₹100 seller-funded) and a stole (Seller B, ₹3,000, ₹150 platform-funded)."""

    def setUp(self):
        self.lines = [
            Line(seller_id=1, unit_price_paise=50000, quantity=1, seller_discount_paise=10000),
            Line(seller_id=2, unit_price_paise=300000, quantity=1, platform_discount_paise=15000),
        ]

    def test_customer_pays_3250(self):
        self.assertEqual(compute_split(self.lines).total, 325000)

    def test_seller_a_base_commission_and_transfer(self):
        a = next(s for s in compute_split(self.lines).sellers if s.seller_id == 1)
        self.assertEqual((a.base, a.commission, a.seller_payable), (40000, 2000, 38000))

    def test_seller_b_base_commission_and_transfer(self):
        b = next(s for s in compute_split(self.lines).sellers if s.seller_id == 2)
        self.assertEqual((b.base, b.commission, b.seller_payable), (300000, 15000, 285000))

    def test_platform_keeps_20_rupees(self):
        split = compute_split(self.lines)
        self.assertEqual(split.platform_retained, 2000)
        self.assertEqual(split.total, split.seller_payable_total + split.platform_retained)

    def test_buyer_fee_mode_same_cart(self):
        split = compute_split(self.lines, fee_mode=BUYER_FEE)
        a = next(s for s in split.sellers if s.seller_id == 1)
        self.assertEqual(a.seller_payable, 40000)          # full base
        self.assertEqual(split.total, 342000)               # 350000 - 10000 - 15000 + 17000 fee
        self.assertEqual(split.platform_retained, 2000)     # commission 17000 minus 15000 platform discount


class RoundingTests(SimpleTestCase):
    def test_half_up_rounding(self):
        self.assertEqual(round_half_up(5, 10), 1)
        self.assertEqual(round_half_up(4, 10), 0)

    def test_commission_on_one_paisa_base_is_zero(self):
        self.assertEqual(commission_for(1, 500), 0)

    def test_commission_on_ten_paise_rounds_up(self):
        self.assertEqual(commission_for(10, 500), 1)

    def test_odd_base_amount(self):
        split = compute_split([Line(1, 12345, 1)])
        self.assertEqual(split.sellers[0].commission, 617)  # 12345 * 5% = 617.25, rounds down
        self.assertEqual(split.sellers[0].seller_payable, 12345 - 617)


class SpreadTests(SimpleTestCase):
    def test_remainder_goes_to_largest_fractions_then_earlier_position(self):
        self.assertEqual(spread_proportionally(10, [1, 1, 1]), [4, 3, 3])

    def test_parts_add_up_exactly(self):
        parts = spread_proportionally(1000, [3, 7, 11])
        self.assertEqual(sum(parts), 1000)

    def test_one_paisa_across_two(self):
        self.assertEqual(spread_proportionally(1, [1, 1]), [1, 0])

    def test_zero_amount(self):
        self.assertEqual(spread_proportionally(0, [5, 5]), [0, 0])

    def test_zero_weight_with_amount_is_refused(self):
        with self.assertRaises(PricingError):
            spread_proportionally(5, [0, 0])

    def test_discount_spread_over_three_lines_with_remainder(self):
        lines = [Line(1, 10000, 1), Line(1, 10000, 1), Line(1, 10000, 1)]
        shares = spread_proportionally(100, [10000, 10000, 10000])
        split = compute_split([
            Line(1, 10000, 1, seller_discount_paise=shares[0]),
            Line(1, 10000, 1, seller_discount_paise=shares[1]),
            Line(1, 10000, 1, seller_discount_paise=shares[2]),
        ])
        self.assertEqual(split.seller_discount, 100)
        self.assertEqual(split.sellers[0].base, 30000 - 100)


class SizeTests(SimpleTestCase):
    def test_one_seller(self):
        split = compute_split([Line(1, 9900, 2)])
        self.assertEqual(len(split.sellers), 1)
        self.assertEqual(split.total, 19800)

    def test_six_sellers(self):
        lines = [Line(seller_id=i, unit_price_paise=10000 * i, quantity=1) for i in range(1, 7)]
        split = compute_split(lines)
        self.assertEqual(len(split.sellers), 6)
        self.assertEqual(split.subtotal, 10000 * 21)


class RefusalTests(SimpleTestCase):
    def test_empty_order(self):
        with self.assertRaises(PricingError):
            compute_split([])

    def test_zero_quantity(self):
        with self.assertRaises(PricingError):
            compute_split([Line(1, 100, 0)])

    def test_negative_discount(self):
        with self.assertRaises(PricingError):
            compute_split([Line(1, 100, 1, seller_discount_paise=-1)])

    def test_discount_larger_than_line(self):
        with self.assertRaises(PricingError):
            compute_split([Line(1, 100, 1, seller_discount_paise=60, platform_discount_paise=50)])

    def test_unknown_fee_mode(self):
        with self.assertRaises(PricingError):
            compute_split([Line(1, 100, 1)], fee_mode='FREE')

    def test_commission_out_of_range(self):
        with self.assertRaises(PricingError):
            compute_split([Line(1, 100, 1)], commission_bps=3001)

    def test_platform_discount_bigger_than_commission_is_refused(self):
        with self.assertRaises(PricingError):
            compute_split([Line(1, 100000, 1, platform_discount_paise=20000)])


class PropertyTests(SimpleTestCase):
    """1,000 random carts. Every accepted split must balance and have no negative values."""

    def test_random_carts_balance(self):
        rng = random.Random(20261129)
        accepted = refused = 0
        for _ in range(1000):
            lines = []
            for _ in range(rng.randint(1, 8)):
                price = rng.randint(100, 500000)
                quantity = rng.randint(1, 5)
                items = price * quantity
                seller_discount = rng.randint(0, items // 3)
                platform_discount = rng.randint(0, items // 10)
                lines.append(Line(rng.randint(1, 4), price, quantity, seller_discount, platform_discount))
            fee_mode = rng.choice([SELLER_COMMISSION, BUYER_FEE])
            try:
                split = compute_split(lines, fee_mode=fee_mode, commission_bps=rng.choice([0, 500, 1200]))
            except PricingError:
                refused += 1
                continue
            accepted += 1
            self.assertEqual(split.total, split.seller_payable_total + split.platform_retained)
            self.assertGreaterEqual(split.platform_retained, 0)
            self.assertEqual(split.subtotal, sum(line.items for line in lines))
            self.assertEqual(split.seller_discount, sum(line.seller_discount_paise for line in lines))
            for seller in split.sellers:
                self.assertGreaterEqual(seller.seller_payable, 0)
                self.assertGreaterEqual(seller.commission, 0)
                self.assertEqual(seller.base, seller.items - seller.seller_discount)
        self.assertGreater(accepted, 300)
        self.assertEqual(accepted + refused, 1000)
