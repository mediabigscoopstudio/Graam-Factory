"""The access matrix. These are the most important tests in Phase 2A.

Only a signed-in user who is a superuser AND has the SUPER_ADMIN staff role may reach the
master host, its pages, its POST actions, the document file view, or /admin/.
"""
from django.test import TestCase

from accounts.models import CustomerProfile, SellerProfile, StaffProfile, User
from accounts.permissions import is_master_user
from accounts.tests.base import host_header
from accounts.tests.helpers import sign_in_master
from audit.models import AuditLog
from catalogue.tests.helpers import make_category, make_document_type, make_product, make_seller_category, make_seller_document
from master.tests.base import MasterHostTestCase, PASSWORD
from seller.models import SellerDocument

FAIL_SAFE_LOGIN_PATH = '/login/'


def _blocked(response):
    """Blocked means a 403, or a redirect to the master login page."""
    if response.status_code == 403:
        return True
    return response.status_code == 302 and FAIL_SAFE_LOGIN_PATH in response.url


class MasterAccessMatrixTests(MasterHostTestCase):
    def setUp(self):
        super().setUp()
        self.seller_user = self.make_user('matrix-seller@example.com')
        self.seller_profile = SellerProfile.objects.create(
            user=self.seller_user, approval_status=SellerProfile.APPROVAL_APPROVED
        )
        self.category = make_category('Food')
        self.seller_category = make_seller_category(self.seller_profile, self.category)
        self.fssai = make_document_type('FSSAI_LICENCE', has_expiry=True)
        self.doc = make_seller_document(self.seller_profile, self.fssai, seller_category=self.seller_category,
                                        status=SellerDocument.UPLOADED, expires_on=None)
        self.product = make_product(self.seller_profile, self.category, status='SUBMITTED')

        self.customer = self.make_user('matrix-customer@example.com')
        CustomerProfile.objects.create(user=self.customer)

        self.support_agent = self.make_user('matrix-agent@example.com')
        StaffProfile.objects.create(user=self.support_agent, role=StaffProfile.SUPPORT_AGENT)

        self.support_manager = self.make_user('matrix-manager@example.com')
        StaffProfile.objects.create(user=self.support_manager, role=StaffProfile.SUPPORT_MANAGER)

        self.admin_staff = self.make_user('matrix-admin@example.com')
        StaffProfile.objects.create(user=self.admin_staff, role=StaffProfile.ADMIN)

        self.super_admin_not_superuser = self.make_user('matrix-super-not-su@example.com')
        StaffProfile.objects.create(user=self.super_admin_not_superuser, role=StaffProfile.SUPER_ADMIN)

        self.superuser_with_admin_role = User.objects.create_superuser(
            email='matrix-su-admin@example.com', password=PASSWORD)
        StaffProfile.objects.create(user=self.superuser_with_admin_role, role=StaffProfile.ADMIN)

        self.superuser_without_profile = User.objects.create_superuser(
            email='matrix-su-noprofile@example.com', password=PASSWORD)

        self.inactive_master = User.objects.create_superuser(
            email='matrix-inactive@example.com', password=PASSWORD, is_active=False)
        StaffProfile.objects.create(user=self.inactive_master, role=StaffProfile.SUPER_ADMIN)

        self.master = self.make_master()

        self.target_urls = [
            '/dashboard/',
            '/sellers/',
            f'/sellers/{self.seller_profile.pk}/',
            '/products/',
            f'/products/{self.product.pk}/',
            '/audit/',
            '/audit/export/',
            '/ui/',
            f'/documents/{self.doc.pk}/file/',
            '/admin/',
            '/admin/accounts/user/',
        ]
        self.post_urls = [
            (f'/sellers/{self.seller_profile.pk}/status/', {'to_status': 'SUSPENDED', 'reason': 'x'}),
            (f'/sellers/{self.seller_profile.pk}/categories/{self.seller_category.pk}/status/',
             {'to_status': 'UNDER_REVIEW'}),
            (f'/sellers/{self.seller_profile.pk}/documents/{self.doc.pk}/review/', {'decision': 'pickup'}),
            (f'/products/{self.product.pk}/review/decide/', {'decision': 'approve'}),
            (f'/products/{self.product.pk}/activate/', {}),
            (f'/products/{self.product.pk}/stop/', {'reason': 'x'}),
        ]

    def _as(self, user):
        if user is self.master:
            sign_in_master(self.client, user)
        else:
            self.client.force_login(user)

    def _assert_everything_blocked(self):
        for url in self.target_urls:
            with self.subTest(url=url):
                self.assertTrue(_blocked(self.master_get(url)), url)
        for url, data in self.post_urls:
            with self.subTest(post=url):
                response = self.master_post(url, data)
                self.assertTrue(_blocked(response), f'{url} -> {response.status_code}')

    # --- anonymous ---

    def test_anonymous_is_redirected_to_master_login_everywhere(self):
        for url in self.target_urls:
            with self.subTest(url=url):
                response = self.master_get(url)
                self.assertEqual(response.status_code, 302, url)
                self.assertIn(FAIL_SAFE_LOGIN_PATH, response.url)
        for url, data in self.post_urls:
            with self.subTest(post=url):
                response = self.master_post(url, data)
                self.assertEqual(response.status_code, 302, url)

    # --- signed-in users who are not the master ---

    def test_customer_is_forbidden(self):
        self._as(self.customer)
        self._assert_everything_blocked()

    def test_seller_is_forbidden(self):
        self._as(self.seller_user)
        self._assert_everything_blocked()

    def test_support_agent_is_forbidden(self):
        self._as(self.support_agent)
        self._assert_everything_blocked()

    def test_support_manager_is_forbidden(self):
        self._as(self.support_manager)
        self._assert_everything_blocked()

    def test_admin_staff_role_is_forbidden(self):
        self._as(self.admin_staff)
        self._assert_everything_blocked()

    def test_super_admin_role_without_superuser_flag_is_forbidden(self):
        self._as(self.super_admin_not_superuser)
        self._assert_everything_blocked()

    def test_superuser_with_admin_role_is_forbidden(self):
        self._as(self.superuser_with_admin_role)
        self._assert_everything_blocked()

    def test_superuser_without_staff_profile_is_forbidden(self):
        self._as(self.superuser_without_profile)
        self._assert_everything_blocked()

    def test_inactive_master_is_treated_as_signed_out(self):
        self._as(self.inactive_master)
        self._assert_everything_blocked()

    # --- the one valid master user ---

    def test_valid_master_reaches_every_master_page(self):
        self._as(self.master)
        for url in ['/dashboard/', '/sellers/', f'/sellers/{self.seller_profile.pk}/', '/products/',
                    f'/products/{self.product.pk}/', '/audit/', '/ui/']:
            with self.subTest(url=url):
                self.assertEqual(self.master_get(url).status_code, 200, url)

    def test_valid_master_can_reach_the_admin_site(self):
        self._as(self.master)
        self.assertEqual(self.master_get('/admin/').status_code, 200)

    def test_valid_master_post_is_not_blocked(self):
        self._as(self.master)
        for url, data in self.post_urls:
            with self.subTest(post=url):
                response = self.master_post(url, data)
                self.assertFalse(response.status_code == 403, url)
                self.assertFalse(response.status_code == 302 and FAIL_SAFE_LOGIN_PATH in response.url, url)

    # --- the admin site ---

    def test_admin_site_refuses_staff_who_is_not_a_superuser(self):
        self._as(self.admin_staff)
        response = self.master_get('/admin/')
        self.assertNotEqual(response.status_code, 200)

    def test_admin_site_refuses_superuser_with_wrong_role(self):
        self._as(self.superuser_with_admin_role)
        response = self.master_get('/admin/')
        self.assertNotEqual(response.status_code, 200)

    def test_admin_login_page_redirects_to_the_master_login(self):
        response = self.master_get('/admin/login/')
        self.assertEqual(response.status_code, 302)
        self.assertIn(FAIL_SAFE_LOGIN_PATH, response.url)


class SessionScopeTests(MasterHostTestCase):
    def test_seller_session_is_not_valid_on_master_host(self):
        seller = self.make_user('session-seller@example.com')
        SellerProfile.objects.create(user=seller, approval_status='APPROVED')
        self.client.force_login(seller)
        response = self.client.get('/dashboard/', HTTP_HOST=host_header('master'))
        self.assertEqual(response.status_code, 302)      # a non-master session is not read on the master host
        self.assertIn('/login/', response.url)

    def test_master_is_rechecked_on_every_request(self):
        master = self.make_master('revoke@example.com')
        sign_in_master(self.client, master)
        self.assertEqual(self.master_get('/dashboard/').status_code, 200)
        master.is_superuser = False
        master.save()
        self.assertEqual(self.master_get('/dashboard/').status_code, 403)

    def test_master_flag_is_checked_by_is_master_user(self):
        master = self.make_master('check@example.com')
        self.assertTrue(is_master_user(master))
        master.is_active = False
        self.assertFalse(is_master_user(master))


class CreateSuperAdminCompatibilityTests(TestCase):
    def test_command_creates_a_master_user(self):
        from io import StringIO
        from unittest import mock

        from django.core.management import call_command

        with mock.patch('accounts.management.commands.create_super_admin.getpass.getpass',
                        side_effect=['pw12345!', 'pw12345!']):
            call_command('create_super_admin', '--email', 'bootstrap@example.com', stdout=StringIO())
        user = User.objects.get(email='bootstrap@example.com')
        self.assertTrue(user.is_superuser)
        self.assertTrue(user.is_staff)
        self.assertEqual(user.staff_role, StaffProfile.SUPER_ADMIN)
        self.assertTrue(is_master_user(user))
