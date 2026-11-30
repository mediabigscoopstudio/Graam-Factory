import datetime
from uuid import uuid4

from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

from accounts.tests.helpers import make_user
from audit.models import AppendOnlyError
from catalogue.tests.helpers import make_category
from orders.models import FeeConfig, FeeConfigMissing
from orders.pricing import apportion_refund
from orders.services import create_order
from orders.tests.helpers import ADDRESS, make_sellable_seller, make_sellable_variant
from payments import ledger
from payments.ledger import LedgerError, account_balance, assert_order_invariant, order_invariant_terms
from payments.models import LedgerPosting, SellerPayoutAccount
from payments.services import seller_can_receive_payouts

NOW = timezone.now()
PHONE = '+919876543210'


def _cart(seller_a, seller_b, *, shipping_paise=0):
    makhana = make_sellable_variant(seller_a, make_category('Food'), price_paise=50000, title='Makhana')
    stole = make_sellable_variant(seller_b, make_category('Handloom and Textiles'), price_paise=300000, title='Stole')
    order = create_order(
        client_token=uuid4().hex,
        customer=make_user(f'buyer-{uuid4().hex[:6]}@example.com'),
        lines=[
            {'variant': makhana, 'quantity': 1, 'seller_discount_paise': 10000},
            {'variant': stole, 'quantity': 1, 'platform_discount_paise': 15000},
        ],
        shipping_address=ADDRESS, contact_phone=PHONE, shipping_paise=shipping_paise, now=NOW,
    )
    return order


class WorkedExampleLedgerTests(TestCase):
    """The plan's worked example in paise, walked through every ledger event.

    Seller A: Makhana, items 50000, seller discount 10000 -> base 40000, commission 2000, payable 38000.
    Seller B: Stole, items 300000, platform discount 15000 -> base 300000, commission 15000, payable 285000.
    Customer pays 325000.
    """

    def setUp(self):
        self.seller_a = make_sellable_seller('ledger-a@example.com')
        self.seller_b = make_sellable_seller('ledger-b@example.com')
        self.order = _cart(self.seller_a, self.seller_b)
        self.a = self.order.seller_orders.get(seller=self.seller_a)
        self.b = self.order.seller_orders.get(seller=self.seller_b)
        self.line_a = self.a.items.get()
        self.line_b = self.b.items.get()

    def _holding(self):
        return account_balance('GATEWAY_HOLDING', order=self.order)

    def test_invariant_after_capture(self):
        ledger.post_capture(self.order)
        terms = assert_order_invariant(self.order)
        self.assertEqual(terms['holding'], 325000)
        self.assertEqual(terms['customer'], 325000)  # all funds still unallocated

    def test_invariant_after_allocation_matches_the_plan_formula(self):
        ledger.post_capture(self.order)
        ledger.post_allocation(self.a)
        ledger.post_allocation(self.b)
        self.assertEqual(account_balance('CUSTOMER', order=self.order), 0)
        assert_order_invariant(self.order)
        self.assertEqual(self._holding(),
                         account_balance('SELLER_PAYABLE', order=self.order)
                         + account_balance('SELLER_PAID', order=self.order)
                         + account_balance('PLATFORM_COMMISSION', order=self.order)
                         - account_balance('PLATFORM_DISCOUNT_COST', order=self.order))
        self.assertEqual(self._holding(), 325000)
        self.assertEqual(account_balance('SELLER_PAYABLE', order=self.order), 38000 + 285000)
        self.assertEqual(account_balance('PLATFORM_COMMISSION', order=self.order), 2000 + 15000)
        self.assertEqual(account_balance('PLATFORM_DISCOUNT_COST', order=self.order), 15000)

    def test_invariant_after_release(self):
        self._allocate_all()
        ledger.post_release(self.a)
        terms = assert_order_invariant(self.order)
        self.assertEqual(terms['seller_paid'], 38000)
        self.assertEqual(terms['seller_payable'], 285000)
        self.assertEqual(terms['holding'], 325000)

    def test_invariant_after_partial_refund(self):
        self._allocate_all()
        ledger.post_release(self.a)
        # Refund 100000 of Seller B's stole. Its remaining shares are payable 285000, commission 15000, discount 15000.
        parts = apportion_refund(100000, payable_remaining=285000, commission_remaining=15000,
                                 discount_remaining=15000)
        ledger.post_refund_components(
            self.order, refund_paise=100000, seller_reversal_paise=parts.seller_reversal,
            commission_reversal_paise=parts.commission_reversal, discount_reversal_paise=parts.discount_reversal,
            seller_order=self.b,
        )
        assert_order_invariant(self.order)
        self.assertEqual(self._holding(), 225000)

    def test_invariant_after_full_refund_of_the_stole(self):
        self._allocate_all()
        ledger.post_release(self.a)
        parts = apportion_refund(100000, payable_remaining=285000, commission_remaining=15000,
                                 discount_remaining=15000)
        ledger.post_refund_components(self.order, refund_paise=100000,
                                      seller_reversal_paise=parts.seller_reversal,
                                      commission_reversal_paise=parts.commission_reversal,
                                      discount_reversal_paise=parts.discount_reversal, seller_order=self.b)
        # The last refund of this line takes the remainder: 185000 of its 285000 cash, all of the rest.
        remaining = (285000 - parts.seller_reversal, 15000 - parts.commission_reversal,
                     15000 - parts.discount_reversal)
        last_refund = remaining[0] + remaining[1] - remaining[2]
        last = apportion_refund(last_refund, payable_remaining=remaining[0],
                                commission_remaining=remaining[1], discount_remaining=remaining[2])
        self.assertEqual((last.seller_reversal, last.commission_reversal, last.discount_reversal), remaining)
        ledger.post_refund_components(self.order, refund_paise=last_refund,
                                      seller_reversal_paise=last.seller_reversal,
                                      commission_reversal_paise=last.commission_reversal,
                                      discount_reversal_paise=last.discount_reversal, seller_order=self.b)
        assert_order_invariant(self.order)
        self.assertEqual(self._holding(), 40000)  # only Seller A's line remains, unpaid by refund

    def test_invariant_after_refund_after_release(self):
        self._allocate_all()
        ledger.post_release(self.a)
        ledger.post_release(self.b)
        # Refund all of Seller A's line after its payout was released: 38000 + 2000 - 0 = 40000.
        ledger.post_refund_components(self.order, refund_paise=40000, seller_reversal_paise=38000,
                                      commission_reversal_paise=2000, discount_reversal_paise=0,
                                      released=True, seller_order=self.a)
        terms = assert_order_invariant(self.order)
        self.assertEqual(terms['holding'], 325000 - 40000)
        self.assertEqual(terms['seller_paid'], 38000 + 285000 - 38000)  # A's paid amount reversed out

    def test_refund_components_must_add_up(self):
        with self.assertRaises(LedgerError):
            ledger.post_refund_components(self.order, refund_paise=100, seller_reversal_paise=50,
                                          commission_reversal_paise=10, discount_reversal_paise=0)

    def test_zero_components_write_no_rows(self):
        before = LedgerPosting.objects.count()
        ledger.post_refund_components(self.order, refund_paise=0, seller_reversal_paise=0,
                                      commission_reversal_paise=0, discount_reversal_paise=0)
        self.assertEqual(LedgerPosting.objects.count(), before)

    def test_unknown_account_is_refused(self):
        with self.assertRaises(LedgerError):
            ledger._write_group(order=self.order, seller_order=None, posting_type='X', ref_type='', ref_id='',
                                rows=[('MYSTERY', 'CUSTOMER', 5)])

    def _allocate_all(self):
        ledger.post_capture(self.order)
        ledger.post_allocation(self.a)
        ledger.post_allocation(self.b)


class ShippingLedgerTests(TestCase):
    def test_shipping_is_allocated_and_customer_clears(self):
        seller_a = make_sellable_seller('ship-a@example.com')
        seller_b = make_sellable_seller('ship-b@example.com')
        order = _cart(seller_a, seller_b, shipping_paise=5000)
        self.assertEqual(order.total_paise, 330000)
        ledger.post_capture(order)
        ledger.post_allocation(order.seller_orders.get(seller=seller_a))
        ledger.post_allocation(order.seller_orders.get(seller=seller_b))
        ledger.post_shipping_allocation(order)
        self.assertEqual(account_balance('CUSTOMER', order=order), 0)
        self.assertEqual(account_balance('SHIPPING_COLLECTED', order=order), 5000)
        terms = assert_order_invariant(order)
        self.assertEqual(terms['holding'], 330000)


def _order_for_append_tests():
    seller = make_sellable_seller('append-only@example.com')
    variant = make_sellable_variant(seller, make_category('Food'), price_paise=1000)
    order = create_order(client_token=uuid4().hex, customer=make_user('append-buyer@example.com'),
                         lines=[{'variant': variant, 'quantity': 1}], shipping_address=ADDRESS,
                         contact_phone=PHONE, now=NOW)
    ledger.post_capture(order)
    return order


class LedgerAppendOnlyTests(TestCase):
    def setUp(self):
        self.order = _order_for_append_tests()

    def test_posting_cannot_be_edited(self):
        posting = LedgerPosting.objects.first()
        posting.amount_paise = 1
        with self.assertRaises(AppendOnlyError):
            posting.save()

    def test_posting_cannot_be_deleted(self):
        with self.assertRaises(AppendOnlyError):
            LedgerPosting.objects.first().delete()

    def test_zero_amount_posting_is_refused_by_the_database(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                LedgerPosting.objects.create(group_id=uuid4(), order=self.order,
                                             debit_account='CUSTOMER', credit_account='GATEWAY_HOLDING',
                                             amount_paise=0, posting_type='X')


class FeeConfigTests(TestCase):
    def test_row_in_force_is_the_latest_before_the_date(self):
        base = FeeConfig.objects.order_by('-effective_from').first().effective_from
        FeeConfig.objects.create(effective_from=base + datetime.timedelta(days=10), commission_bps=500)
        FeeConfig.objects.create(effective_from=base + datetime.timedelta(days=20), commission_bps=800)
        self.assertEqual(FeeConfig.current(base + datetime.timedelta(days=25)).commission_bps, 800)
        self.assertEqual(FeeConfig.current(base + datetime.timedelta(days=15)).commission_bps, 500)

    def test_seeded_row_is_in_force_after_migrations(self):
        row = FeeConfig.current(NOW)
        self.assertIsNotNone(row.pk)
        self.assertEqual((row.commission_bps, row.fee_mode, row.payout_hold_days), (500, 'SELLER_COMMISSION', 8))

    def test_missing_config_is_an_error_unless_a_test_asks_for_defaults(self):
        FeeConfig.objects.all().delete()
        with self.assertRaises(FeeConfigMissing):
            FeeConfig.current(NOW)
        defaults = FeeConfig.current(NOW, allow_default=True)
        self.assertEqual((defaults.commission_bps, defaults.fee_mode), (500, 'SELLER_COMMISSION'))
        self.assertIsNone(defaults.pk)

    def test_rows_cannot_be_edited_or_deleted(self):
        row = FeeConfig.objects.create(effective_from=NOW, commission_bps=500)
        row.commission_bps = 900
        with self.assertRaises(AppendOnlyError):
            row.save()
        with self.assertRaises(AppendOnlyError):
            row.delete()

    def test_commission_limit_enforced_by_database(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                FeeConfig.objects.create(effective_from=NOW, commission_bps=5000)


class PayoutCheckTests(TestCase):
    def test_only_activated_accounts_can_receive_payouts(self):
        seller = make_sellable_seller('payout-check@example.com', payout=False)
        self.assertFalse(seller_can_receive_payouts(seller))
        SellerPayoutAccount.objects.create(seller=seller, activation_status=SellerPayoutAccount.UNDER_REVIEW)
        self.assertFalse(seller_can_receive_payouts(seller))
        SellerPayoutAccount.objects.filter(seller=seller).update(activation_status=SellerPayoutAccount.ACTIVATED)
        self.assertTrue(seller_can_receive_payouts(seller))


class ModelGuardTests(TestCase):
    def test_order_total_must_match_its_parts(self):
        from orders.models import Order
        order = _order_for_append_tests()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Order.objects.filter(pk=order.pk).update(total_paise=999)

    def test_webhook_event_is_unique_per_source(self):
        from payments.models import WebhookEvent
        WebhookEvent.objects.create(event_id='evt_1', event_type='payment.captured', payload={})
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                WebhookEvent.objects.create(event_id='evt_1', event_type='payment.captured', payload={})
