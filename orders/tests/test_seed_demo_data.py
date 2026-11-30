import shutil
import tempfile
from io import StringIO
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from accounts.models import SellerProfile, User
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

    def test_everything_is_labelled_demo(self):
        titles = Product.objects.filter(seller__user__email__endswith='@demo.graamfactory.test').values_list('title', flat=True)
        self.assertTrue(all(t.startswith('DEMO') for t in titles))
        self.assertTrue(all(u.first_name == 'DEMO' for u in User.objects.filter(email__endswith='@demo.graamfactory.test')))

    def test_twelve_orders_across_every_state(self):
        self.assertEqual(self._demo_orders().count(), 12)
        self.assertEqual(set(self._demo_orders().values_list('status', flat=True)),
                         {Order.PENDING_PAYMENT, Order.PAID, Order.CANCELLED})
        seller_statuses = set(SellerOrder.objects.filter(order__in=self._demo_orders()).values_list('status', flat=True))
        self.assertEqual(seller_statuses, {'PLACED', 'PAID', 'ACCEPTED', 'PACKED', 'DISPATCHED', 'DELIVERED', 'CANCELLED'})

    def test_partial_and_full_refunds_and_one_open_return(self):
        refunds = Refund.objects.filter(order__in=self._demo_orders())
        self.assertGreaterEqual(refunds.count(), 4)  # partial, full (two lines), and two cancellations
        self.assertTrue(all(r.status == Refund.PROCESSED for r in refunds))
        returns = ReturnRequest.objects.filter(seller_order__order__in=self._demo_orders())
        self.assertEqual(returns.count(), 1)
        self.assertEqual(returns.get().status, ReturnRequest.REQUESTED)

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
        self.assertEqual(self._demo_orders().count(), 12)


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
