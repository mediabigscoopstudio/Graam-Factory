import shutil
import tempfile
from io import StringIO
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from accounts.models import SellerProfile, StaffProfile, User
from accounts.tests.helpers import make_seller
from catalogue import constants as c
from catalogue.models import Product
from orders.models import Order, ReturnRequest, SellerOrder
from payments.models import LedgerPosting, Refund
from payments.ledger import assert_order_invariant


def run(*args):
    out = StringIO()
    call_command('seed_demo_data', *args, stdout=out)
    return out.getvalue()


@override_settings(DEBUG=True)
class SeedDemoDataTests(TestCase):
    @classmethod
    def setUpClass(cls):
        # The seed writes real files (documents, product images). Keep them out of the project folders.
        cls._tmp = tempfile.mkdtemp(prefix='gf-seed-test-')
        cls._files = override_settings(MEDIA_ROOT=f'{cls._tmp}/media', PRIVATE_MEDIA_ROOT=f'{cls._tmp}/private')
        cls._files.enable()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls._files.disable()
        shutil.rmtree(cls._tmp, ignore_errors=True)

    @classmethod
    def setUpTestData(cls):
        # Real network calls must never happen. Any attempt fails the whole run.
        with mock.patch('requests.sessions.Session.request', side_effect=AssertionError('network call')):
            run()

    def _demo_orders(self):
        return Order.objects.filter(customer__email__endswith='@demo.graamfactory.test')

    def test_six_sellers_in_six_approval_states(self):
        sellers = SellerProfile.objects.filter(user__email__endswith='@demo.graamfactory.test')
        self.assertEqual(sellers.count(), 6)
        self.assertEqual(set(sellers.values_list('approval_status', flat=True)),
                         {'DRAFT', 'UNDER_REVIEW', 'NEEDS_INFO', 'APPROVED', 'REJECTED', 'SUSPENDED'})
        self.assertTrue(all(s.business_name.startswith('DEMO') for s in sellers))

    def test_sellers_have_real_documents(self):
        from seller.models import SellerDocument
        self.assertGreaterEqual(SellerDocument.objects.filter(seller__user__email__endswith='@demo.graamfactory.test').count(), 12)

    def test_products_in_every_status(self):
        statuses = set(Product.objects.filter(seller__user__email__endswith='@demo.graamfactory.test')
                       .values_list('status', flat=True))
        self.assertEqual(statuses, {s for s, _ in c.PRODUCT_STATUS_CHOICES})

    def test_products_waiting_sent_back_rejected_and_approved_carry_their_review(self):
        demo = Product.objects.filter(seller__user__email__endswith='@demo.graamfactory.test')
        self.assertGreaterEqual(demo.filter(status=c.PRODUCT_SUBMITTED).count(), 3)       # the "To qualify" queue
        sent = demo.get(status=c.PRODUCT_NEEDS_CHANGES)
        self.assertFalse(sent.review_checklist['items']['photos'])
        self.assertTrue(sent.rejection_reason.startswith('DEMO'))
        rejected = demo.get(status=c.PRODUCT_REJECTED)
        self.assertEqual(rejected.rejection_code, 'MISSING_COMPLIANCE')
        approved = demo.get(status=c.PRODUCT_APPROVED)
        self.assertEqual(approved.review_checklist['decision'], 'approve')
        self.assertTrue(all(approved.review_checklist['items'].values()))

    def test_the_qualify_queue_and_category_screens_render_with_the_demo_data(self):
        from accounts.tests.base import host_header
        from accounts.tests.helpers import sign_in_master
        from master.tests.test_commerce import _HOST_ROOT
        master = User.objects.create_superuser(email='seed-qualifier@example.com', password='pw12345!')
        StaffProfile.objects.create(user=master, role=StaffProfile.SUPER_ADMIN)
        sign_in_master(self.client, master)
        waiting = Product.objects.filter(status=c.PRODUCT_SUBMITTED,
                                         seller__user__email__endswith='@demo.graamfactory.test').first()
        with override_settings(ALLOWED_HOSTS=['localhost', '127.0.0.1', _HOST_ROOT, f'.{_HOST_ROOT}']):
            for path in ('/qualify/', f'/products/{waiting.pk}/review/', '/categories/'):
                response = self.client.get(path, HTTP_HOST=host_header('master'))
                self.assertEqual(response.status_code, 200, path)
            self.assertContains(self.client.get('/qualify/', HTTP_HOST=host_header('master')), waiting.title)

    def test_everything_is_labelled_demo(self):
        titles = Product.objects.filter(seller__user__email__endswith='@demo.graamfactory.test').values_list('title', flat=True)
        self.assertTrue(all(t.startswith('DEMO') for t in titles))
        self.assertTrue(all(u.first_name == 'DEMO' for u in User.objects.filter(email__endswith='@demo.graamfactory.test')))

    def test_twenty_one_orders_across_every_state(self):
        self.assertEqual(self._demo_orders().count(), 21)
        self.assertEqual(set(self._demo_orders().values_list('status', flat=True)),
                         {Order.PENDING_PAYMENT, Order.PAID, Order.CANCELLED})
        seller_statuses = set(SellerOrder.objects.filter(order__in=self._demo_orders()).values_list('status', flat=True))
        self.assertEqual(seller_statuses, {'PLACED', 'PAID', 'ACCEPTED', 'PACKED', 'DISPATCHED', 'DELIVERED', 'CANCELLED'})

    def test_refunds_in_every_state_that_matters(self):
        refunds = Refund.objects.filter(order__in=self._demo_orders())
        self.assertGreaterEqual(refunds.count(), 6)
        self.assertEqual(set(refunds.values_list('status', flat=True)),
                         {Refund.PROCESSED, Refund.PENDING_APPROVAL, Refund.PROCESSING})

    def test_returns_in_every_state(self):
        returns = ReturnRequest.objects.filter(seller_order__order__in=self._demo_orders())
        self.assertEqual(set(returns.values_list('status', flat=True)),
                         {ReturnRequest.REQUESTED, ReturnRequest.CHECK_IN_PROGRESS, ReturnRequest.APPROVED,
                          ReturnRequest.REJECTED, ReturnRequest.REFUNDED})

    def test_every_needs_attention_kind_is_present(self):
        from master.commerce import attention_items
        items = attention_items()
        for kind in ('stuck_cancels', 'processing_refunds', 'needs_review', 'failed_webhooks', 'failed_transfers',
                     'overdue_transfers'):
            self.assertTrue(items[kind], f'the seed shows no {kind}')

    def test_every_master_commerce_screen_renders_with_the_demo_data(self):
        from accounts.tests.base import host_header
        from accounts.tests.helpers import sign_in_master
        from master.tests.test_commerce import _HOST_ROOT
        from payments.models import Payment, WebhookEvent
        master = User.objects.create_superuser(email='seed-viewer@example.com', password='pw12345!')
        StaffProfile.objects.create(user=master, role=StaffProfile.SUPER_ADMIN)
        sign_in_master(self.client, master)
        order = self._demo_orders().filter(status=Order.PAID).first()
        paths = ['/orders/', f'/orders/{order.pk}/', '/payments/', f'/payments/{Payment.objects.first().pk}/',
                 '/refunds/', '/returns/', '/attention/', '/ledger/', f'/ledger/{order.pk}/', '/webhooks/']
        paths += [f'/refunds/{r.pk}/' for r in Refund.objects.filter(order__in=self._demo_orders())]
        paths += [f'/returns/{r.pk}/' for r in ReturnRequest.objects.filter(seller_order__order__in=self._demo_orders())]
        paths += [f'/webhooks/{e.pk}/' for e in WebhookEvent.objects.filter(event_id__startswith='demo-')[:3]]
        with override_settings(ALLOWED_HOSTS=['localhost', '127.0.0.1', _HOST_ROOT, f'.{_HOST_ROOT}']):
            for path in paths:
                response = self.client.get(path, HTTP_HOST=host_header('master'))
                self.assertEqual(response.status_code, 200, path)
            listing = self.client.get('/ledger/', HTTP_HOST=host_header('master'))
            self.assertContains(listing, 'The invariant holds')

    def test_every_paid_order_balances_in_the_ledger(self):
        for order in self._demo_orders().filter(razorpay_order_id__isnull=False, status__in=[Order.PAID, Order.CANCELLED]):
            if LedgerPosting.objects.filter(order=order).exists():
                assert_order_invariant(order)

    def test_running_it_again_changes_nothing(self):
        before = (User.objects.count(), Order.objects.count(), Product.objects.count(), Refund.objects.count())
        self.assertIn('already exists', run())
        self.assertEqual(before, (User.objects.count(), Order.objects.count(), Product.objects.count(), Refund.objects.count()))

    def test_reset_removes_only_demo_rows(self):
        real = make_seller('real-seller@example.com')
        real_users = User.objects.exclude(email__endswith='@demo.graamfactory.test').count()
        run('--reset')
        self.assertFalse(User.objects.filter(email__endswith='@demo.graamfactory.test').exists())
        self.assertFalse(self._demo_orders().exists())
        self.assertFalse(Product.objects.filter(title__startswith='DEMO').exists())
        self.assertEqual(User.objects.count(), real_users)
        self.assertTrue(SellerProfile.objects.filter(pk=real.pk).exists())

    def test_reset_then_seed_again_works(self):
        run('--reset')
        run()
        self.assertEqual(self._demo_orders().count(), 21)


class RefusesOutsideDebugTests(TestCase):
    @override_settings(DEBUG=False)
    def test_refuses_when_debug_is_off(self):
        with self.assertRaises(CommandError):
            run()
        self.assertFalse(User.objects.filter(email__endswith='@demo.graamfactory.test').exists())

    @override_settings(DEBUG=False)
    def test_reset_is_also_refused(self):
        with self.assertRaises(CommandError):
            run('--reset')
