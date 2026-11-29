import datetime
from collections import defaultdict

from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

from accounts.tests.helpers import make_user
from audit.models import AppendOnlyError
from catalogue.tests.helpers import make_category
from orders.models import FeeConfig
from orders.services import create_order
from orders.tests.helpers import ADDRESS, make_sellable_seller, make_sellable_variant
from payments import ledger
from payments.ledger import account_balance
from payments.models import LedgerPosting, SellerPayoutAccount, WebhookEvent
from payments.services import seller_can_receive_payouts

NOW = timezone.now()
PHONE = '+919876543210'


class WorkedExampleLedgerTests(TestCase):
    """The plan's worked example, posted through the ledger from capture to release."""

    def setUp(self):
        self.customer = make_user('ledger-buyer@example.com')
        self.seller_a = make_sellable_seller('ledger-a@example.com')
        self.seller_b = make_sellable_seller('ledger-b@example.com')
        self.makhana = make_sellable_variant(self.seller_a, make_category('Food'), price_paise=50000, title='Makhana')
        self.stole = make_sellable_variant(self.seller_b, make_category('Handloom and Textiles'),
                                           price_paise=300000, title='Stole')
        self.order = create_order(
            customer=self.customer,
            lines=[
                {'variant': self.makhana, 'quantity': 1, 'seller_discount_paise': 10000},
                {'variant': self.stole, 'quantity': 1, 'platform_discount_paise': 15000},
            ],
            shipping_address=ADDRESS, contact_phone=PHONE, now=NOW,
        )
        self.a = self.order.seller_orders.get(seller=self.seller_a)
        self.b = self.order.seller_orders.get(seller=self.seller_b)
        ledger.post_capture(self.order)
        ledger.post_allocation(self.a)
        ledger.post_allocation(self.b)

    def test_customer_paid_equals_payable_plus_commission_minus_discount(self):
        payable = account_balance('SELLER_PAYABLE', order=self.order)
        commission = account_balance('PLATFORM_COMMISSION', order=self.order)
        discount = account_balance('PLATFORM_DISCOUNT_COST', order=self.order)
        self.assertEqual(payable, 38000 + 285000)
        self.assertEqual(commission, 2000 + 15000)
        self.assertEqual(discount, 15000)
        self.assertEqual(self.order.total_paise, payable + commission - discount)

    def test_customer_account_clears_after_allocation(self):
        self.assertEqual(account_balance('CUSTOMER', order=self.order), 0)

    def test_gateway_holds_the_full_amount_before_release(self):
        self.assertEqual(account_balance('GATEWAY_HOLDING', order=self.order), 325000)

    def test_release_moves_payable_to_paid(self):
        ledger.post_release(self.a)
        self.assertEqual(account_balance('SELLER_PAID', order=self.order), 38000)
        self.assertEqual(account_balance('SELLER_PAYABLE', order=self.order), 285000)

    def test_every_group_balances(self):
        totals = defaultdict(lambda: [0, 0])
        for posting in LedgerPosting.objects.filter(order=self.order):
            totals[posting.group_id][0] += posting.amount_paise
            totals[posting.group_id][1] += posting.amount_paise
        self.assertTrue(totals)
        for debit, credit in totals.values():
            self.assertEqual(debit, credit)

    def test_refund_and_reversal_groups_post(self):
        ledger.post_refund(self.order, 2850, seller_order=self.b)
        ledger.post_reversal(self.b, 2850, released=False)
        self.assertEqual(account_balance('CUSTOMER_REFUNDED', order=self.order), 2850)
        self.assertEqual(account_balance('SELLER_REVERSAL', order=self.order), 2850)

    def test_zero_amount_rows_are_not_written(self):
        before = LedgerPosting.objects.count()
        ledger.post_reversal(self.a, 0, released=True)
        self.assertEqual(LedgerPosting.objects.count(), before)

    def test_unknown_account_is_refused(self):
        with self.assertRaises(ledger.LedgerError):
            ledger._write_group(order=self.order, seller_order=None, posting_type='X', ref_type='', ref_id='',
                                rows=[('MYSTERY', 'CUSTOMER', 5)])


def _order_for_append_tests():
    seller = make_sellable_seller('append-only@example.com')
    variant = make_sellable_variant(seller, make_category('Food'), price_paise=1000)
    order = create_order(customer=make_user('append-buyer@example.com'),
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
                LedgerPosting.objects.create(group_id=ledger.uuid.uuid4(), order=self.order,
                                             debit_account='CUSTOMER', credit_account='GATEWAY_HOLDING',
                                             amount_paise=0, posting_type='X')


class FeeConfigTests(TestCase):
    def test_row_in_force_is_the_latest_before_the_date(self):
        FeeConfig.objects.create(effective_from=NOW - datetime.timedelta(days=10), commission_bps=500)
        FeeConfig.objects.create(effective_from=NOW - datetime.timedelta(days=2), commission_bps=800)
        self.assertEqual(FeeConfig.current(NOW).commission_bps, 800)
        self.assertEqual(FeeConfig.current(NOW - datetime.timedelta(days=5)).commission_bps, 500)

    def test_defaults_when_no_row_exists(self):
        config = FeeConfig.current(NOW)
        self.assertEqual((config.commission_bps, config.fee_mode, config.payout_hold_days),
                         (500, 'SELLER_COMMISSION', 2))
        self.assertIsNone(config.pk)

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
        WebhookEvent.objects.create(event_id='evt_1', event_type='payment.captured', payload={})
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                WebhookEvent.objects.create(event_id='evt_1', event_type='payment.captured', payload={})
