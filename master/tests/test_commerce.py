"""Stage 4: the master Orders, Payments, Refunds, Returns, Needs attention, Ledger and Webhooks screens."""
import datetime
from unittest import mock

from django.test import override_settings
from django.utils import timezone

from accounts.models import CustomerProfile, StaffProfile, User
from accounts.tests.base import HostTestCase, host_header, _HOST_ROOT
from accounts.tests.helpers import make_user, sign_in_master
from audit.models import AuditLog
from master import commerce_views
from master import urls as master_urls
from orders.fulfilment import cancel_seller_order
from orders.models import FeeConfig, ReturnRequest, SellerOrder
from orders.returns import approve_return, start_check
from orders.tests.test_returns import NOW, ReturnBase
from payments import services as payment_services
from payments.models import LedgerPosting, Refund, Transfer, WebhookEvent


@override_settings(ALLOWED_HOSTS=['localhost', '127.0.0.1', _HOST_ROOT, f'.{_HOST_ROOT}'])
class CommerceBase(ReturnBase):
    """A paid, delivered two-seller order, the fake gateway, and a signed-in master."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch('master.commerce.get_gateway', return_value=self.gateway)
        patcher.start()
        self.addCleanup(patcher.stop)
        sign_in_master(self.client, self.staff)

    def get(self, path, data=None):
        return self.client.get(path, data or {}, HTTP_HOST=host_header('master'))

    def post(self, path, data=None, follow=True):
        return self.client.post(path, data or {}, HTTP_HOST=host_header('master'), follow=follow)

    def messages_of(self, response):
        return [str(m) for m in response.context['messages']]

    def lower_threshold(self, paise=1000):
        FeeConfig.objects.create(effective_from=timezone.now() - datetime.timedelta(seconds=1), commission_bps=500,
                                 payout_hold_days=8, return_window_days=7, refund_confirm_threshold_paise=paise)

    def pending_refund(self, item=None, quantity=1):
        item = item or self.line_b
        return payment_services.request_refund(self.order, lines=[(item, quantity)], reason_code='OTHER',
                                               note='Needs a decision', requested_by=self.staff)


# --- access ----------------------------------------------------------------------------------------------

class AccessTests(CommerceBase):
    """Every Stage 4 URL: anonymous, seller, customer and every staff role short of a real master are blocked,
    and a blocked POST changes nothing."""

    def setUp(self):
        super().setUp()
        self.refund = self.pending_refund()
        self.rr = self._open()
        self.transfer = Transfer.objects.get(seller_order=self.b)
        self.event = WebhookEvent.objects.create(event_id='access-1', event_type='x', payload={},
                                                 status=WebhookEvent.FAILED)
        self.payment = self.order.payments.get()
        self.urls = {
            'orders_list': ('GET', '/orders/'),
            'order_detail': ('GET', f'/orders/{self.order.pk}/'),
            'payments_list': ('GET', '/payments/'),
            'payment_detail': ('GET', f'/payments/{self.payment.pk}/'),
            'refunds_list': ('GET', '/refunds/'),
            'refund_detail': ('GET', f'/refunds/{self.refund.pk}/'),
            'refund_approve': ('POST', f'/refunds/{self.refund.pk}/approve/'),
            'refund_resume': ('POST', f'/refunds/{self.refund.pk}/resume/'),
            'transfer_release': ('POST', f'/transfers/{self.transfer.pk}/release/'),
            'returns_list': ('GET', '/returns/'),
            'return_detail': ('GET', f'/returns/{self.rr.pk}/'),
            'return_check': ('POST', f'/returns/{self.rr.pk}/check/'),
            'return_approve': ('POST', f'/returns/{self.rr.pk}/approve/'),
            'return_reject': ('POST', f'/returns/{self.rr.pk}/reject/'),
            'return_complete': ('POST', f'/returns/{self.rr.pk}/refund/'),
            'attention': ('GET', '/attention/'),
            'cancel_resume': ('POST', f'/attention/cancels/{self.a.pk}/resume/'),
            'ledger_list': ('GET', '/ledger/'),
            'ledger_order': ('GET', f'/ledger/{self.order.pk}/'),
            'webhooks_list': ('GET', '/webhooks/'),
            'webhook_detail': ('GET', f'/webhooks/{self.event.pk}/'),
            'webhook_retry': ('POST', f'/webhooks/{self.event.pk}/retry/'),
        }

    def test_every_stage_4_url_is_in_the_matrix(self):
        names = {p.name for p in master_urls.urlpatterns if getattr(p, 'callback', None)
                 and p.callback.__module__ == commerce_views.__name__}
        self.assertEqual(names, set(self.urls), 'a Stage 4 URL is missing from the access matrix')

    def _visitors(self):
        seller = self.seller_a.user
        customer = self.customer
        CustomerProfile.objects.get_or_create(user=customer)
        roles = {}
        for role in (StaffProfile.SUPPORT_AGENT, StaffProfile.SUPPORT_MANAGER, StaffProfile.ADMIN):
            user = make_user(f'{role.lower()}@example.com')
            StaffProfile.objects.create(user=user, role=role)
            roles[role] = user
        not_superuser = make_user('super-not-su@example.com')
        StaffProfile.objects.create(user=not_superuser, role=StaffProfile.SUPER_ADMIN)
        su_admin = User.objects.create_superuser(email='su-admin@example.com', password='pw12345!')
        StaffProfile.objects.create(user=su_admin, role=StaffProfile.ADMIN)
        return {'seller': seller, 'customer': customer, 'agent': roles[StaffProfile.SUPPORT_AGENT],
                'manager': roles[StaffProfile.SUPPORT_MANAGER], 'admin': roles[StaffProfile.ADMIN],
                'super-role-not-superuser': not_superuser, 'superuser-with-admin-role': su_admin}

    def _blocked(self, response):
        return response.status_code == 403 or (response.status_code == 302 and '/login/' in response.url)

    def _state(self):
        return (Refund.objects.get(pk=self.refund.pk).status, ReturnRequest.objects.get(pk=self.rr.pk).status,
                Transfer.objects.get(pk=self.transfer.pk).status, WebhookEvent.objects.get(pk=self.event.pk).status,
                AuditLog.objects.count(), Refund.objects.count())

    def _check(self, label):
        before = self._state()
        for name, (method, path) in self.urls.items():
            with self.subTest(visitor=label, url=name):
                response = (self.client.get if method == 'GET' else self.client.post)(
                    path, HTTP_HOST=host_header('master'))
                self.assertTrue(self._blocked(response), f'{label} reached {name}: {response.status_code}')
        self.assertEqual(self._state(), before, f'{label} changed something')

    def test_anonymous_is_blocked_everywhere(self):
        self.client.logout()
        self._check('anonymous')

    def test_everyone_who_is_not_the_master_is_blocked_everywhere(self):
        for label, user in self._visitors().items():
            self.client.logout()
            self.client.force_login(user)
            self._check(label)

    def test_a_master_user_without_the_password_login_session_is_blocked(self):
        self.client.logout()
        self.client.force_login(self.staff)   # signed in some other way: no master session key
        self._check('master-without-password-session')

    def test_the_master_reaches_every_get_screen(self):
        for name, (method, path) in self.urls.items():
            if method == 'GET':
                with self.subTest(url=name):
                    self.assertEqual(self.get(path).status_code, 200)


# --- orders and payments ---------------------------------------------------------------------------------

class OrderAndPaymentScreenTests(CommerceBase):
    def test_orders_list_filters_by_status(self):
        self.assertContains(self.get('/orders/'), self.order.number)
        self.assertNotContains(self.get('/orders/', {'status': 'CANCELLED'}), self.order.number)

    def test_order_detail_shows_both_statuses_the_split_and_the_links(self):
        response = self.get(f'/orders/{self.order.pk}/')
        self.assertContains(response, 'Razorpay: created')            # Razorpay's order status, where known
        self.assertContains(response, 'Delivered')                      # our seller-order status
        self.assertContains(response, 'Razorpay: not reported')         # nothing heard about the transfer yet
        for part in (self.a, self.b):
            self.assertContains(response, part.seller.business_name or part.seller.user.email)
        self.assertContains(response, f'/payments/{self.order.payments.get().pk}/')
        self.assertContains(response, f'/ledger/{self.order.pk}/')

    def test_order_detail_shows_what_razorpay_reported_for_a_transfer_and_a_refund(self):
        Transfer.objects.filter(seller_order=self.b).update(rzp_status='processed')
        refund = self.pending_refund()
        Refund.objects.filter(pk=refund.pk).update(rzp_status='created')
        page = self.get(f'/orders/{self.order.pk}/')
        self.assertContains(page, 'Razorpay: processed')
        self.assertContains(page, 'Razorpay: created')

    def test_order_paid_event_makes_the_razorpay_order_status_paid(self):
        WebhookEvent.objects.create(event_id='op', event_type='order.paid', status=WebhookEvent.PROCESSED,
                                    payload={'payload': {'order': {'entity': {'id': self.order.razorpay_order_id}}}})
        self.assertContains(self.get(f'/orders/{self.order.pk}/'), 'Razorpay: paid')

    def test_order_timeline_comes_from_the_audit_log(self):
        response = self.get(f'/orders/{self.order.pk}/')
        self.assertContains(response, 'SELLER_ORDER_DELIVERED')
        self.assertContains(response, 'SELLER_ORDER_ACCEPTED')

    def test_payment_detail_lists_the_webhook_events_received_for_it(self):
        payment = self.order.payments.get()
        events = WebhookEvent.objects.filter(event_type='payment.captured')
        self.assertTrue(events.exists())
        page = self.get(f'/payments/{payment.pk}/')
        self.assertContains(page, 'payment.captured')
        WebhookEvent.objects.create(
            event_id='stat', event_type='payment.authorized', status=WebhookEvent.PROCESSED,
            payload={'payload': {'payment': {'entity': {'id': payment.razorpay_payment_id, 'status': 'captured',
                                                        'order_id': payment.razorpay_order_id}}}})
        self.assertContains(self.get(f'/payments/{payment.pk}/'), 'Razorpay: captured')

    def test_an_unrelated_webhook_is_not_shown_on_the_payment(self):
        WebhookEvent.objects.create(event_id='other', event_type='refund.created', payload={
            'payload': {'refund': {'entity': {'id': 'rfnd_other', 'payment_id': 'pay_someone_else'}}}})
        self.assertNotContains(self.get(f'/payments/{self.order.payments.get().pk}/'), 'refund.created')

    def test_payments_list_searches_by_order_number(self):
        self.assertContains(self.get('/payments/', {'q': self.order.number}), self.order.number)
        self.assertNotContains(self.get('/payments/', {'q': 'GF-NOPE'}), self.order.number)


# --- refunds ---------------------------------------------------------------------------------------------

class RefundScreenTests(CommerceBase):
    def test_pending_and_processing_come_first_and_are_highlighted(self):
        done = payment_services.approve_refund(self.pending_refund(self.line_a), approved_by=self.staff,
                                               gateway=self.gateway)
        self.assertEqual(done.status, Refund.PROCESSED)
        waiting = self.pending_refund(self.line_b)
        page = self.get('/refunds/')
        rows = page.context['page_obj'].object_list
        self.assertEqual(rows[0].pk, waiting.pk)
        self.assertContains(page, 'gf-row-attention')
        self.assertContains(page, 'Pending approval')

    def test_approve_under_the_threshold_refunds_and_writes_an_audit_row(self):
        refund = self.pending_refund(self.line_a)
        response = self.post(f'/refunds/{refund.pk}/approve/')
        self.assertEqual(Refund.objects.get(pk=refund.pk).status, Refund.PROCESSED)
        self.assertTrue(any('is done' in m for m in self.messages_of(response)))
        row = AuditLog.objects.get(action='MASTER_REFUND_APPROVE')
        self.assertEqual((row.actor, row.after['amount_paise'], row.after['outcome']),
                         (self.staff, refund.amount_paise, 'ok'))

    def test_the_confirmation_states_the_amount_and_above_the_threshold_asks_for_it_again(self):
        self.lower_threshold(1000)
        refund = self.pending_refund(self.line_b)
        page = self.get(f'/refunds/{refund.pk}/')
        self.assertContains(page, '₹2,850.00')
        self.assertContains(page, 'name="confirm_amount"')
        self.assertContains(page, 'Type the amount again')

    def test_above_the_threshold_the_amount_must_be_retyped_exactly(self):
        self.lower_threshold(1000)
        refund = self.pending_refund(self.line_b)
        for typed in ('', '1', '2849.99', 'abc'):
            response = self.post(f'/refunds/{refund.pk}/approve/', {'confirm_amount': typed})
            self.assertEqual(Refund.objects.get(pk=refund.pk).status, Refund.PENDING_APPROVAL, typed)
            self.assertTrue(any('again' in m for m in self.messages_of(response)), typed)
        refused = AuditLog.objects.filter(action='MASTER_REFUND_APPROVE', after__outcome='refused')
        self.assertEqual(refused.count(), 4)            # a refused attempt is recorded too
        response = self.post(f'/refunds/{refund.pk}/approve/', {'confirm_amount': '2,850.00'})
        self.assertEqual(Refund.objects.get(pk=refund.pk).status, Refund.PROCESSED)
        self.assertTrue(any('₹2,850.00' in m for m in self.messages_of(response)))

    def test_a_processing_refund_is_resumed(self):
        refund = self.pending_refund(self.line_b)
        self.gateway.fail_after = {'create_refund': 0}
        response = self.post(f'/refunds/{refund.pk}/approve/')
        self.assertEqual(Refund.objects.get(pk=refund.pk).status, Refund.PROCESSING)
        self.assertTrue(self.messages_of(response))
        self.assertContains(self.get(f'/refunds/{refund.pk}/'), 'Resume refund')
        self.gateway.fail_after = {}
        response = self.post(f'/refunds/{refund.pk}/resume/')
        self.assertEqual(Refund.objects.get(pk=refund.pk).status, Refund.PROCESSED)
        self.assertEqual(AuditLog.objects.filter(action='MASTER_REFUND_RESUME').count(), 1)
        self.assertEqual(len([c for c in self.gateway.calls if c[0] == 'create_reversal']), 1)

    def test_resume_of_a_refund_that_is_not_processing_is_refused_and_recorded(self):
        refund = self.pending_refund()
        response = self.post(f'/refunds/{refund.pk}/resume/')
        self.assertTrue(any('processing' in m.lower() for m in self.messages_of(response)))
        self.assertEqual(AuditLog.objects.get(action='MASTER_REFUND_RESUME').after['outcome'], 'refused')

    def test_the_refund_detail_shows_razorpays_status_and_lines(self):
        refund = self.pending_refund()
        Refund.objects.filter(pk=refund.pk).update(rzp_status='processed')
        page = self.get(f'/refunds/{refund.pk}/')
        self.assertContains(page, 'Razorpay: processed')
        self.assertContains(page, self.line_b.product_title)

    def test_a_missing_razorpay_key_is_reported_not_a_crash(self):
        refund = self.pending_refund()
        with mock.patch('master.commerce.get_gateway', side_effect=RuntimeError('RAZORPAY_KEY_ID is not set')):
            response = self.post(f'/refunds/{refund.pk}/approve/')
        self.assertTrue(any('not available' in m for m in self.messages_of(response)))
        self.assertEqual(Refund.objects.get(pk=refund.pk).status, Refund.PENDING_APPROVAL)


# --- returns ---------------------------------------------------------------------------------------------

class ReturnScreenTests(CommerceBase):
    def test_the_queue_orders_requested_then_checking_then_approved(self):
        rr = self._open()
        page = self.get('/returns/')
        self.assertContains(page, self.order.number)
        self.assertEqual(page.context['page_obj'].object_list[0].pk, rr.pk)

    def test_check_then_approve_all_then_refund(self):
        rr = self._open()
        self.post(f'/returns/{rr.pk}/check/', {'note': 'Box crushed, photos match.'})
        self.assertEqual(ReturnRequest.objects.get(pk=rr.pk).status, ReturnRequest.CHECK_IN_PROGRESS)
        self.post(f'/returns/{rr.pk}/approve/', {'mode': 'all', 'note': 'ok'})
        rr.refresh_from_db()
        self.assertEqual((rr.status, rr.approved_amount_paise), (ReturnRequest.APPROVED, 285000))
        page = self.get(f'/returns/{rr.pk}/')
        self.assertContains(page, '₹2,850.00')
        response = self.post(f'/returns/{rr.pk}/refund/')
        self.assertEqual(ReturnRequest.objects.get(pk=rr.pk).status, ReturnRequest.REFUNDED)
        self.assertTrue(any('marked refunded' in m for m in self.messages_of(response)))
        row = AuditLog.objects.get(action='MASTER_RETURN_REFUND')
        self.assertEqual((row.after['amount_paise'], row.after['outcome']), (285000, 'ok'))

    def test_approve_cannot_skip_the_check_note(self):
        rr = self._open()
        response = self.post(f'/returns/{rr.pk}/approve/', {'mode': 'all'})
        self.assertEqual(ReturnRequest.objects.get(pk=rr.pk).status, ReturnRequest.REQUESTED)
        self.assertTrue(any('check note' in m for m in self.messages_of(response)))

    def test_partial_approval_with_nothing_chosen_is_refused(self):
        rr = self._open()
        start_check(rr, actor=self.staff, note='ok')
        response = self.post(f'/returns/{rr.pk}/approve/', {'mode': 'partial', f'qty_{self.line_b.pk}': '0'})
        self.assertEqual(ReturnRequest.objects.get(pk=rr.pk).status, ReturnRequest.CHECK_IN_PROGRESS)
        self.assertTrue(any('at least one' in m for m in self.messages_of(response)))

    def test_partial_approval_uses_the_quantities_given(self):
        rr = self._open()
        start_check(rr, actor=self.staff, note='ok')
        self.post(f'/returns/{rr.pk}/approve/', {'mode': 'partial', f'qty_{self.line_b.pk}': '1'})
        rr.refresh_from_db()
        self.assertEqual(rr.approved_items, [{'order_item': str(self.line_b.pk), 'quantity': 1}])

    def test_reject_needs_a_reason_and_records_it(self):
        rr = self._open()
        response = self.post(f'/returns/{rr.pk}/reject/', {'reason': ''})
        self.assertEqual(ReturnRequest.objects.get(pk=rr.pk).status, ReturnRequest.REQUESTED)
        self.post(f'/returns/{rr.pk}/reject/', {'reason': 'Used item.'})
        rr.refresh_from_db()
        self.assertEqual((rr.status, rr.decision_note), (ReturnRequest.REJECTED, 'Used item.'))

    def test_a_refund_still_processing_says_so_and_the_return_stays_approved(self):
        rr = self._open()
        start_check(rr, actor=self.staff, note='ok')
        approve_return(rr, actor=self.staff)
        self.gateway.fail_after = {'create_reversal': 0}
        response = self.post(f'/returns/{rr.pk}/refund/')
        self.assertEqual(ReturnRequest.objects.get(pk=rr.pk).status, ReturnRequest.APPROVED)
        self.assertEqual(AuditLog.objects.get(action='MASTER_RETURN_REFUND').after['outcome'], 'refused')
        self.gateway.fail_after = {}
        self.post(f'/returns/{rr.pk}/refund/')
        self.assertEqual(ReturnRequest.objects.get(pk=rr.pk).status, ReturnRequest.REFUNDED)
        # Nothing reached Razorpay on the first try, so that refund is FAILED and the retry makes a fresh one.
        self.assertEqual(sorted(Refund.objects.values_list('status', flat=True)), [Refund.FAILED, Refund.PROCESSED])

    def test_a_pending_outcome_is_shown_as_retry(self):
        rr = self._open()
        start_check(rr, actor=self.staff, note='ok')
        approve_return(rr, actor=self.staff)
        with mock.patch('payments.services.approve_refund', return_value=mock.Mock(status=Refund.PROCESSING)):
            response = self.post(f'/returns/{rr.pk}/refund/')
        self.assertTrue(any('still processing' in m and 'again' in m for m in self.messages_of(response)))
        self.assertEqual(ReturnRequest.objects.get(pk=rr.pk).status, ReturnRequest.APPROVED)
        self.assertEqual(AuditLog.objects.get(action='MASTER_RETURN_REFUND').after['outcome'], 'pending')

    def test_above_the_threshold_the_return_refund_needs_the_amount_again(self):
        self.lower_threshold(1000)
        rr = self._open()
        start_check(rr, actor=self.staff, note='ok')
        approve_return(rr, actor=self.staff)
        self.assertContains(self.get(f'/returns/{rr.pk}/'), 'name="confirm_amount"')
        self.post(f'/returns/{rr.pk}/refund/')
        self.assertEqual(ReturnRequest.objects.get(pk=rr.pk).status, ReturnRequest.APPROVED)
        self.post(f'/returns/{rr.pk}/refund/', {'confirm_amount': '2850'})
        self.assertEqual(ReturnRequest.objects.get(pk=rr.pk).status, ReturnRequest.REFUNDED)


# --- needs attention -------------------------------------------------------------------------------------

class AttentionScreenTests(CommerceBase):
    def _stuck_cancel(self):
        self.gateway.fail_after = {'create_refund': 0}
        with self.assertRaises(Exception):
            cancel_seller_order(self.a, actor=None, system=True, reason='Out of stock', gateway=self.gateway,
                                now=NOW - datetime.timedelta(minutes=30))
        self.gateway.fail_after = {}

    def test_an_empty_screen_says_nothing_needs_attention(self):
        self.assertContains(self.get('/attention/'), 'Nothing needs attention')

    def test_a_stuck_cancel_is_listed_and_can_be_resumed(self):
        # The seller order must be cancellable: use a fresh paid, un-accepted order.
        so = SellerOrder.objects.get(pk=self.a.pk)
        SellerOrder.objects.filter(pk=so.pk).update(status=SellerOrder.PAID)
        self._stuck_cancel()
        page = self.get('/attention/')
        self.assertContains(page, 'Stuck cancellations')
        self.assertContains(page, '₹')     # the confirmation states the amount
        self.post(f'/attention/cancels/{so.pk}/resume/')
        after = SellerOrder.objects.get(pk=so.pk)
        self.assertEqual((after.status, after.cancel_in_progress), (SellerOrder.CANCELLED, False))
        self.assertEqual(AuditLog.objects.get(action='MASTER_CANCEL_RESUME').after['outcome'], 'ok')

    def test_resume_cancel_refuses_an_order_that_is_not_being_cancelled(self):
        response = self.post(f'/attention/cancels/{self.a.pk}/resume/')
        self.assertTrue(any('not being cancelled' in m for m in self.messages_of(response)))

    def test_processing_refunds_review_payments_failed_webhooks_and_failed_transfers_are_listed(self):
        refund = self.pending_refund()
        self.gateway.fail_after = {'create_refund': 0}
        self.post(f'/refunds/{refund.pk}/approve/')
        WebhookEvent.objects.create(event_id='nr', event_type='payment.captured', status=WebhookEvent.NEEDS_REVIEW,
                                    error='A second payment arrived.', payload={})
        WebhookEvent.objects.create(event_id='fw', event_type='refund.created', status=WebhookEvent.FAILED,
                                    error='KeyError: x', payload={})
        Transfer.objects.filter(seller_order=self.a).update(status=Transfer.FAILED, failure_reason='bank rejected')
        page = self.get('/attention/')
        for text in ('Refunds still processing', 'Payments that need review', 'Failed webhooks',
                     'Payouts that did not release', 'A second payment arrived.', 'bank rejected'):
            self.assertContains(page, text)

    def test_an_overdue_transfer_can_be_released_and_the_release_is_audited(self):
        Transfer.objects.filter(seller_order=self.a).update(release_after=timezone.now() - datetime.timedelta(hours=3))
        transfer = Transfer.objects.get(seller_order=self.a)
        page = self.get('/attention/')
        self.assertContains(page, 'Overdue, still held')
        self.assertContains(page, '₹380.00')        # the confirmation names what will be paid out
        self.post(f'/transfers/{transfer.pk}/release/')
        self.assertEqual(Transfer.objects.get(pk=transfer.pk).status, Transfer.RELEASED)
        row = AuditLog.objects.get(action='MASTER_TRANSFER_RELEASE')
        self.assertEqual((row.after['amount_paise'], row.after['outcome']), (38000, 'ok'))
        self.assertTrue(AuditLog.objects.filter(action='TRANSFER_RELEASED').exists())

    def test_a_transfer_blocked_by_an_open_return_is_not_overdue_and_cannot_be_released(self):
        Transfer.objects.filter(seller_order=self.b).update(release_after=timezone.now() - datetime.timedelta(hours=3))
        self._open()
        self.assertNotContains(self.get('/attention/'), 'Overdue, still held')
        transfer = Transfer.objects.get(seller_order=self.b)
        response = self.post(f'/transfers/{transfer.pk}/release/')
        self.assertEqual(Transfer.objects.get(pk=transfer.pk).status, Transfer.ON_HOLD)
        self.assertTrue(any('return is open' in m for m in self.messages_of(response)))

    def test_the_nav_badge_counts_what_needs_attention(self):
        WebhookEvent.objects.create(event_id='fw2', event_type='x', status=WebhookEvent.FAILED, payload={})
        self.assertContains(self.get('/orders/'), '1 item(s) need attention')


# --- ledger ----------------------------------------------------------------------------------------------

class LedgerScreenTests(CommerceBase):
    def test_a_balanced_order_shows_the_check_and_the_postings(self):
        page = self.get(f'/ledger/{self.order.pk}/')
        self.assertContains(page, 'Balanced.')
        self.assertContains(page, 'GATEWAY_HOLDING')
        self.assertContains(page, 'SELLER_PAYABLE')
        self.assertTrue(page.context['balanced'])
        self.assertContains(self.get('/ledger/'), 'The invariant holds')

    def test_an_unbalanced_order_is_flagged_red_on_both_screens(self):
        LedgerPosting.objects.create(group_id='00000000-0000-0000-0000-000000000001', order=self.order,
                                     debit_account='GATEWAY_HOLDING', credit_account='SUSPENSE', amount_paise=500,
                                     posting_type='TEST_BROKEN')
        detail = self.get(f'/ledger/{self.order.pk}/')
        self.assertContains(detail, 'DOES NOT BALANCE')
        self.assertFalse(detail.context['balanced'])
        listing = self.get('/ledger/')
        self.assertContains(listing, 'does not balance for 1 order')
        self.assertContains(listing, 'DOES NOT BALANCE')
        self.assertEqual(listing.context['failing'][0]['difference'], 500)

    def test_a_failing_order_sorts_above_balanced_ones(self):
        LedgerPosting.objects.create(group_id='00000000-0000-0000-0000-000000000002', order=self.order,
                                     debit_account='GATEWAY_HOLDING', credit_account='SUSPENSE', amount_paise=1,
                                     posting_type='TEST_BROKEN')
        self.assertFalse(self.get('/ledger/').context['page_obj'].object_list[0]['balanced'])


# --- webhooks --------------------------------------------------------------------------------------------

class WebhookScreenTests(CommerceBase):
    def test_the_list_filters_by_status_and_shows_a_retry_only_on_failed_events(self):
        failed = WebhookEvent.objects.create(event_id='f1', event_type='unknown.event', status=WebhookEvent.FAILED,
                                             error='boom', payload={'event': 'unknown.event'})
        page = self.get('/webhooks/', {'status': 'FAILED'})
        self.assertContains(page, 'unknown.event')
        self.assertContains(page, f'/webhooks/{failed.pk}/retry/')
        self.assertNotContains(page, 'payment.captured')
        everything = self.get('/webhooks/')
        self.assertEqual(everything.content.decode().count('/retry/'), 1)

    def test_retrying_a_failed_event_reprocesses_it_and_is_audited(self):
        failed = WebhookEvent.objects.create(event_id='f2', event_type='unknown.event', status=WebhookEvent.FAILED,
                                             error='boom', payload={'event': 'unknown.event'})
        calls_before = len(self.gateway.calls)
        response = self.post(f'/webhooks/{failed.pk}/retry/')
        failed.refresh_from_db()
        self.assertEqual(failed.status, WebhookEvent.IGNORED)
        self.assertEqual(failed.attempts, 1)
        self.assertEqual(AuditLog.objects.get(action='WEBHOOK_RETRIED').actor, self.staff)
        self.assertEqual(len(self.gateway.calls), calls_before)         # no Razorpay call
        self.assertTrue(any('Event processed' in m for m in self.messages_of(response)))

    def test_a_retry_that_fails_again_is_reported_and_recorded(self):
        failed = WebhookEvent.objects.create(event_id='f3', event_type='x', status=WebhookEvent.FAILED, payload={})
        with mock.patch('payments.webhooks.dispatch', side_effect=KeyError('order')):
            response = self.post(f'/webhooks/{failed.pk}/retry/')
        failed.refresh_from_db()
        self.assertEqual((failed.status, failed.attempts), (WebhookEvent.FAILED, 1))
        self.assertTrue(any('Still failing' in m for m in self.messages_of(response)))
        self.assertTrue(AuditLog.objects.filter(action='WEBHOOK_RETRY_FAILED').exists())

    def test_only_a_failed_event_can_be_retried(self):
        done = WebhookEvent.objects.get(event_type='payment.captured')
        response = self.post(f'/webhooks/{done.pk}/retry/')
        self.assertTrue(any('Only a failed event' in m for m in self.messages_of(response)))
        self.assertFalse(AuditLog.objects.filter(action='WEBHOOK_RETRIED').exists())

    def test_the_detail_shows_the_stored_payload(self):
        done = WebhookEvent.objects.get(event_type='payment.captured')
        self.assertContains(self.get(f'/webhooks/{done.pk}/'), 'order_id')

    def test_the_return_address_after_a_retry_must_be_on_this_site(self):
        failed = WebhookEvent.objects.create(event_id='f4', event_type='unknown.event', status=WebhookEvent.FAILED,
                                             payload={'event': 'unknown.event'})
        for target in ('//evil.example/phish', 'https://evil.example/', 'javascript:alert(1)'):
            failed.status = WebhookEvent.FAILED
            failed.save(update_fields=['status'])
            response = self.post(f'/webhooks/{failed.pk}/retry/', {'next': target}, follow=False)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.url, f'/webhooks/{failed.pk}/', target)
        failed.status = WebhookEvent.FAILED
        failed.save(update_fields=['status'])
        response = self.post(f'/webhooks/{failed.pk}/retry/', {'next': '/attention/'}, follow=False)
        self.assertEqual(response.url, '/attention/')


class NoNewRazorpayCallsTests(CommerceBase):
    def test_every_read_screen_makes_no_gateway_call(self):
        self.pending_refund()
        self._open()
        calls = len(self.gateway.calls)
        for path in ('/orders/', f'/orders/{self.order.pk}/', '/payments/', '/refunds/', '/returns/', '/attention/',
                     '/ledger/', f'/ledger/{self.order.pk}/', '/webhooks/'):
            self.assertEqual(self.get(path).status_code, 200, path)
        self.assertEqual(len(self.gateway.calls), calls)
