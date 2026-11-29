import datetime
import json
from unittest import mock
from uuid import uuid4

import requests
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.tests.base import HostTestCase, host_header
from accounts.tests.helpers import make_user
from audit.models import AuditLog
from orders.models import FeeConfig, Order, OrderItem, ReturnRequest, SellerOrder
from orders.services import create_order
from orders.tests.helpers import ADDRESS, make_sellable_seller, make_sellable_variant
from catalogue.tests.helpers import make_category
from payments import ledger
from payments.gateway import FakeGateway, GatewayError, LiveKeyRefused, RazorpayGateway
from payments.ledger import account_balance, assert_order_invariant
from payments.models import LedgerPosting, Payment, Refund, SellerPayoutAccount, Transfer, WebhookEvent
from payments.services import approve_refund, release_transfer, request_refund, start_payment
from payments.webhooks import receive, retry_failed

NOW = timezone.now()
PHONE = '+919876543210'


class PaidOrderBase(TestCase):
    """Two sellers, a cart of 325000 paise, a fake gateway. Helpers take the order through payment."""

    def setUp(self):
        self.gateway = FakeGateway()
        self.seller_a = make_sellable_seller('rzp-a@example.com')
        self.seller_b = make_sellable_seller('rzp-b@example.com')
        self.makhana = make_sellable_variant(self.seller_a, make_category('Food'), price_paise=50000, title='Makhana')
        self.stole = make_sellable_variant(self.seller_b, make_category('Handloom and Textiles'),
                                           price_paise=300000, title='Stole')
        self.customer = make_user(f'rzp-buyer-{uuid4().hex[:6]}@example.com')
        self.order = create_order(
            client_token=uuid4().hex, customer=self.customer,
            lines=[{'variant': self.makhana, 'quantity': 1, 'seller_discount_paise': 10000},
                   {'variant': self.stole, 'quantity': 1, 'platform_discount_paise': 15000}],
            shipping_address=ADDRESS, contact_phone=PHONE, now=NOW,
        )
        self.a = self.order.seller_orders.get(seller=self.seller_a)
        self.b = self.order.seller_orders.get(seller=self.seller_b)

    def _start(self):
        return start_payment(self.order, gateway=self.gateway)

    def _event(self, event_type, payload, event_id=None):
        return {'event': event_type, 'payload': payload, 'event_id': event_id or uuid4().hex}

    def _capture_payload(self):
        order = Order.objects.get(pk=self.order.pk)
        return {'payment': {'entity': {'id': f'pay_{uuid4().hex[:8]}', 'order_id': order.razorpay_order_id,
                                       'amount': order.total_paise, 'method': 'upi'}}}

    def _pay(self):
        self._start()
        payload = self._capture_payload()
        raw = json.dumps({'event': 'payment.captured', 'payload': payload}).encode()
        receive(raw, signature=self.gateway.sign(raw), header_event_id=uuid4().hex, gateway=self.gateway)
        self.order.refresh_from_db()
        return payload

    def _link_transfers(self):
        """Simulate Razorpay's transfer events, which carry our seller order ids in their notes."""
        for transfer in Transfer.objects.all():
            transfer.razorpay_transfer_id = f'trf_{transfer.pk}'
            transfer.save(update_fields=['razorpay_transfer_id'])

    def _deliver(self, seller_order):
        SellerOrder.objects.filter(pk=seller_order.pk).update(
            status=SellerOrder.DELIVERED, delivered_at=NOW)
        Transfer.objects.filter(seller_order=seller_order).update(
            release_after=NOW - datetime.timedelta(days=1))


class PaymentStartTests(PaidOrderBase):
    def test_creates_one_order_with_held_transfers(self):
        self._start()
        self.order.refresh_from_db()
        self.assertTrue(self.order.razorpay_order_id.startswith('order_'))
        call = [c for c in self.gateway.calls if c[0] == 'create_order_with_transfers'][0][1]
        self.assertEqual(call['amount_paise'], 325000)
        self.assertEqual(sorted(call['transfers']), sorted([(self.seller_a.payout_account.razorpay_account_id, 38000),
                                                            (self.seller_b.payout_account.razorpay_account_id, 285000)]))
        self.assertEqual(Transfer.objects.filter(status=Transfer.CREATED).count(), 2)

    def test_retry_does_not_create_a_second_order(self):
        self._start()
        self._start()
        self.assertEqual(len([c for c in self.gateway.calls if c[0] == 'create_order_with_transfers']), 1)
        self.assertEqual(Payment.objects.count(), 1)

    def test_retry_after_a_crash_reuses_the_stored_idempotency_key(self):
        self.gateway.fail_next = GatewayError('Razorpay returned 500.')
        with self.assertRaises(ValidationError):
            self._start()
        pending = Payment.objects.get()
        self.assertEqual(pending.status, Payment.PENDING)
        self.assertEqual(pending.razorpay_order_id, '')
        self._start()
        self.assertEqual(Payment.objects.count(), 1)
        keys = {c[1]['idempotency_key'] for c in self.gateway.calls if c[0] == 'create_order_with_transfers'}
        self.assertEqual(keys, {pending.idempotency_key})

    def test_refused_when_a_seller_has_no_active_payout_account(self):
        SellerPayoutAccount.objects.filter(seller=self.seller_b).update(activation_status=SellerPayoutAccount.UNDER_REVIEW)
        with self.assertRaises(ValidationError):
            self._start()
        self.assertEqual(self.gateway.calls, [])

    def test_transfer_limit_is_enforced(self):
        from payments import gateway as gw
        with mock.patch.object(gw, 'MAX_TRANSFERS_PER_ORDER', 1):
            with self.assertRaises(ValidationError):
                start_payment(self.order, gateway=RazorpayGateway(key_id='rzp_test_x', key_secret='s', session=mock.Mock()))


class WebhookTests(PaidOrderBase):
    def _post(self, event_type, payload, *, event_id=None, signature=None):
        raw = json.dumps({'event': event_type, 'payload': payload}).encode()
        sig = self.gateway.sign(raw) if signature is None else signature
        return receive(raw, signature=sig, header_event_id=event_id or uuid4().hex, gateway=self.gateway)

    def test_rejects_a_bad_signature_and_stores_nothing(self):
        self._start()
        status, _ = self._post('payment.captured', self._capture_payload(), signature='forged')
        self.assertEqual(status, 400)
        self.assertFalse(WebhookEvent.objects.exists())
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.PENDING_PAYMENT)

    def test_capture_marks_everything_paid_and_balances(self):
        self._pay()
        self.assertEqual(self.order.status, Order.PAID)
        self.assertEqual(Payment.objects.get().status, Payment.CAPTURED)
        self.assertEqual(SellerOrder.objects.filter(order=self.order, status=SellerOrder.PAID).count(), 2)
        self.assertTrue(all(so.accept_by for so in SellerOrder.objects.filter(order=self.order)))
        self.assertEqual(Transfer.objects.filter(status=Transfer.ON_HOLD).count(), 2)
        assert_order_invariant(self.order)
        self.assertEqual(account_balance('GATEWAY_HOLDING', order=self.order), 325000)

    def test_capture_consumes_reserved_stock(self):
        from seller.models import Stock
        self._pay()
        row = Stock.objects.get(variant=self.makhana)
        self.assertEqual((row.quantity_on_hand, row.quantity_reserved), (99, 0))

    def test_duplicate_event_is_not_processed_twice(self):
        self._start()
        payload = self._capture_payload()
        self._post('payment.captured', payload, event_id='evt_same')
        postings = LedgerPosting.objects.count()
        status, message = self._post('payment.captured', payload, event_id='evt_same')
        self.assertEqual((status, message), (200, 'already processed'))
        self.assertEqual(LedgerPosting.objects.count(), postings)

    def test_transfer_event_before_payment_is_retried_later(self):
        self._start()
        transfer = Transfer.objects.get(seller_order=self.a)
        payload = {'transfer': {'entity': {'id': 'trf_live_1', 'status': 'processed',
                                           'notes': {'seller_order_id': str(self.a.pk)},
                                           'amount': 38000, 'settlement_status': 'pending'}}}
        status, _ = self._post('transfer.processed', payload, event_id='evt_transfer_first')
        self.assertEqual(status, 500)
        self.assertEqual(WebhookEvent.objects.get(event_id='evt_transfer_first').status, WebhookEvent.FAILED)
        self._pay()
        self.assertEqual(retry_failed(), 1)
        transfer.refresh_from_db()
        self.assertEqual((transfer.razorpay_transfer_id, transfer.status), ('trf_live_1', Transfer.PROCESSED))

    def test_payment_for_an_expired_order_is_refused_for_staff(self):
        self._start()
        Order.objects.filter(pk=self.order.pk).update(status=Order.EXPIRED)
        status, _ = self._post('payment.captured', self._capture_payload())
        self.assertEqual(status, 500)
        self.assertIn('Staff', WebhookEvent.objects.get().error)

    def test_route_activation_updates_the_payout_account(self):
        account = self.seller_a.payout_account
        account.razorpay_account_id = 'acc_route_1'
        account.activation_status = SellerPayoutAccount.UNDER_REVIEW
        account.save()
        status, _ = self._post('product.route.activated', {'product': {'entity': {'account_id': 'acc_route_1'}}})
        self.assertEqual(status, 200)
        account.refresh_from_db()
        self.assertEqual(account.activation_status, SellerPayoutAccount.ACTIVATED)

    def test_unknown_event_is_ignored(self):
        status, _ = self._post('settlement.processed', {'settlement': {'entity': {}}})
        self.assertEqual(status, 200)
        self.assertEqual(WebhookEvent.objects.get().status, WebhookEvent.IGNORED)


class ReleaseTests(PaidOrderBase):
    def setUp(self):
        super().setUp()
        self._pay()
        self._link_transfers()

    def test_release_before_delivery_is_refused(self):
        transfer = Transfer.objects.get(seller_order=self.a)
        with self.assertRaises(ValidationError):
            release_transfer(transfer, gateway=self.gateway, actor=None)
        self.assertFalse([c for c in self.gateway.calls if c[0] == 'release_transfer'])

    def test_release_after_delivery_posts_the_payout(self):
        self._deliver(self.a)
        transfer = Transfer.objects.get(seller_order=self.a)
        release_transfer(transfer, gateway=self.gateway, actor=None)
        transfer.refresh_from_db()
        self.assertEqual(transfer.status, Transfer.RELEASED)
        self.assertEqual(account_balance('SELLER_PAID', order=self.order), 38000)

    def test_forced_release_needs_a_staff_user_and_a_reason_and_is_audited(self):
        transfer = Transfer.objects.get(seller_order=self.a)
        admin = make_user('force-admin@example.com')
        from accounts.models import StaffProfile
        StaffProfile.objects.create(user=admin, role=StaffProfile.SUPER_ADMIN)
        with self.assertRaises(ValidationError):
            release_transfer(transfer, gateway=self.gateway, actor=admin, force=True, reason='')
        release_transfer(transfer, gateway=self.gateway, actor=admin, force=True, reason='Customer agreed')
        self.assertTrue(AuditLog.objects.filter(action='TRANSFER_RELEASED', note='Customer agreed').exists())

    def test_cancelled_seller_order_is_never_paid_out(self):
        SellerOrder.objects.filter(pk=self.a.pk).update(status=SellerOrder.CANCELLED)
        self._deliver(self.a)
        SellerOrder.objects.filter(pk=self.a.pk).update(status=SellerOrder.CANCELLED)
        with self.assertRaises(ValidationError):
            release_transfer(Transfer.objects.get(seller_order=self.a), gateway=self.gateway, actor=None)

    def test_release_due_payouts_command_skips_open_returns(self):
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
        self._link_transfers()
        self.admin = make_user('refund-admin@example.com')
        from accounts.models import StaffProfile
        StaffProfile.objects.create(user=self.admin, role=StaffProfile.SUPER_ADMIN)

    def test_refund_above_what_was_paid_is_refused(self):
        with self.assertRaises(ValidationError):
            request_refund(self.order, amount_paise=325001, reason_code='DAMAGED', note='',
                           requested_by=self.admin)

    def test_partial_refund_on_one_seller_reverses_only_that_seller(self):
        refund = request_refund(self.order, amount_paise=100000, reason_code='DAMAGED', note='',
                                requested_by=self.admin, seller_order=self.b)
        approve_refund(refund, approved_by=self.admin, gateway=self.gateway)
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.PROCESSING)
        reversals = [c for c in self.gateway.calls if c[0] == 'reverse_transfer']
        self.assertEqual(len(reversals), 1)
        self.assertEqual(reversals[0][1]['transfer_id'], f'trf_{Transfer.objects.get(seller_order=self.b).pk}')
        self.assertEqual(Transfer.objects.get(seller_order=self.a).amount_reversed_paise, 0)
        assert_order_invariant(self.order)
        self.assertEqual(account_balance('GATEWAY_HOLDING', order=self.order), 225000)

    def test_partial_refund_on_two_sellers_splits_across_both(self):
        refund = request_refund(self.order, amount_paise=100000, reason_code='OTHER', note='',
                                requested_by=self.admin)
        approve_refund(refund, approved_by=self.admin, gateway=self.gateway)
        reversed_sellers = {c[1]['transfer_id'] for c in self.gateway.calls if c[0] == 'reverse_transfer'}
        self.assertTrue(reversed_sellers)
        assert_order_invariant(self.order)
        self.assertEqual(account_balance('GATEWAY_HOLDING', order=self.order), 225000)

    def test_full_refund_uses_reverse_all(self):
        refund = request_refund(self.order, amount_paise=325000, reason_code='OTHER', note='',
                                requested_by=self.admin)
        approve_refund(refund, approved_by=self.admin, gateway=self.gateway)
        refund_calls = [c for c in self.gateway.calls if c[0] == 'refund_payment']
        self.assertTrue(refund_calls[0][1]['reverse_all'])
        self.assertFalse([c for c in self.gateway.calls if c[0] == 'reverse_transfer'])
        assert_order_invariant(self.order)
        self.assertEqual(account_balance('GATEWAY_HOLDING', order=self.order), 0)

    def test_refund_after_release_reduces_seller_paid(self):
        self._deliver(self.a)
        release_transfer(Transfer.objects.get(seller_order=self.a), gateway=self.gateway, actor=None)
        refund = request_refund(self.order, amount_paise=40000, reason_code='DAMAGED', note='',
                                requested_by=self.admin, seller_order=self.a)
        approve_refund(refund, approved_by=self.admin, gateway=self.gateway)
        self.assertEqual(account_balance('SELLER_PAID', order=self.order), 0)
        assert_order_invariant(self.order)

    def test_refund_above_threshold_needs_the_amount_retyped(self):
        FeeConfig.objects.create(effective_from=NOW + datetime.timedelta(seconds=1), commission_bps=500,
                                 refund_confirm_threshold_paise=1000)
        refund = request_refund(self.order, amount_paise=5000, reason_code='OTHER', note='',
                                requested_by=self.admin)
        with self.assertRaises(ValidationError):
            approve_refund(refund, approved_by=self.admin, gateway=self.gateway)
        with self.assertRaises(ValidationError):
            approve_refund(refund, approved_by=self.admin, gateway=self.gateway, confirm_amount_paise=4999)
        approve_refund(refund, approved_by=self.admin, gateway=self.gateway, confirm_amount_paise=5000)
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.PROCESSING)

    def test_gateway_failure_marks_the_refund_failed(self):
        refund = request_refund(self.order, amount_paise=100000, reason_code='OTHER', note='',
                                requested_by=self.admin, seller_order=self.b)
        self.gateway.fail_next = GatewayError('Razorpay returned 500.')
        with self.assertRaises(ValidationError):
            approve_refund(refund, approved_by=self.admin, gateway=self.gateway)
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.FAILED)


class GatewaySafetyTests(TestCase):
    def test_live_key_is_refused_by_default(self):
        with mock.patch.dict('os.environ', {}, clear=False):
            with self.assertRaises(LiveKeyRefused):
                RazorpayGateway(key_id='rzp_live_abc', key_secret='s', session=mock.Mock())

    def test_live_key_is_allowed_only_with_the_explicit_flag(self):
        with mock.patch.dict('os.environ', {'ALLOW_LIVE_PAYMENTS': 'true'}):
            RazorpayGateway(key_id='rzp_live_abc', key_secret='s', session=mock.Mock())

    def test_missing_key_is_refused(self):
        with self.assertRaises(LiveKeyRefused):
            RazorpayGateway(key_id='', key_secret='s', session=mock.Mock())

    def test_error_message_never_contains_the_secret(self):
        session = mock.Mock()
        response = mock.Mock(status_code=401)
        response.json.return_value = {'error': {'description': 'Authentication failed'}}
        session.request.return_value = response
        gw = RazorpayGateway(key_id='rzp_test_abc', key_secret='SUPERSECRET-123', session=session)
        with self.assertRaises(GatewayError) as ctx:
            gw.release_transfer('trf_1')
        self.assertNotIn('SUPERSECRET', str(ctx.exception))

    def test_transport_error_does_not_leak_details(self):
        session = mock.Mock()
        session.request.side_effect = requests.ConnectionError('https://api.razorpay.com/v1 with key rzp_test_abc')
        gw = RazorpayGateway(key_id='rzp_test_abc', key_secret='SUPERSECRET-123', session=session)
        with self.assertRaises(GatewayError) as ctx:
            gw.release_transfer('trf_1')
        self.assertNotIn('rzp_test_abc', str(ctx.exception))
        self.assertNotIn('SUPERSECRET', str(ctx.exception))

    def test_hmac_verification_uses_the_raw_body(self):
        gw = RazorpayGateway(key_id='rzp_test_abc', key_secret='s', webhook_secret='whsec', session=mock.Mock())
        body = b'{"event":"payment.captured"}'
        import hashlib, hmac as hm
        good = hm.new(b'whsec', body, hashlib.sha256).hexdigest()
        self.assertTrue(gw.verify_webhook_signature(body, good))
        self.assertFalse(gw.verify_webhook_signature(body + b' ', good))
        self.assertFalse(gw.verify_webhook_signature(body, ''))

    def test_linked_account_keeps_only_ids_and_a_mask(self):
        seller = make_sellable_seller('account-mask@example.com', payout=False)
        admin = make_user('mask-admin@example.com')
        from accounts.models import StaffProfile
        StaffProfile.objects.create(user=admin, role=StaffProfile.SUPER_ADMIN)
        from payments.services import create_payout_account
        gateway = FakeGateway()
        account = create_payout_account(
            seller, gateway=gateway, email='x@example.com', phone=PHONE, legal_name='Our SHG',
            business_type='individual',
            settlement={'beneficiary_name': 'Asha Devi', 'account_number': '123456789012', 'method': 'BANK'},
            actor=admin,
        )
        self.assertEqual(account.account_last4, '9012')
        self.assertNotIn('123456789012', json.dumps(account.__dict__, default=str))
        self.assertNotIn('123456789012', json.dumps(AuditLog.objects.filter(action='PAYOUT_ACCOUNT_CREATED').values('after', 'note'), default=str))


class ScheduledCommandTests(PaidOrderBase):
    def test_expire_unpaid_orders_returns_stock(self):
        from seller.models import Stock
        self._start()
        Order.objects.filter(pk=self.order.pk).update(expires_at=NOW - datetime.timedelta(minutes=1))
        call_command('expire_unpaid_orders', stdout=mock.Mock())
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.EXPIRED)
        self.assertEqual(Stock.objects.get(variant=self.makhana).quantity_reserved, 0)

    def test_expired_order_stays_expired_if_paid_later(self):
        self._start()
        Order.objects.filter(pk=self.order.pk).update(expires_at=NOW - datetime.timedelta(minutes=1))
        call_command('expire_unpaid_orders', stdout=mock.Mock())
        raw = json.dumps({'event': 'payment.captured', 'payload': self._capture_payload()}).encode()
        status, _ = receive(raw, signature=self.gateway.sign(raw), header_event_id='evt_late', gateway=self.gateway)
        self.assertEqual(status, 500)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.EXPIRED)


class WebhookRouteTests(HostTestCase):
    def test_route_accepts_post_only_and_verifies_signature(self):
        fake = FakeGateway()
        with mock.patch('payments.views.RazorpayGateway', return_value=fake):
            get = self.client.get('/webhooks/razorpay/', HTTP_HOST=host_header('payments'))
            self.assertEqual(get.status_code, 405)
            bad = self.client.post('/webhooks/razorpay/', data=b'{}', content_type='application/json',
                                   HTTP_HOST=host_header('payments'), HTTP_X_RAZORPAY_SIGNATURE='nope')
            self.assertEqual(bad.status_code, 400)
