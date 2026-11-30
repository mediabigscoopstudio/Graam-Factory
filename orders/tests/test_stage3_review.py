"""Tests for the Stage 3 review fixes."""
import datetime
import inspect
import pathlib
from unittest import mock
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase
from django.utils import timezone

from orders import fulfilment
from orders.fulfilment import accept_order, cancel_seller_order, dispatch_order, mark_delivered, pack_order
from orders.models import FeeConfig, Order, OrderItem, ReturnRequest, SellerOrder, Shipment
from orders.returns import approve_return, complete_refund, open_return_request, reject_return, start_check
from orders.services import create_order
from orders.tests.helpers import ADDRESS
from orders.tests.test_fulfilment import FulfilmentBase
from orders.tests.test_returns import ReturnBase
from payments import services as payment_services
from payments.gateway import GatewayError
from payments.ledger import account_balance, assert_order_invariant, order_invariant_terms
from payments.models import Payment, Refund, RefundLine, Transfer
from payments.tests.test_razorpay import PaidOrderBase
from seller.models import Stock

NOW = timezone.now()
BASE_DIR = pathlib.Path(__file__).resolve().parents[2]


class CancelClaimTests(FulfilmentBase):
    def test_every_forward_step_refuses_an_order_being_cancelled(self):
        SellerOrder.objects.filter(pk=self.a.pk).update(cancel_in_progress=True)
        with self.assertRaises(ValidationError):
            accept_order(self.a, actor=self.seller_user, now=NOW)
        SellerOrder.objects.filter(pk=self.a.pk).update(status=SellerOrder.ACCEPTED)
        with self.assertRaises(ValidationError):
            pack_order(self.a, actor=self.seller_user, now=NOW)
        SellerOrder.objects.filter(pk=self.a.pk).update(status=SellerOrder.PACKED)
        with self.assertRaises(ValidationError):
            dispatch_order(self.a, actor=self.seller_user, carrier_name='X', tracking_number='1', now=NOW)
        SellerOrder.objects.filter(pk=self.a.pk).update(status=SellerOrder.DISPATCHED)
        with self.assertRaises(ValidationError):
            mark_delivered(self.a, actor=self.seller_user, now=NOW)

    def test_dispatch_racing_a_cancel_cannot_get_through(self):
        accept_order(self.a, actor=self.seller_user, now=NOW)
        pack_order(self.a, actor=self.seller_user, now=NOW)
        outcome = {}
        real = payment_services.execute_system_refund

        def refund_while_a_dispatch_tries_to_slip_in(*args, **kwargs):
            try:
                dispatch_order(self.a, actor=self.seller_user, carrier_name='Fast', tracking_number='9', now=NOW)
                outcome['dispatch'] = 'went through'
            except ValidationError as error:
                outcome['dispatch'] = error.messages[0]
            return real(*args, **kwargs)

        with mock.patch('payments.services.execute_system_refund', side_effect=refund_while_a_dispatch_tries_to_slip_in):
            cancel_seller_order(self.a, actor=self.seller_user, reason='Out of stock', gateway=self.gateway)
        self.assertIn('being cancelled', outcome['dispatch'])
        self.assertEqual(SellerOrder.objects.get(pk=self.a.pk).status, SellerOrder.CANCELLED)
        self.assertFalse(Shipment.objects.filter(seller_order=self.a).exists())

    def test_the_claim_is_cleared_when_the_cancellation_finishes(self):
        cancel_seller_order(self.a, actor=self.seller_user, reason='x', gateway=self.gateway)
        self.assertFalse(SellerOrder.objects.get(pk=self.a.pk).cancel_in_progress)

    def test_a_failed_refund_leaves_the_claim_and_a_retry_continues(self):
        self.gateway.fail_after = {'create_refund': 0}
        with self.assertRaises(ValidationError):
            cancel_seller_order(self.a, actor=self.seller_user, reason='x', gateway=self.gateway)
        stuck = SellerOrder.objects.get(pk=self.a.pk)
        self.assertEqual((stuck.status, stuck.cancel_in_progress), (SellerOrder.PAID, True))
        with self.assertRaises(ValidationError):
            accept_order(self.a, actor=self.seller_user, now=NOW)  # cannot slip forward in the meantime
        self.gateway.fail_after = {}
        cancel_seller_order(self.a, actor=self.seller_user, reason='x', gateway=self.gateway)
        self.assertEqual(SellerOrder.objects.get(pk=self.a.pk).status, SellerOrder.CANCELLED)

    def test_status_is_rechecked_inside_the_final_lock(self):
        real = payment_services.execute_system_refund

        def refund_then_the_order_moves(*args, **kwargs):
            result = real(*args, **kwargs)
            SellerOrder.objects.filter(pk=self.a.pk).update(status=SellerOrder.DISPATCHED)  # something forced it
            return result

        with mock.patch('payments.services.execute_system_refund', side_effect=refund_then_the_order_moves):
            with self.assertRaises(ValidationError):
                cancel_seller_order(self.a, actor=self.seller_user, reason='x', gateway=self.gateway)
        self.assertEqual(SellerOrder.objects.get(pk=self.a.pk).status, SellerOrder.DISPATCHED)


class RestockOnceTests(FulfilmentBase):
    def _on_hand(self):
        return Stock.objects.get(variant=self.line_a.variant).quantity_on_hand

    def test_crash_after_the_refund_then_retry_restocks_exactly_once(self):
        before = self._on_hand()
        with mock.patch('orders.fulfilment.stock.restock', side_effect=RuntimeError('crash after the refund')):
            with self.assertRaises(RuntimeError):
                cancel_seller_order(self.a, actor=self.seller_user, reason='x', gateway=self.gateway)
        self.assertEqual(Refund.objects.get().status, Refund.PROCESSED)   # the refund did happen
        self.assertEqual(self._on_hand(), before)                          # nothing restocked yet
        cancel_seller_order(self.a, actor=self.seller_user, reason='x', gateway=self.gateway)
        self.assertEqual(self._on_hand(), before + 1)
        item = OrderItem.objects.get(pk=self.line_a.pk)
        self.assertEqual(item.restocked_quantity, item.quantity)
        cancel_seller_order(self.a, actor=self.seller_user, reason='x', gateway=self.gateway)  # already cancelled
        self.assertEqual(self._on_hand(), before + 1)

    def test_restock_does_not_depend_on_what_is_still_refundable(self):
        # The line was fully refunded by master before the cancel runs: nothing is left to refund,
        # but the units still go back on the shelf.
        from payments.services import approve_refund, request_refund
        refund = request_refund(self.order, lines=[(self.line_a, 1)], reason_code='OTHER', note='',
                                requested_by=self.staff)
        approve_refund(refund, approved_by=self.staff, gateway=self.gateway)
        before = self._on_hand()
        cancel_seller_order(self.a, actor=self.seller_user, reason='x', gateway=self.gateway)
        self.assertEqual(self._on_hand(), before + 1)


class PayoutHeldWhileApprovedTests(ReturnBase):
    def _job(self):
        with mock.patch('payments.management.commands.release_due_payouts.Command._gateway', return_value=self.gateway):
            call_command('release_due_payouts', stdout=mock.Mock())

    def _approve(self):
        rr = self._open()
        start_check(rr, actor=self.staff, note='ok')
        return approve_return(rr, actor=self.staff)

    def test_an_approved_return_holds_the_payout(self):
        Transfer.objects.update(release_after=NOW - datetime.timedelta(days=1))
        self._approve()
        self._job()
        self.assertEqual(Transfer.objects.get(seller_order=self.b).status, Transfer.ON_HOLD)

    def test_a_refund_in_flight_for_the_seller_holds_the_payout_but_not_anothers(self):
        Transfer.objects.update(release_after=NOW - datetime.timedelta(days=1))
        refund = payment_services.request_refund(self.order, lines=[(self.line_b, 1)], reason_code='OTHER',
                                                 note='', requested_by=self.staff)
        Refund.objects.filter(pk=refund.pk).update(status=Refund.PROCESSING)
        self._job()
        self.assertEqual(Transfer.objects.get(seller_order=self.b).status, Transfer.ON_HOLD)
        self.assertEqual(Transfer.objects.get(seller_order=self.a).status, Transfer.RELEASED)

    def test_a_new_return_cannot_be_opened_while_one_is_approved(self):
        self._approve()
        with self.assertRaises(ValidationError):
            self._open()

    def test_after_rejection_a_new_return_can_be_opened(self):
        rr = self._open()
        reject_return(rr, actor=self.staff, reason='no damage')
        self._open()


class OneOpenReturnTests(ReturnBase):
    def test_the_database_refuses_a_second_open_return(self):
        self._open()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ReturnRequest.objects.create(seller_order=self.b, requested_by=self.customer, reason_code='OTHER',
                                             status=ReturnRequest.CHECK_IN_PROGRESS)

    def test_closed_returns_do_not_count(self):
        rr = self._open()
        reject_return(rr, actor=self.staff, reason='no')
        ReturnRequest.objects.create(seller_order=self.b, requested_by=self.customer, reason_code='OTHER',
                                     status=ReturnRequest.REQUESTED)

    def test_requested_and_approved_items_are_kept_separately(self):
        rr = self._open()
        self.assertEqual(rr.approved_items, [])
        start_check(rr, actor=self.staff, note='ok')
        approved = approve_return(rr, actor=self.staff)
        self.assertEqual(approved.requested_items, [{'order_item': str(self.line_b.pk), 'quantity': 1}])
        self.assertEqual(approved.approved_items, approved.requested_items)


class CompleteRefundResumeTests(ReturnBase):
    def _approved(self):
        rr = self._open()
        start_check(rr, actor=self.staff, note='ok')
        return approve_return(rr, actor=self.staff)

    def test_a_failure_part_way_leaves_the_return_approved_and_a_retry_finishes_it(self):
        rr = self._approved()
        self.gateway.fail_after = {'create_refund': 0}
        with self.assertRaises(ValidationError):
            complete_refund(rr, actor=self.staff, gateway=self.gateway)
        self.assertEqual(ReturnRequest.objects.get(pk=rr.pk).status, ReturnRequest.APPROVED)
        refund = Refund.objects.get()
        self.assertEqual(refund.status, Refund.PROCESSING)
        self.gateway.fail_after = {}
        done = complete_refund(ReturnRequest.objects.get(pk=rr.pk), actor=self.staff, gateway=self.gateway)
        self.assertEqual(done.status, ReturnRequest.REFUNDED)
        self.assertEqual(Refund.objects.count(), 1)
        self.assertEqual(len([c for c in self.gateway.calls if c[0] == 'create_reversal']), 1)

    def test_the_return_is_refunded_only_when_the_refund_is_processed(self):
        rr = self._approved()
        with mock.patch('payments.services.approve_refund') as approve:
            approve.return_value = mock.Mock(status=Refund.PROCESSING)
            result = complete_refund(rr, actor=self.staff, gateway=self.gateway)
        self.assertEqual(result.status, ReturnRequest.APPROVED)


class AtomicSideEffectTests(FulfilmentBase):
    def test_dispatch_rolls_back_if_the_shipment_cannot_be_created(self):
        accept_order(self.a, actor=self.seller_user, now=NOW)
        pack_order(self.a, actor=self.seller_user, now=NOW)
        with mock.patch('orders.fulfilment.Shipment.objects.create', side_effect=RuntimeError('db down')):
            with self.assertRaises(RuntimeError):
                dispatch_order(self.a, actor=self.seller_user, carrier_name='X', tracking_number='1', now=NOW)
        so = SellerOrder.objects.get(pk=self.a.pk)
        self.assertEqual((so.status, so.dispatched_at), (SellerOrder.PACKED, None))

    def test_delivery_rolls_back_if_the_hold_cannot_be_started(self):
        self._to_dispatched()
        with mock.patch('payments.models.Transfer.objects.filter', side_effect=RuntimeError('db down')):
            with self.assertRaises(RuntimeError):
                mark_delivered(self.a, actor=self.seller_user, now=NOW)
        self.assertEqual(SellerOrder.objects.get(pk=self.a.pk).status, SellerOrder.DISPATCHED)

    def test_status_shipment_and_hold_move_together(self):
        self._to_dispatched()
        self.assertTrue(Shipment.objects.filter(seller_order=self.a).exists())
        mark_delivered(self.a, actor=self.seller_user, now=NOW)
        transfer = Transfer.objects.get(seller_order=self.a)
        self.assertIsNotNone(transfer.release_after)
        self.assertEqual(SellerOrder.objects.get(pk=self.a.pk).status, SellerOrder.DELIVERED)


class HoldEqualsReturnWindowTests(PaidOrderBase):
    def test_the_current_row_sets_the_payout_hold_equal_to_the_return_window(self):
        row = FeeConfig.current(NOW)
        self.assertEqual(row.payout_hold_days, row.return_window_days)
        self.assertEqual(row.payout_hold_days, 7)

    def test_history_is_kept_and_both_values_stay_configurable(self):
        self.assertTrue(FeeConfig.objects.filter(payout_hold_days=2).exists())   # the original row is untouched
        FeeConfig.objects.create(effective_from=NOW + datetime.timedelta(seconds=1), commission_bps=500,
                                 payout_hold_days=3, return_window_days=10)
        later = FeeConfig.current(NOW + datetime.timedelta(minutes=1))
        self.assertEqual((later.payout_hold_days, later.return_window_days), (3, 10))

    def test_delivery_uses_the_hold_in_force(self):
        self._pay()
        so = self.a
        accept_order(so, actor=so.seller.user, now=NOW)
        pack_order(so, actor=so.seller.user, now=NOW)
        dispatch_order(so, actor=so.seller.user, carrier_name='X', tracking_number='1', now=NOW)
        mark_delivered(so, actor=so.seller.user, now=NOW)
        self.assertEqual(Transfer.objects.get(seller_order=so).release_after, NOW + datetime.timedelta(days=7))


class SystemRefundIsUnreachableTests(SimpleTestCase):
    def test_public_refund_services_have_no_system_switch(self):
        for function in (payment_services.request_refund, payment_services.approve_refund):
            self.assertNotIn('system', inspect.signature(function).parameters)
            self.assertNotIn('enforce_threshold', inspect.signature(function).parameters)

    def test_passing_system_is_a_type_error(self):
        with self.assertRaises(TypeError):
            payment_services.request_refund(None, lines=[], reason_code='OTHER', note='', requested_by=None, system=True)
        with self.assertRaises(TypeError):
            payment_services.approve_refund(None, approved_by=None, gateway=None, system=True)

    def test_only_the_cancellation_rule_calls_the_unchecked_functions(self):
        offenders = []
        for path in BASE_DIR.rglob('*.py'):
            relative = path.relative_to(BASE_DIR).as_posix()
            if relative.startswith(('.venv', 'tests/')) or '/tests/' in relative or '/migrations/' in relative:
                continue
            text = path.read_text().replace('self._approve(', '').replace('def _approve(', '')   # unrelated seed helper
            for marker in ('_create_refund(', '_approve(', 'enforce_threshold=False', 'execute_system_refund('):
                if marker in text:
                    offenders.append((relative, marker))
        allowed = {
            ('payments/services.py', '_create_refund('), ('payments/services.py', '_approve('),
            ('payments/services.py', 'enforce_threshold=False'), ('payments/services.py', 'execute_system_refund('),
            ('orders/fulfilment.py', 'execute_system_refund('),
        }
        self.assertEqual(set(offenders) - allowed, set())

    def test_no_master_view_or_return_service_mentions_the_system_path(self):
        for relative in ['master', 'orders/returns.py']:
            path = BASE_DIR / relative
            files = list(path.rglob('*.py')) if path.is_dir() else [path]
            for file in files:
                if '/tests/' in file.as_posix():
                    continue
                text = file.read_text()
                for marker in ('execute_system_refund', 'enforce_threshold', 'system=True'):
                    self.assertNotIn(marker, text, f'{file} mentions {marker}')


class SystemRefundIdempotencyTests(FulfilmentBase):
    def test_the_refund_is_found_again_by_its_unique_key(self):
        cancel_seller_order(self.a, actor=self.seller_user, reason='x', gateway=self.gateway)
        refund = Refund.objects.get()
        self.assertEqual(refund.idempotency_key, f'system:cancel:{self.a.pk}')
        again = payment_services.execute_system_refund(
            self.order, lines=[], reason_code='OTHER', key=f'cancel:{self.a.pk}', note='x', gateway=self.gateway)
        self.assertEqual(again.pk, refund.pk)

    def test_the_key_is_unique_in_the_database(self):
        cancel_seller_order(self.a, actor=self.seller_user, reason='x', gateway=self.gateway)
        refund = Refund.objects.get()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Refund.objects.create(order=self.order, payment=refund.payment, amount_paise=1, reason_code='OTHER',
                                      idempotency_key=refund.idempotency_key)

    def test_master_refunds_have_no_key(self):
        refund = payment_services.request_refund(self.order, lines=[(self.line_a, 1)], reason_code='OTHER', note='',
                                                 requested_by=self.staff)
        self.assertIsNone(refund.idempotency_key)


class LatePaymentLedgerTests(PaidOrderBase):
    def _late_payment(self):
        self._start()
        Order.objects.filter(pk=self.order.pk).update(status=Order.EXPIRED)
        self._webhook('payment.captured', self._capture_payload())
        return Refund.objects.get()

    def test_invariant_holds_with_no_capture_posted_and_the_refund_pending(self):
        self._late_payment()
        terms = assert_order_invariant(self.order)
        self.assertEqual((terms['holding'], terms['right_side']), (0, 0))

    def test_invariant_holds_after_the_late_payment_is_refunded(self):
        refund = self._late_payment()
        payment_services.approve_refund(refund, approved_by=self.staff, gateway=self.gateway)
        terms = assert_order_invariant(self.order)
        self.assertEqual((terms['holding'], terms['customer']), (0, 0))
        self.assertEqual(Refund.objects.get().status, Refund.PROCESSED)


class CancelWithShippingAndDiscountTests(PaidOrderBase):
    def setUp(self):
        super().setUp()
        from orders.tests.helpers import make_sellable_variant
        category = self.line_a.variant.product.category
        va = make_sellable_variant(self.seller_a, category, price_paise=100000, title='Pickle big', stock=10)
        vb = make_sellable_variant(self.seller_b, self.line_b.variant.product.category, price_paise=100000,
                                   title='Stole big', stock=10)
        self.order = create_order(
            client_token=uuid4().hex, customer=self.customer,
            lines=[{'variant': va, 'quantity': 1}, {'variant': vb, 'quantity': 1}],
            seller_discounts={self.seller_a.pk: 3000}, order_platform_discount_paise=2000, shipping_paise=5000,
            shipping_address=ADDRESS, contact_phone='+919876543210', now=NOW)
        self.a = self.order.seller_orders.get(seller=self.seller_a)
        self.b = self.order.seller_orders.get(seller=self.seller_b)
        self._pay()

    def test_the_order_total_includes_shipping_and_both_discounts(self):
        self.assertEqual(self.order.total_paise, 200000 - 3000 - 2000 + 5000)

    def test_refund_equals_the_sellers_cash_and_the_holding_still_balances(self):
        expected = self.a.items_paise - self.a.seller_discount_paise - self.a.platform_discount_paise
        self.assertEqual(expected, 96000)
        cancel_seller_order(self.a, actor=self.seller_a.user, reason='Out of stock', gateway=self.gateway)
        refund = Refund.objects.get()
        self.assertEqual(refund.amount_paise, expected)
        terms = order_invariant_terms(self.order)
        self.assertEqual(terms['holding'], 200000 - 3000 - 2000 + 5000 - expected)
        right = (terms['customer'] + terms['seller_payable'] + terms['seller_paid'] + terms['commission']
                 - terms['discount'] + terms['shipping'])
        self.assertEqual(terms['holding'], right)
        self.assertEqual(terms['shipping'], 5000)    # shipping stays with the platform
        self.assertEqual(terms['customer'], 0)
        self.assertEqual(terms['holding'], 104000)
