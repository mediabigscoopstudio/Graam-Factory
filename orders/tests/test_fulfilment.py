import datetime
from unittest import mock

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.utils import timezone

from accounts.tests.helpers import make_user
from audit.models import AuditLog
from orders.fulfilment import (accept_order, cancel_seller_order, dispatch_order, mark_delivered, pack_order)
from orders.models import Order, SellerOrder, Shipment
from payments.ledger import assert_order_invariant
from payments.models import Refund, Transfer
from payments.tests.test_razorpay import PaidOrderBase
from seller.models import Stock

NOW = timezone.now()


class FulfilmentBase(PaidOrderBase):
    def setUp(self):
        super().setUp()
        self._pay()
        self.seller_user = self.seller_a.user

    def _to_dispatched(self, seller_order=None, now=NOW):
        so = seller_order or self.a
        accept_order(so, actor=so.seller.user, now=now)
        pack_order(so, actor=so.seller.user, now=now)
        dispatch_order(so, actor=so.seller.user, carrier_name='Delhivery', tracking_number='DL123', now=now)
        return so


class AcceptPackDispatchDeliverTests(FulfilmentBase):
    def test_full_path_for_the_owning_seller(self):
        so = self.a
        accept_order(so, actor=self.seller_user, now=NOW)
        self.assertEqual(SellerOrder.objects.get(pk=so.pk).status, SellerOrder.ACCEPTED)
        pack_order(so, actor=self.seller_user, now=NOW)
        dispatch_order(so, actor=self.seller_user, carrier_name='Delhivery', tracking_number='DL123', now=NOW)
        delivered = mark_delivered(so, actor=self.seller_user, now=NOW)
        self.assertEqual(delivered.status, SellerOrder.DELIVERED)
        self.assertEqual(delivered.delivered_at, NOW)

    def test_dispatch_creates_the_shipment_from_entered_details(self):
        self._to_dispatched()
        shipment = Shipment.objects.get(seller_order=self.a)
        self.assertEqual((shipment.carrier_name, shipment.tracking_number, shipment.status),
                         ('Delhivery', 'DL123', Shipment.IN_TRANSIT))

    def test_dispatch_needs_tracking_details(self):
        accept_order(self.a, actor=self.seller_user, now=NOW)
        pack_order(self.a, actor=self.seller_user, now=NOW)
        with self.assertRaises(ValidationError):
            dispatch_order(self.a, actor=self.seller_user, carrier_name='', tracking_number='', now=NOW)

    def test_delivery_starts_the_payout_hold(self):
        self._to_dispatched()
        mark_delivered(self.a, actor=self.seller_user, now=NOW)
        transfer = Transfer.objects.get(seller_order=self.a)
        self.assertEqual(transfer.release_after, NOW + datetime.timedelta(days=8))
        self.assertEqual(Shipment.objects.get(seller_order=self.a).status, Shipment.DELIVERED)

    def test_steps_cannot_be_skipped(self):
        with self.assertRaises(ValidationError):
            pack_order(self.a, actor=self.seller_user, now=NOW)  # not accepted yet
        accept_order(self.a, actor=self.seller_user, now=NOW)
        with self.assertRaises(ValidationError):
            dispatch_order(self.a, actor=self.seller_user, carrier_name='X', tracking_number='1', now=NOW)
        with self.assertRaises(ValidationError):
            mark_delivered(self.a, actor=self.seller_user, now=NOW)

    def test_a_step_cannot_be_repeated(self):
        accept_order(self.a, actor=self.seller_user, now=NOW)
        with self.assertRaises(ValidationError):
            accept_order(self.a, actor=self.seller_user, now=NOW)

    def test_payout_is_released_only_after_the_hold(self):
        self._to_dispatched()
        mark_delivered(self.a, actor=self.seller_user, now=NOW)
        with mock.patch('payments.management.commands.release_due_payouts.Command._gateway', return_value=self.gateway):
            call_command('release_due_payouts', stdout=mock.Mock())
        self.assertEqual(Transfer.objects.get(seller_order=self.a).status, Transfer.ON_HOLD)  # hold not over
        Transfer.objects.filter(seller_order=self.a).update(release_after=NOW - datetime.timedelta(hours=1))
        with mock.patch('payments.management.commands.release_due_payouts.Command._gateway', return_value=self.gateway):
            call_command('release_due_payouts', stdout=mock.Mock())
        self.assertEqual(Transfer.objects.get(seller_order=self.a).status, Transfer.RELEASED)


class WhoMayActTests(FulfilmentBase):
    def test_another_seller_cannot_change_the_order(self):
        with self.assertRaises(PermissionDenied):
            accept_order(self.a, actor=self.seller_b.user, now=NOW)

    def test_the_customer_cannot_accept(self):
        with self.assertRaises(PermissionDenied):
            accept_order(self.a, actor=self.customer, now=NOW)

    def test_anonymous_cannot_act(self):
        with self.assertRaises(PermissionDenied):
            accept_order(self.a, actor=None, now=NOW)

    def test_a_non_master_staff_member_cannot_override(self):
        from accounts.models import StaffProfile
        agent = make_user('support-agent-f@example.com')
        StaffProfile.objects.create(user=agent, role=StaffProfile.SUPPORT_AGENT)
        with self.assertRaises(PermissionDenied):
            accept_order(self.a, actor=agent, override_reason='please', now=NOW)

    def test_master_override_needs_a_reason(self):
        with self.assertRaises(ValidationError):
            accept_order(self.a, actor=self.staff, override_reason='', now=NOW)

    def test_master_override_works_and_is_marked_in_the_audit_log(self):
        accept_order(self.a, actor=self.staff, override_reason='Seller phoned to accept', now=NOW)
        row = AuditLog.objects.filter(action='SELLER_ORDER_ACCEPTED').latest('created_at')
        self.assertTrue(row.after['override'])
        self.assertEqual(row.note, 'Seller phoned to accept')
        self.assertEqual(row.actor, self.staff)

    def test_seller_action_is_not_marked_as_an_override(self):
        accept_order(self.a, actor=self.seller_user, now=NOW)
        row = AuditLog.objects.filter(action='SELLER_ORDER_ACCEPTED').latest('created_at')
        self.assertFalse(row.after['override'])


class AcceptDeadlineTests(FulfilmentBase):
    def test_seller_cannot_accept_after_the_deadline(self):
        late = SellerOrder.objects.get(pk=self.a.pk).accept_by + datetime.timedelta(minutes=1)
        with self.assertRaises(ValidationError):
            accept_order(self.a, actor=self.seller_user, now=late)

    def test_seller_can_accept_just_before_the_deadline(self):
        almost = SellerOrder.objects.get(pk=self.a.pk).accept_by - datetime.timedelta(minutes=1)
        accept_order(self.a, actor=self.seller_user, now=almost)
        self.assertEqual(SellerOrder.objects.get(pk=self.a.pk).status, SellerOrder.ACCEPTED)

    def test_master_can_accept_late_with_a_reason(self):
        late = SellerOrder.objects.get(pk=self.a.pk).accept_by + datetime.timedelta(hours=5)
        accept_order(self.a, actor=self.staff, override_reason='Seller was ill', now=late)
        self.assertEqual(SellerOrder.objects.get(pk=self.a.pk).status, SellerOrder.ACCEPTED)


class CancelTests(FulfilmentBase):
    def test_seller_cancels_before_dispatch_and_the_customer_is_refunded(self):
        cancel_seller_order(self.a, actor=self.seller_user, reason='Out of ingredients', gateway=self.gateway)
        so = SellerOrder.objects.get(pk=self.a.pk)
        self.assertEqual((so.status, so.cancelled_by, so.cancel_reason), (SellerOrder.CANCELLED, 'SELLER', 'Out of ingredients'))
        refund = Refund.objects.get()
        self.assertEqual((refund.status, refund.amount_paise), (Refund.PROCESSED, 40000))
        self.assertEqual(Transfer.objects.get(seller_order=self.a).status, Transfer.REVERSED)
        assert_order_invariant(self.order)

    def test_stock_goes_back_on_the_shelf(self):
        before = Stock.objects.get(variant=self.line_a.variant).quantity_on_hand
        cancel_seller_order(self.a, actor=self.seller_user, reason='Out of ingredients', gateway=self.gateway)
        self.assertEqual(Stock.objects.get(variant=self.line_a.variant).quantity_on_hand, before + 1)

    def test_the_other_seller_is_untouched_and_the_order_stays_paid(self):
        cancel_seller_order(self.a, actor=self.seller_user, reason='Out of ingredients', gateway=self.gateway)
        self.assertEqual(SellerOrder.objects.get(pk=self.b.pk).status, SellerOrder.PAID)
        self.assertEqual(Order.objects.get(pk=self.order.pk).status, Order.PAID)
        self.assertEqual(Transfer.objects.get(seller_order=self.b).amount_reversed_paise, 0)

    def test_cancelling_every_seller_order_cancels_the_order(self):
        cancel_seller_order(self.a, actor=self.seller_user, reason='x', gateway=self.gateway)
        cancel_seller_order(self.b, actor=self.seller_b.user, reason='y', gateway=self.gateway)
        self.assertEqual(Order.objects.get(pk=self.order.pk).status, Order.CANCELLED)
        assert_order_invariant(self.order)

    def test_cancel_works_from_accepted_and_packed(self):
        accept_order(self.a, actor=self.seller_user, now=NOW)
        pack_order(self.a, actor=self.seller_user, now=NOW)
        cancel_seller_order(self.a, actor=self.seller_user, reason='Damaged in packing', gateway=self.gateway)
        self.assertEqual(SellerOrder.objects.get(pk=self.a.pk).status, SellerOrder.CANCELLED)

    def test_cancel_after_dispatch_is_refused(self):
        self._to_dispatched()
        with self.assertRaises(ValidationError):
            cancel_seller_order(self.a, actor=self.seller_user, reason='Changed my mind', gateway=self.gateway)

    def test_cancel_needs_a_reason(self):
        with self.assertRaises(ValidationError):
            cancel_seller_order(self.a, actor=self.seller_user, reason='  ', gateway=self.gateway)

    def test_customer_can_cancel_their_own_order_before_dispatch(self):
        cancel_seller_order(self.a, actor=self.customer, reason='Ordered by mistake', gateway=self.gateway)
        self.assertEqual(SellerOrder.objects.get(pk=self.a.pk).cancelled_by, 'CUSTOMER')

    def test_a_stranger_cannot_cancel(self):
        with self.assertRaises(PermissionDenied):
            cancel_seller_order(self.a, actor=make_user('stranger-c@example.com'), reason='x', gateway=self.gateway)

    def test_master_cancel_is_an_audited_override(self):
        cancel_seller_order(self.a, actor=self.staff, reason='Seller unreachable', gateway=self.gateway)
        row = AuditLog.objects.filter(action='SELLER_ORDER_CANCELLED').latest('created_at')
        self.assertTrue(row.after['override'])
        self.assertEqual(SellerOrder.objects.get(pk=self.a.pk).cancelled_by, 'MASTER')

    def test_failed_refund_leaves_the_order_alone_and_retry_does_not_refund_twice(self):
        self.gateway.fail_after = {'create_refund': 0}
        with self.assertRaises(ValidationError):
            cancel_seller_order(self.a, actor=self.seller_user, reason='Out of ingredients', gateway=self.gateway)
        self.assertEqual(SellerOrder.objects.get(pk=self.a.pk).status, SellerOrder.PAID)
        self.gateway.fail_after = {}
        cancel_seller_order(self.a, actor=self.seller_user, reason='Out of ingredients', gateway=self.gateway)
        self.assertEqual(SellerOrder.objects.get(pk=self.a.pk).status, SellerOrder.CANCELLED)
        self.assertEqual(len([c for c in self.gateway.calls if c[0] == 'create_reversal']), 1)
        self.assertEqual(Refund.objects.filter(status=Refund.PROCESSED).count(), 1)

    def test_cancelling_twice_is_a_no_op(self):
        cancel_seller_order(self.a, actor=self.seller_user, reason='x', gateway=self.gateway)
        cancel_seller_order(self.a, actor=self.seller_user, reason='x', gateway=self.gateway)
        self.assertEqual(Refund.objects.count(), 1)


class ExpireUnacceptedTests(FulfilmentBase):
    def _run(self):
        with mock.patch('payments.management.commands.expire_unaccepted_orders.RazorpayGateway', return_value=self.gateway):
            call_command('expire_unaccepted_orders', stdout=mock.Mock(), stderr=mock.Mock())

    def test_late_orders_are_cancelled_by_the_system_with_a_full_refund_for_that_seller(self):
        SellerOrder.objects.filter(pk=self.a.pk).update(accept_by=NOW - datetime.timedelta(hours=1))
        self._run()
        so = SellerOrder.objects.get(pk=self.a.pk)
        self.assertEqual((so.status, so.cancelled_by), (SellerOrder.CANCELLED, 'SYSTEM'))
        self.assertEqual(Refund.objects.get().amount_paise, 40000)
        assert_order_invariant(self.order)

    def test_orders_still_inside_their_window_are_left_alone(self):
        self._run()
        self.assertEqual(SellerOrder.objects.filter(status=SellerOrder.PAID).count(), 2)
        self.assertFalse(Refund.objects.exists())

    def test_an_accepted_order_is_never_expired(self):
        accept_order(self.a, actor=self.seller_user, now=NOW)
        SellerOrder.objects.filter(pk=self.a.pk).update(accept_by=NOW - datetime.timedelta(hours=1))
        self._run()
        self.assertEqual(SellerOrder.objects.get(pk=self.a.pk).status, SellerOrder.ACCEPTED)

    def test_running_twice_does_not_refund_twice(self):
        SellerOrder.objects.filter(pk=self.a.pk).update(accept_by=NOW - datetime.timedelta(hours=1))
        self._run()
        self._run()
        self.assertEqual(Refund.objects.count(), 1)

    def test_system_cancel_cannot_be_called_with_a_user(self):
        with self.assertRaises(PermissionDenied):
            cancel_seller_order(self.a, actor=self.seller_user, system=True, reason='x', gateway=self.gateway)
