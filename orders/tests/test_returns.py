import datetime
from unittest import mock

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.utils import timezone

from accounts.tests.helpers import make_user
from audit.models import AuditLog
from orders.fulfilment import accept_order, dispatch_order, mark_delivered, pack_order
from orders.models import ReturnCheck, ReturnRequest, SellerOrder
from orders.returns import (approve_return, complete_refund, open_return_request, reject_return, start_check)
from payments.ledger import assert_order_invariant
from payments.models import Refund, Transfer
from payments.tests.test_razorpay import PaidOrderBase

NOW = timezone.now()


class ReturnBase(PaidOrderBase):
    def setUp(self):
        super().setUp()
        self._pay()
        for so in (self.a, self.b):
            user = so.seller.user
            accept_order(so, actor=user, now=NOW)
            pack_order(so, actor=user, now=NOW)
            dispatch_order(so, actor=user, carrier_name='Delhivery', tracking_number=f'DL{so.pk.hex[:6]}', now=NOW)
            mark_delivered(so, actor=user, now=NOW)

    def _open(self, *, now=None, lines=None, requested_by=None, so=None):
        so = so or self.b
        item = so.items.get()
        return open_return_request(so, requested_by=requested_by or self.customer, reason_code='DAMAGED',
                                   customer_note='Arrived broken', lines=lines or [(item, 1)], now=now or NOW)


class OpenReturnTests(ReturnBase):
    def test_customer_opens_a_return_inside_the_window(self):
        rr = self._open(now=NOW + datetime.timedelta(days=6))
        self.assertEqual(rr.status, ReturnRequest.REQUESTED)
        self.assertEqual(rr.requested_items, [{'order_item': str(self.line_b.pk), 'quantity': 1}])

    def test_window_closes_after_seven_days(self):
        with self.assertRaises(ValidationError):
            self._open(now=NOW + datetime.timedelta(days=7, minutes=1))

    def test_just_inside_the_window_is_allowed(self):
        self._open(now=NOW + datetime.timedelta(days=7) - datetime.timedelta(minutes=1))

    def test_only_a_delivered_order_can_be_returned(self):
        SellerOrder.objects.filter(pk=self.b.pk).update(status=SellerOrder.DISPATCHED)
        with self.assertRaises(ValidationError):
            self._open()

    def test_only_the_customer_can_open_it(self):
        with self.assertRaises(PermissionDenied):
            self._open(requested_by=self.seller_b.user)
        with self.assertRaises(PermissionDenied):
            self._open(requested_by=make_user('other-customer@example.com'))

    def test_quantity_cannot_exceed_what_was_bought(self):
        with self.assertRaises(ValidationError):
            self._open(lines=[(self.line_b, 2)])

    def test_an_item_from_another_order_is_refused(self):
        with self.assertRaises(ValidationError):
            self._open(lines=[(self.line_a, 1)])  # seller A's item on seller B's order

    def test_a_second_open_return_is_refused(self):
        self._open()
        with self.assertRaises(ValidationError):
            self._open()

    def test_opening_is_audited(self):
        rr = self._open()
        self.assertTrue(AuditLog.objects.filter(action='RETURN_OPENED', target_id=str(rr.pk)).exists())


class PayoutHeldWhileOpenTests(ReturnBase):
    def _release_job(self):
        with mock.patch('payments.management.commands.release_due_payouts.Command._gateway', return_value=self.gateway):
            call_command('release_due_payouts', stdout=mock.Mock())

    def test_payout_is_skipped_while_a_return_is_open_and_released_after_rejection(self):
        Transfer.objects.update(release_after=NOW - datetime.timedelta(days=1))
        rr = self._open()
        self._release_job()
        self.assertEqual(Transfer.objects.get(seller_order=self.b).status, Transfer.ON_HOLD)
        self.assertEqual(Transfer.objects.get(seller_order=self.a).status, Transfer.RELEASED)
        reject_return(rr, actor=self.staff, reason='Photos show no damage')
        self._release_job()
        self.assertEqual(Transfer.objects.get(seller_order=self.b).status, Transfer.RELEASED)


class DecisionTests(ReturnBase):
    def test_check_notes_are_staff_only_and_append_only(self):
        rr = self._open()
        with self.assertRaises(PermissionDenied):
            start_check(rr, actor=self.customer, note='looks fine')
        start_check(rr, actor=self.staff, note='Box crushed')
        start_check(rr, actor=self.staff, note='Item cracked')
        self.assertEqual(ReturnCheck.objects.filter(return_request=rr).count(), 2)
        self.assertEqual(ReturnRequest.objects.get(pk=rr.pk).status, ReturnRequest.CHECK_IN_PROGRESS)

    def test_check_needs_a_note(self):
        with self.assertRaises(ValidationError):
            start_check(self._open(), actor=self.staff, note=' ')

    def test_nothing_is_approved_without_a_check(self):
        with self.assertRaises(ValidationError):
            approve_return(self._open(), actor=self.staff)

    def test_approval_is_staff_only(self):
        rr = self._open()
        start_check(rr, actor=self.staff, note='ok')
        with self.assertRaises(PermissionDenied):
            approve_return(rr, actor=self.seller_b.user)
        with self.assertRaises(PermissionDenied):
            approve_return(rr, actor=self.customer)

    def test_approval_prices_the_lines(self):
        rr = self._open()
        start_check(rr, actor=self.staff, note='Box crushed')
        approved = approve_return(rr, actor=self.staff, note='Replace not possible')
        self.assertEqual((approved.status, approved.approved_amount_paise), (ReturnRequest.APPROVED, 285000))
        self.assertEqual(approved.decided_by, self.staff)

    def test_approval_cannot_exceed_the_request(self):
        rr = self._open()
        start_check(rr, actor=self.staff, note='ok')
        with self.assertRaises(ValidationError):
            approve_return(rr, actor=self.staff, lines=[(self.line_b, 2)])

    def test_rejection_needs_a_reason_and_is_staff_only(self):
        rr = self._open()
        with self.assertRaises(ValidationError):
            reject_return(rr, actor=self.staff, reason='')
        with self.assertRaises(PermissionDenied):
            reject_return(rr, actor=self.customer, reason='no')
        rejected = reject_return(rr, actor=self.staff, reason='No damage visible')
        self.assertEqual((rejected.status, rejected.decision_note), (ReturnRequest.REJECTED, 'No damage visible'))

    def test_a_decided_return_cannot_be_decided_again(self):
        rr = self._open()
        reject_return(rr, actor=self.staff, reason='no')
        with self.assertRaises(ValidationError):
            reject_return(rr, actor=self.staff, reason='again')
        with self.assertRaises(ValidationError):
            start_check(rr, actor=self.staff, note='late note')


class CompleteRefundTests(ReturnBase):
    def _approved(self):
        rr = self._open()
        start_check(rr, actor=self.staff, note='Box crushed')
        return approve_return(rr, actor=self.staff)

    def test_refund_goes_through_the_stage_2_services(self):
        rr = self._approved()
        done = complete_refund(rr, actor=self.staff, gateway=self.gateway, confirm_amount_paise=285000)
        self.assertEqual(done.outcome, 'completed')
        self.assertEqual(done.return_request.status, ReturnRequest.REFUNDED)
        refund = Refund.objects.get()
        self.assertEqual((refund.status, refund.amount_paise, refund.return_request), (Refund.PROCESSED, 285000, rr))
        assert_order_invariant(self.order)

    def test_only_an_approved_return_can_be_refunded(self):
        with self.assertRaises(ValidationError):
            complete_refund(self._open(), actor=self.staff, gateway=self.gateway)

    def test_refund_is_master_only(self):
        with self.assertRaises(PermissionDenied):
            complete_refund(self._approved(), actor=self.seller_b.user, gateway=self.gateway)

    def test_refund_above_the_threshold_needs_the_amount_retyped(self):
        from orders.models import FeeConfig
        FeeConfig.objects.create(effective_from=NOW + datetime.timedelta(seconds=1), commission_bps=500,
                                 refund_confirm_threshold_paise=1000)
        rr = self._approved()
        with self.assertRaises(ValidationError):
            complete_refund(rr, actor=self.staff, gateway=self.gateway)
        done = complete_refund(ReturnRequest.objects.get(pk=rr.pk), actor=self.staff, gateway=self.gateway,
                               confirm_amount_paise=285000)
        self.assertEqual(done.outcome, 'completed')
        self.assertEqual(done.return_request.status, ReturnRequest.REFUNDED)

    def test_subset_approval_refunds_only_the_approved_lines(self):
        category = self.line_b.variant.product.category
        from catalogue.tests.helpers import make_category
        from orders.tests.helpers import make_sellable_variant
        two = make_sellable_variant(self.seller_b, category, price_paise=100000, title='Pair', stock=5)
        from orders.services import create_order
        from orders.tests.helpers import ADDRESS
        from uuid import uuid4
        order = create_order(client_token=uuid4().hex, customer=self.customer,
                             lines=[{'variant': two, 'quantity': 2}], shipping_address=ADDRESS,
                             contact_phone='+919876543210', now=NOW)
        self.order = order
        self._start()
        self._webhook('payment.captured', self._capture_payload())
        from payments.services import ensure_transfer_ids
        ensure_transfer_ids(order, gateway=self.gateway)
        so = order.seller_orders.get()
        user = self.seller_b.user
        accept_order(so, actor=user, now=NOW)
        pack_order(so, actor=user, now=NOW)
        dispatch_order(so, actor=user, carrier_name='X', tracking_number='1', now=NOW)
        mark_delivered(so, actor=user, now=NOW)
        item = so.items.get()
        rr = open_return_request(so, requested_by=self.customer, reason_code='DAMAGED', customer_note='',
                                 lines=[(item, 2)], now=NOW)
        start_check(rr, actor=self.staff, note='one is fine')
        approved = approve_return(rr, actor=self.staff, lines=[(item, 1)])
        self.assertEqual(approved.approved_amount_paise, 100000)  # one of two units at 100000 each
        complete_refund(approved, actor=self.staff, gateway=self.gateway)
        item.refresh_from_db()
        self.assertEqual(item.refunded_quantity, 1)
