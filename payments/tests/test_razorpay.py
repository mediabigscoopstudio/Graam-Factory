import datetime
import json
from unittest import mock
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import StaffProfile
from accounts.tests.base import HostTestCase, host_header
from accounts.tests.helpers import make_user
from audit.models import AuditLog
from catalogue.tests.helpers import make_category
from orders.models import FeeConfig, Order, OrderItem, ReturnRequest, SellerOrder
from orders.services import create_order
from orders.tests.helpers import ADDRESS, make_sellable_seller, make_sellable_variant
from payments import ledger
from payments.gateway import FakeGateway, GatewayError, LiveKeyRefused, RazorpayGateway, verify_webhook_signature
from payments.ledger import account_balance, assert_order_invariant
from payments.models import LedgerPosting, Payment, Refund, RefundLine, SellerPayoutAccount, Transfer, WebhookEvent
from payments.services import (approve_refund, ensure_transfer_ids, master_create_payout_account,
                               release_transfer, request_refund, resume_refund,
                               seller_request_payout_account, start_payment)
from payments.webhooks import receive, retry_failed

NOW = timezone.now()
PHONE = '+919876543210'
SECRET = 'test-webhook-secret'


def master(email):
    user = make_user(email)
    StaffProfile.objects.create(user=user, role=StaffProfile.SUPER_ADMIN)
    user.is_superuser = True
    user.is_staff = True
    user.save()
    return user


@override_settings(RAZORPAY_MAX_TRANSFERS_PER_ORDER=10)
class PaidOrderBase(TestCase):
    """Two sellers, a cart of 325000 paise, and the fake gateway. Helpers walk the order through payment."""

    def setUp(self):
        self.gateway = FakeGateway()
        self.seller_a = make_sellable_seller('rzp-a@example.com')
        self.seller_b = make_sellable_seller('rzp-b@example.com')
        makhana = make_sellable_variant(self.seller_a, make_category('Food'), price_paise=50000, title='Makhana')
        stole = make_sellable_variant(self.seller_b, make_category('Handloom and Textiles'),
                                      price_paise=300000, title='Stole')
        self.customer = make_user(f'rzp-buyer-{uuid4().hex[:6]}@example.com')
        self.order = create_order(
            client_token=uuid4().hex, customer=self.customer,
            lines=[{'variant': makhana, 'quantity': 1, 'seller_discount_paise': 10000},
                   {'variant': stole, 'quantity': 1, 'platform_discount_paise': 15000}],
            shipping_address=ADDRESS, contact_phone=PHONE, now=NOW,
        )
        self.a = self.order.seller_orders.get(seller=self.seller_a)
        self.b = self.order.seller_orders.get(seller=self.seller_b)
        self.line_a = self.a.items.get()
        self.line_b = self.b.items.get()
        self.staff = master(f'staff-{uuid4().hex[:6]}@example.com')

    def _start(self):
        return start_payment(self.order, gateway=self.gateway)

    def _webhook(self, event_type, payload, *, event_id=None, signature=None):
        raw = json.dumps({'event': event_type, 'payload': payload}).encode()
        sig = self.gateway.sign(raw) if signature is None else signature
        return receive(raw, signature=sig, header_event_id=event_id or uuid4().hex, secret=SECRET)

    def _capture_payload(self, amount=None, order_id=None):
        order = Order.objects.get(pk=self.order.pk)
        return {'payment': {'entity': {'id': f'pay_{uuid4().hex[:8]}', 'order_id': order_id or order.razorpay_order_id,
                                       'amount': amount if amount is not None else order.total_paise,
                                       'method': 'upi'}}}

    def _pay(self):
        self._start()
        self._webhook('payment.captured', self._capture_payload())
        self.order.refresh_from_db()
        ensure_transfer_ids(self.order, gateway=self.gateway)

    def _deliver(self, seller_order):
        SellerOrder.objects.filter(pk=seller_order.pk).update(status=SellerOrder.DELIVERED, delivered_at=NOW)
        Transfer.objects.filter(seller_order=seller_order).update(release_after=NOW - datetime.timedelta(days=1))


class StartPaymentTests(PaidOrderBase):
    def test_creates_one_gateway_order_with_held_transfers_per_seller(self):
        self._start()
        self.order.refresh_from_db()
        self.assertTrue(self.order.razorpay_order_id.startswith('order_'))
        self.assertEqual(len(self.gateway.store['orders']), 1)
        order = self.gateway.store['orders'][self.order.razorpay_order_id]
        self.assertEqual(sorted(t['amount'] for t in order['transfers']), [38000, 285000])
        self.assertTrue(all(t['on_hold'] for t in order['transfers']))

    def test_retry_after_a_crash_after_the_gateway_order_finds_it_by_receipt(self):
        self._start()
        Order.objects.filter(pk=self.order.pk).update(razorpay_order_id=None)
        Payment.objects.update(razorpay_order_id='')
        start_payment(self.order, gateway=self.gateway)
        self.assertEqual(len(self.gateway.store['orders']), 1)
        self.assertTrue(any(c[0] == 'find_order_by_receipt' for c in self.gateway.calls))

    def test_retry_when_the_order_is_already_saved_creates_nothing(self):
        self._start()
        self._start()
        self.assertEqual(len([c for c in self.gateway.calls if c[0] == 'create_order_with_transfers']), 1)
        self.assertEqual(Payment.objects.count(), 1)

    def test_refused_when_a_seller_has_no_active_payout_account(self):
        SellerPayoutAccount.objects.filter(seller=self.seller_b).update(activation_status=SellerPayoutAccount.UNDER_REVIEW)
        with self.assertRaises(ValidationError):
            self._start()
        self.assertEqual(self.gateway.calls, [])

    @override_settings(RAZORPAY_MAX_TRANSFERS_PER_ORDER=None)
    def test_two_sellers_refused_while_the_transfer_limit_is_unknown(self):
        with self.assertRaises(ValidationError):
            self._start()
        self.assertEqual(self.gateway.calls, [])


class WebhookTests(PaidOrderBase):
    def test_rejects_a_bad_signature_and_stores_nothing(self):
        self._start()
        status, _ = self._webhook('payment.captured', self._capture_payload(), signature='forged')
        self.assertEqual(status, 400)
        self.assertFalse(WebhookEvent.objects.exists())

    def test_capture_marks_everything_paid_and_balances(self):
        self._pay()
        self.assertEqual(self.order.status, Order.PAID)
        self.assertEqual(Payment.objects.get().status, Payment.CAPTURED)
        self.assertEqual(Transfer.objects.filter(status=Transfer.ON_HOLD).count(), 2)
        assert_order_invariant(self.order)
        self.assertEqual(account_balance('GATEWAY_HOLDING', order=self.order), 325000)

    def test_capture_consumes_reserved_stock(self):
        from seller.models import Stock
        self._pay()
        row = Stock.objects.get(variant=self.line_a.variant)
        self.assertEqual((row.quantity_on_hand, row.quantity_reserved), (99, 0))

    def test_duplicate_event_is_not_processed_twice(self):
        self._start()
        payload = self._capture_payload()
        self._webhook('payment.captured', payload, event_id='evt_same')
        postings = LedgerPosting.objects.count()
        self.assertEqual(self._webhook('payment.captured', payload, event_id='evt_same'), (200, 'already processed'))
        self.assertEqual(LedgerPosting.objects.count(), postings)

    def test_transfer_event_before_payment_is_retried_later(self):
        self._start()
        payload = {'transfer': {'entity': {'id': 'trf_live_1', 'status': 'processed',
                                           'notes': {'seller_order_id': str(self.a.pk)}, 'amount': 38000}}}
        status, _ = self._webhook('transfer.processed', payload, event_id='evt_transfer_first')
        self.assertEqual(status, 500)
        self.assertEqual(WebhookEvent.objects.get(event_id='evt_transfer_first').status, WebhookEvent.FAILED)
        self._pay()
        self.assertEqual(retry_failed(), 1)
        transfer = Transfer.objects.get(seller_order=self.a)
        self.assertEqual(transfer.rzp_status, 'processed')

    def test_transfer_processed_never_moves_a_held_transfer_out_of_on_hold(self):
        self._pay()
        transfer = Transfer.objects.get(seller_order=self.a)
        payload = {'transfer': {'entity': {'id': 'trf_x', 'status': 'processed', 'settlement_status': 'on_hold',
                                           'notes': {'seller_order_id': str(self.a.pk)}, 'amount': 38000}}}
        self._webhook('transfer.processed', payload)
        transfer.refresh_from_db()
        self.assertEqual(transfer.status, Transfer.ON_HOLD)
        self.assertEqual((transfer.rzp_status, transfer.rzp_settlement_status), ('processed', 'on_hold'))

    def test_transfer_failed_marks_failed(self):
        self._pay()
        payload = {'transfer': {'entity': {'id': 'trf_y', 'status': 'failed',
                                           'notes': {'seller_order_id': str(self.a.pk)}, 'amount': 38000}}}
        self._webhook('transfer.failed', payload)
        self.assertEqual(Transfer.objects.get(seller_order=self.a).status, Transfer.FAILED)

    def test_payment_after_expiry_is_recorded_and_a_full_refund_waits_for_approval(self):
        self._start()
        Order.objects.filter(pk=self.order.pk).update(status=Order.EXPIRED)
        status, message = self._webhook('payment.captured', self._capture_payload())
        self.assertEqual((status, message), (200, 'needs review'))
        self.assertEqual(WebhookEvent.objects.get().status, WebhookEvent.NEEDS_REVIEW)
        refund = Refund.objects.get()
        self.assertEqual((refund.status, refund.amount_paise, refund.unallocated),
                         (Refund.PENDING_APPROVAL, 325000, True))
        self.assertEqual(Payment.objects.get(status=Payment.CAPTURED).amount_paise, 325000)

    def test_amount_mismatch_is_recorded_for_review_not_retried(self):
        self._start()
        status, _ = self._webhook('payment.captured', self._capture_payload(amount=100))
        self.assertEqual(status, 200)
        self.assertEqual(WebhookEvent.objects.get().status, WebhookEvent.NEEDS_REVIEW)
        self.assertEqual(Refund.objects.get().amount_paise, 100)
        self.assertEqual(Order.objects.get(pk=self.order.pk).status, Order.PENDING_PAYMENT)

    def test_second_payment_on_a_paid_order_needs_review(self):
        self._pay()
        status, _ = self._webhook('payment.captured', self._capture_payload())
        self.assertEqual(status, 200)
        self.assertEqual(WebhookEvent.objects.latest('received_at').status, WebhookEvent.NEEDS_REVIEW)
        self.assertTrue(Refund.objects.filter(unallocated=True).exists())

    def test_unknown_event_is_ignored(self):
        status, _ = self._webhook('settlement.processed', {'settlement': {'entity': {}}})
        self.assertEqual(status, 200)
        self.assertEqual(WebhookEvent.objects.get().status, WebhookEvent.IGNORED)

    def test_route_activation_updates_the_payout_account(self):
        account = self.seller_a.payout_account
        account.razorpay_account_id = 'acc_route_1'
        account.activation_status = SellerPayoutAccount.UNDER_REVIEW
        account.save()
        status, _ = self._webhook('product.route.activated', {'product': {'entity': {'account_id': 'acc_route_1'}}})
        self.assertEqual(status, 200)
        account.refresh_from_db()
        self.assertEqual(account.activation_status, SellerPayoutAccount.ACTIVATED)

    def test_webhook_needs_only_the_secret_not_api_keys(self):
        self._start()
        env = {'RAZORPAY_KEY_ID': '', 'RAZORPAY_KEY_SECRET': ''}
        with mock.patch.dict('os.environ', env):
            self.assertTrue(verify_webhook_signature(SECRET, b'{}', self.gateway.sign(b'{}')))


class ReleaseTests(PaidOrderBase):
    def setUp(self):
        super().setUp()
        self._pay()

    def test_release_before_delivery_is_refused(self):
        with self.assertRaises(ValidationError):
            release_transfer(Transfer.objects.get(seller_order=self.a), gateway=self.gateway)
        self.assertFalse([c for c in self.gateway.calls if c[0] == 'release_transfer'])

    def test_release_after_delivery_posts_the_payout(self):
        self._deliver(self.a)
        release_transfer(Transfer.objects.get(seller_order=self.a), gateway=self.gateway)
        self.assertEqual(Transfer.objects.get(seller_order=self.a).status, Transfer.RELEASED)
        self.assertEqual(account_balance('SELLER_PAID', order=self.order), 38000)

    def test_partial_refund_while_held_then_release_pays_amount_minus_reversed(self):
        """Two units from seller B: refund one while the transfer is still held, then release after delivery."""
        category = self.line_b.variant.product.category
        stole2 = make_sellable_variant(self.seller_b, category, price_paise=100000, title='Stole pair', stock=10)
        order = create_order(client_token=uuid4().hex, customer=self.customer,
                             lines=[{'variant': stole2, 'quantity': 2}],
                             shipping_address=ADDRESS, contact_phone=PHONE, now=NOW)
        seller_order = order.seller_orders.get()
        item = seller_order.items.get()
        start_payment(order, gateway=self.gateway)
        order.refresh_from_db()
        payload = {'payment': {'entity': {'id': 'pay_pair', 'order_id': order.razorpay_order_id,
                                          'amount': order.total_paise, 'method': 'upi'}}}
        raw = json.dumps({'event': 'payment.captured', 'payload': payload}).encode()
        receive(raw, signature=self.gateway.sign(raw), header_event_id='evt_pair', secret=SECRET)
        ensure_transfer_ids(order, gateway=self.gateway)
        refund = request_refund(order, lines=[(item, 1)], reason_code='DAMAGED', note='', requested_by=self.staff)
        approve_refund(refund, approved_by=self.staff, gateway=self.gateway)
        transfer = Transfer.objects.get(seller_order=seller_order)
        transfer.refresh_from_db()
        reversed_amount = transfer.amount_reversed_paise
        self.assertEqual(transfer.status, Transfer.ON_HOLD)  # partial reversal does not change the status
        self.assertGreater(reversed_amount, 0)
        SellerOrder.objects.filter(pk=seller_order.pk).update(status=SellerOrder.DELIVERED, delivered_at=NOW)
        release_transfer(transfer, gateway=self.gateway)
        transfer.refresh_from_db()
        self.assertEqual(transfer.status, Transfer.RELEASED)
        self.assertEqual(account_balance('SELLER_PAID', order=order), transfer.amount_paise - reversed_amount)
        assert_order_invariant(order)

    def test_forced_release_needs_master_and_a_reason_and_is_audited(self):
        transfer = Transfer.objects.get(seller_order=self.a)
        with self.assertRaises(ValidationError):
            release_transfer(transfer, gateway=self.gateway, actor=self.staff, force=True, reason='')
        with self.assertRaises(PermissionDenied):
            release_transfer(transfer, gateway=self.gateway, actor=self.customer, force=True, reason='x')
        release_transfer(transfer, gateway=self.gateway, actor=self.staff, force=True, reason='Customer agreed')
        self.assertTrue(AuditLog.objects.filter(action='TRANSFER_RELEASED', note='Customer agreed').exists())

    def test_release_fetches_the_transfer_id_before_refusing(self):
        transfer = Transfer.objects.get(seller_order=self.a)
        transfer.razorpay_transfer_id = None
        transfer.save(update_fields=['razorpay_transfer_id'])
        self._deliver(self.a)
        release_transfer(transfer, gateway=self.gateway)
        self.assertEqual(Transfer.objects.get(seller_order=self.a).status, Transfer.RELEASED)

    def test_cancelled_seller_order_is_never_paid_out(self):
        SellerOrder.objects.filter(pk=self.a.pk).update(status=SellerOrder.CANCELLED)
        with self.assertRaises(ValidationError):
            release_transfer(Transfer.objects.get(seller_order=self.a), gateway=self.gateway, force=True,
                             actor=self.staff, reason='x')

    def test_release_due_payouts_skips_open_returns(self):
        self._deliver(self.a)
        self._deliver(self.b)
        ReturnRequest.objects.create(seller_order=self.b, requested_by=self.customer, reason_code='DAMAGED',
                                     status=ReturnRequest.REQUESTED)
        with mock.patch('payments.management.commands.release_due_payouts.Command._gateway', return_value=self.gateway):
            call_command('release_due_payouts', stdout=mock.Mock())
        self.assertEqual(Transfer.objects.get(seller_order=self.a).status, Transfer.RELEASED)
        self.assertEqual(Transfer.objects.get(seller_order=self.b).status, Transfer.ON_HOLD)


class RefundTests(PaidOrderBase):
    def setUp(self):
        super().setUp()
        self._pay()

    def test_request_needs_master(self):
        with self.assertRaises(PermissionDenied):
            request_refund(self.order, lines=[(self.line_a, 1)], reason_code='OTHER', note='', requested_by=self.customer)

    def test_amount_comes_from_the_lines(self):
        refund = request_refund(self.order, lines=[(self.line_b, 1)], reason_code='DAMAGED', note='',
                                requested_by=self.staff)
        self.assertEqual(refund.amount_paise, 285000)
        self.assertEqual(RefundLine.objects.get(refund=refund).order_item, self.line_b)

    def test_refund_above_what_was_paid_is_refused(self):
        with self.assertRaises(ValidationError):
            request_refund(self.order, lines=[(self.line_a, 2)], reason_code='OTHER', note='', requested_by=self.staff)

    def test_partial_refund_reverses_only_the_affected_seller(self):
        refund = request_refund(self.order, lines=[(self.line_b, 1)], reason_code='DAMAGED', note='',
                                requested_by=self.staff)
        approve_refund(refund, approved_by=self.staff, gateway=self.gateway)
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.PROCESSED)
        reversals = [c for c in self.gateway.calls if c[0] == 'create_reversal']
        self.assertEqual(len(reversals), 1)
        self.assertEqual(reversals[0][1]['transfer_id'], Transfer.objects.get(seller_order=self.b).razorpay_transfer_id)
        assert_order_invariant(self.order)
        self.assertEqual(account_balance('GATEWAY_HOLDING', order=self.order), 40000)

    def test_full_refund_is_explicit_reversals_plus_plain_refund_never_reverse_all(self):
        refund = request_refund(self.order, lines=[(self.line_a, 1), (self.line_b, 1)],
                                reason_code='OTHER', note='', requested_by=self.staff)
        approve_refund(refund, approved_by=self.staff, gateway=self.gateway)
        self.assertEqual(len([c for c in self.gateway.calls if c[0] == 'create_reversal']), 2)
        refund_calls = [c for c in self.gateway.calls if c[0] == 'create_refund']
        self.assertEqual(len(refund_calls), 1)
        self.assertNotIn('reverse_all', refund_calls[0][1])
        assert_order_invariant(self.order)
        self.assertEqual(account_balance('GATEWAY_HOLDING', order=self.order), 0)

    def test_approval_needs_master(self):
        refund = request_refund(self.order, lines=[(self.line_b, 1)], reason_code='OTHER', note='',
                                requested_by=self.staff)
        with self.assertRaises(PermissionDenied):
            approve_refund(refund, approved_by=self.customer, gateway=self.gateway)

    def test_refund_after_release_reduces_seller_paid(self):
        self._deliver(self.a)
        release_transfer(Transfer.objects.get(seller_order=self.a), gateway=self.gateway)
        refund = request_refund(self.order, lines=[(self.line_a, 1)], reason_code='DAMAGED', note='',
                                requested_by=self.staff)
        approve_refund(refund, approved_by=self.staff, gateway=self.gateway)
        self.assertEqual(account_balance('SELLER_PAID', order=self.order), 0)
        assert_order_invariant(self.order)

    def test_threshold_needs_the_amount_retyped(self):
        FeeConfig.objects.create(effective_from=NOW + datetime.timedelta(seconds=1), commission_bps=500,
                                 refund_confirm_threshold_paise=1000)
        refund = request_refund(self.order, lines=[(self.line_b, 1)], reason_code='OTHER', note='',
                                requested_by=self.staff)
        with self.assertRaises(ValidationError):
            approve_refund(refund, approved_by=self.staff, gateway=self.gateway)
        with self.assertRaises(ValidationError):
            approve_refund(refund, approved_by=self.staff, gateway=self.gateway, confirm_amount_paise=284999)
        approve_refund(refund, approved_by=self.staff, gateway=self.gateway, confirm_amount_paise=285000)
        self.assertEqual(Refund.objects.get(pk=refund.pk).status, Refund.PROCESSED)

    def test_one_processing_refund_per_order(self):
        refund_a = request_refund(self.order, lines=[(self.line_a, 1)], reason_code='OTHER', note='', requested_by=self.staff)
        refund_b = request_refund(self.order, lines=[(self.line_b, 1)], reason_code='OTHER', note='', requested_by=self.staff)
        Refund.objects.filter(pk=refund_a.pk).update(status=Refund.PROCESSING)
        with self.assertRaises(ValidationError):
            approve_refund(refund_b, approved_by=self.staff, gateway=self.gateway)

    def test_another_refund_on_the_same_line_first_makes_this_one_refused(self):
        refund = request_refund(self.order, lines=[(self.line_b, 1)], reason_code='OTHER', note='', requested_by=self.staff)
        OrderItem.objects.filter(pk=self.line_b.pk).update(refunded_quantity=1)
        with self.assertRaises(ValidationError):
            approve_refund(refund, approved_by=self.staff, gateway=self.gateway)
        self.assertEqual(Refund.objects.get(pk=refund.pk).status, Refund.PENDING_APPROVAL)


class ResumableRefundTests(PaidOrderBase):
    def setUp(self):
        super().setUp()
        self._pay()

    def test_failure_after_a_reversal_leaves_the_refund_processing_with_progress(self):
        refund = request_refund(self.order, lines=[(self.line_a, 1), (self.line_b, 1)],
                                reason_code='OTHER', note='', requested_by=self.staff)
        self.gateway.fail_after = {'create_refund': 0}  # the plain refund call fails; reversals succeed
        with self.assertRaises(ValidationError):
            approve_refund(refund, approved_by=self.staff, gateway=self.gateway)
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.PROCESSING)
        self.assertTrue(refund.last_error)
        self.assertEqual(len(refund.progress), 2)  # both reversals recorded
        self.assertFalse(refund.ledger_posted)

    def test_resume_completes_without_repeating_a_reversal(self):
        refund = request_refund(self.order, lines=[(self.line_a, 1), (self.line_b, 1)],
                                reason_code='OTHER', note='', requested_by=self.staff)
        self.gateway.fail_after = {'create_refund': 0}
        with self.assertRaises(ValidationError):
            approve_refund(refund, approved_by=self.staff, gateway=self.gateway)
        self.gateway.fail_after = {}
        resume_refund(refund, gateway=self.gateway, actor=self.staff)
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.PROCESSED)
        self.assertTrue(refund.ledger_posted)
        self.assertEqual(len([c for c in self.gateway.calls if c[0] == 'create_reversal']), 2)
        assert_order_invariant(self.order)

    def test_resuming_a_finished_refund_is_refused_and_posts_nothing(self):
        refund = request_refund(self.order, lines=[(self.line_b, 1)], reason_code='OTHER', note='', requested_by=self.staff)
        approve_refund(refund, approved_by=self.staff, gateway=self.gateway)
        postings = LedgerPosting.objects.count()
        with self.assertRaises(ValidationError):
            resume_refund(Refund.objects.get(pk=refund.pk), gateway=self.gateway)
        self.assertEqual(LedgerPosting.objects.count(), postings)

    def test_failure_before_any_call_succeeds_marks_the_refund_failed(self):
        refund = request_refund(self.order, lines=[(self.line_b, 1)], reason_code='OTHER', note='', requested_by=self.staff)
        self.gateway.fail_after = {'create_reversal': 0}
        with self.assertRaises(ValidationError):
            approve_refund(refund, approved_by=self.staff, gateway=self.gateway)
        self.assertEqual(Refund.objects.get(pk=refund.pk).status, Refund.FAILED)

    def test_lookup_before_create_finds_a_reversal_made_before_a_crash(self):
        refund = request_refund(self.order, lines=[(self.line_b, 1)], reason_code='OTHER', note='', requested_by=self.staff)
        transfer = Transfer.objects.get(seller_order=self.b)
        ensure_transfer_ids(self.order, gateway=self.gateway)
        self.gateway.create_reversal(transfer.razorpay_transfer_id, 285000, note=f'{refund.pk}:{self.b.pk}')
        approve_refund(refund, approved_by=self.staff, gateway=self.gateway)
        self.assertEqual(len([c for c in self.gateway.calls if c[0] == 'create_reversal']), 1)

    def test_refund_is_found_by_our_note_when_its_id_was_not_saved(self):
        refund = request_refund(self.order, lines=[(self.line_b, 1)], reason_code='OTHER', note='', requested_by=self.staff)
        self.gateway.create_refund(Payment.objects.get().razorpay_payment_id, 285000, note=str(refund.pk))
        approve_refund(refund, approved_by=self.staff, gateway=self.gateway)
        self.assertEqual(len([c for c in self.gateway.calls if c[0] == 'create_refund']), 1)


class LateAndUnallocatedRefundTests(PaidOrderBase):
    def test_approving_an_unallocated_refund_is_a_plain_refund_that_nets_to_zero(self):
        self._start()
        Order.objects.filter(pk=self.order.pk).update(status=Order.EXPIRED)
        self._webhook('payment.captured', self._capture_payload())
        refund = Refund.objects.get()
        approve_refund(refund, approved_by=self.staff, gateway=self.gateway)
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.PROCESSED)
        self.assertEqual(len([c for c in self.gateway.calls if c[0] == 'create_refund']), 1)
        self.assertEqual(ledger.account_balance('CUSTOMER', order=self.order), 0)

    def test_unallocated_refund_without_lines_needs_a_person_for_a_split_order(self):
        self._pay()
        status, _ = self._webhook('payment.captured', self._capture_payload())
        refund = Refund.objects.get(unallocated=True)
        self.assertEqual(refund.lines.count(), 0)
        self.assertEqual(status, 200)


class GatewaySafetyTests(TestCase):
    def test_live_key_is_refused_by_default(self):
        with mock.patch.dict('os.environ', {}, clear=False):
            with self.assertRaises(LiveKeyRefused):
                RazorpayGateway(key_id='rzp_live_abc', key_secret='s', session=mock.Mock())

    def test_live_key_is_allowed_only_with_the_explicit_flag(self):
        with mock.patch.dict('os.environ', {'ALLOW_LIVE_PAYMENTS': 'true'}):
            RazorpayGateway(key_id='rzp_live_abc', key_secret='s', session=mock.Mock())

    def test_transport_error_does_not_leak_details(self):
        import requests
        session = mock.Mock()
        session.request.side_effect = requests.ConnectionError('https://api.razorpay.com with rzp_test_abc')
        gw = RazorpayGateway(key_id='rzp_test_abc', key_secret='SUPERSECRET-123', session=session)
        with self.assertRaises(GatewayError) as ctx:
            gw.release_transfer('trf_1')
        self.assertNotIn('rzp_test_abc', str(ctx.exception))
        self.assertNotIn('SUPERSECRET', str(ctx.exception))

    def test_hmac_verification_uses_the_raw_body(self):
        import hashlib
        import hmac as hm
        body = b'{"event":"payment.captured"}'
        good = hm.new(b'whsec', body, hashlib.sha256).hexdigest()
        self.assertTrue(verify_webhook_signature('whsec', body, good))
        self.assertFalse(verify_webhook_signature('whsec', body + b' ', good))
        self.assertFalse(verify_webhook_signature('whsec', body, ''))
        self.assertFalse(verify_webhook_signature('', body, good))

    def test_linked_account_keeps_only_ids_and_a_mask(self):
        seller = make_sellable_seller('account-mask@example.com', payout=False)
        admin = master('mask-master@example.com')
        gateway = FakeGateway()
        details = dict(email='x@example.com', phone=PHONE, legal_name='Our SHG', business_type='individual',
                       category='food', subcategory='pickles', address={'city': 'Jhansi'}, pan='ABCDE1234F',
                       gst=None, brand_name='Pickles',
                       settlement_accounts=[{'beneficiary_name': 'Asha', 'account_number': '123456789012'}])
        account = master_create_payout_account(seller, actor=admin, gateway=gateway, details=details)
        self.assertEqual(account.account_last4, '9012')
        dump = json.dumps({'a': account.account_last4, 'b': account.beneficiary_name,
                           'c': list(AuditLog.objects.filter(action='PAYOUT_ACCOUNT_CREATED').values_list('after', flat=True))},
                          default=str)
        self.assertNotIn('123456789012', dump)

    def test_seller_creates_only_their_own_account(self):
        seller = make_sellable_seller('own-account@example.com', payout=False)
        other = make_user('someone-else@example.com')
        details = dict(email='x@example.com', phone=PHONE, legal_name='x', business_type='individual',
                       category='food', subcategory='pickles', address={}, pan='ABCDE1234F', gst=None,
                       brand_name='x', settlement_accounts=[{'account_number': '1234'}])
        with self.assertRaises(PermissionDenied):
            seller_request_payout_account(seller, actor=other, gateway=FakeGateway(), details=details)
        account = seller_request_payout_account(seller, actor=seller.user, gateway=FakeGateway(), details=details)
        self.assertEqual(account.activation_status, SellerPayoutAccount.REQUESTED)

    def test_retry_after_an_unknown_outcome_refuses_rather_than_duplicating(self):
        seller = make_sellable_seller('unknown-outcome@example.com', payout=False)
        admin = master('unknown-master@example.com')
        details = dict(email='x@example.com', phone=PHONE, legal_name='x', business_type='individual',
                       category='food', subcategory='pickles', address={}, pan='ABCDE1234F', gst=None,
                       brand_name='x', settlement_accounts=[{'account_number': '1234'}])
        gateway = FakeGateway()
        gateway.fail_after = {'create_linked_account': 0}
        with self.assertRaises(ValidationError):
            master_create_payout_account(seller, actor=admin, gateway=gateway, details=details)
        with self.assertRaises(ValidationError):
            master_create_payout_account(seller, actor=admin, gateway=FakeGateway(), details=details)


class ScheduledCommandTests(PaidOrderBase):
    def test_expire_unpaid_orders_returns_stock(self):
        from seller.models import Stock
        self._start()
        Order.objects.filter(pk=self.order.pk).update(expires_at=NOW - datetime.timedelta(minutes=1))
        call_command('expire_unpaid_orders', stdout=mock.Mock())
        self.assertEqual(Order.objects.get(pk=self.order.pk).status, Order.EXPIRED)
        self.assertEqual(Stock.objects.get(variant=self.line_a.variant).quantity_reserved, 0)

    def test_resume_processing_refunds_command(self):
        self._pay()
        refund = request_refund(self.order, lines=[(self.line_b, 1)], reason_code='OTHER', note='', requested_by=self.staff)
        self.gateway.fail_after = {'create_refund': 0}
        with self.assertRaises(ValidationError):
            approve_refund(refund, approved_by=self.staff, gateway=self.gateway)
        self.gateway.fail_after = {}
        with mock.patch('payments.management.commands.resume_processing_refunds.RazorpayGateway', return_value=self.gateway):
            call_command('resume_processing_refunds', stdout=mock.Mock())
        self.assertEqual(Refund.objects.get(pk=refund.pk).status, Refund.PROCESSED)

    def test_attach_transfer_ids_command(self):
        self._pay()
        Transfer.objects.update(razorpay_transfer_id=None)
        with mock.patch('payments.management.commands.attach_transfer_ids.RazorpayGateway', return_value=self.gateway):
            call_command('attach_transfer_ids', stdout=mock.Mock())
        self.assertFalse(Transfer.objects.filter(razorpay_transfer_id__isnull=True).exists())


class WebhookRouteTests(HostTestCase):
    def test_route_accepts_post_only_and_verifies_signature_without_api_keys(self):
        with mock.patch.dict('os.environ', {'RAZORPAY_WEBHOOK_SECRET': SECRET, 'RAZORPAY_KEY_ID': ''}):
            get = self.client.get('/webhooks/razorpay/', HTTP_HOST=host_header('payments'))
            self.assertEqual(get.status_code, 405)
            bad = self.client.post('/webhooks/razorpay/', data=b'{}', content_type='application/json',
                                   HTTP_HOST=host_header('payments'), HTTP_X_RAZORPAY_SIGNATURE='nope')
            self.assertEqual(bad.status_code, 400)
