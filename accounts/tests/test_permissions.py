from accounts.models import CustomerProfile, SellerProfile, StaffProfile, User

from .base import HostTestCase, host_header
from .helpers import sign_in_master


class PortalAccessMiddlewareTests(HostTestCase):
    def setUp(self):
        self.customer = User.objects.create_user(email='customer@example.com', password='pw12345!')
        CustomerProfile.objects.create(user=self.customer)

        self.seller = User.objects.create_user(email='seller@example.com', password='pw12345!')
        SellerProfile.objects.create(user=self.seller, approval_status=SellerProfile.APPROVAL_APPROVED)

        self.agent = User.objects.create_user(email='agent@example.com', password='pw12345!')
        StaffProfile.objects.create(user=self.agent, role=StaffProfile.SUPPORT_AGENT)

        self.admin = User.objects.create_user(email='admin@example.com', password='pw12345!')
        StaffProfile.objects.create(user=self.admin, role=StaffProfile.ADMIN)

    def _login(self, email, password='pw12345!'):
        self.client.force_login(User.objects.get(email=email))

    def test_anonymous_cannot_reach_seller_dashboard(self):
        response = self.client.get('/dashboard/', HTTP_HOST=host_header('seller'))
        self.assertEqual(response.status_code, 403)

    def test_customer_cannot_reach_seller_dashboard(self):
        self._login('customer@example.com')
        response = self.client.get('/dashboard/', HTTP_HOST=host_header('seller'))
        self.assertEqual(response.status_code, 403)

    def test_customer_cannot_reach_master_dashboard(self):
        self._login('customer@example.com')
        response = self.client.get('/dashboard/', HTTP_HOST=host_header('master'))
        self.assertEqual(response.status_code, 302)      # a non-master session is not read on the master host
        self.assertIn('/login/', response.url)

    def test_seller_cannot_reach_master_dashboard(self):
        self._login('seller@example.com')
        response = self.client.get('/dashboard/', HTTP_HOST=host_header('master'))
        self.assertEqual(response.status_code, 302)      # a non-master session is not read on the master host
        self.assertIn('/login/', response.url)

    def test_seller_can_reach_own_dashboard(self):
        self._login('seller@example.com')
        response = self.client.get('/dashboard/', HTTP_HOST=host_header('seller'))
        self.assertEqual(response.status_code, 200)

    def test_seller_cannot_view_another_sellers_data(self):
        other = User.objects.create_user(email='other-seller@example.com')
        SellerProfile.objects.create(user=other, approval_status=SellerProfile.APPROVAL_APPROVED)
        self._login('seller@example.com')
        # The seller dashboard only ever renders request.user's own profile —
        # there is no endpoint that accepts another seller's id in Phase 1.
        response = self.client.get('/dashboard/', HTTP_HOST=host_header('seller'))
        self.assertNotContains(response, other.email)

    def test_support_agent_cannot_reach_master_dashboard(self):
        self._login('agent@example.com')
        response = self.client.get('/dashboard/', HTTP_HOST=host_header('master'))
        self.assertEqual(response.status_code, 302)      # a non-master session is not read on the master host
        self.assertIn('/login/', response.url)

    def test_admin_cannot_reach_support_dashboard_by_default(self):
        self._login('admin@example.com')
        response = self.client.get('/dashboard/', HTTP_HOST=host_header('support'))
        self.assertEqual(response.status_code, 403)

    def test_admin_role_cannot_reach_master_dashboard_because_master_is_superuser_only(self):
        self._login('admin@example.com')
        response = self.client.get('/dashboard/', HTTP_HOST=host_header('master'))
        self.assertEqual(response.status_code, 302)      # a non-master session is not read on the master host
        self.assertIn('/login/', response.url)

    def test_superuser_super_admin_can_reach_master_dashboard(self):
        master = User.objects.create_superuser(email='master@example.com', password='pw12345!')
        StaffProfile.objects.create(user=master, role=StaffProfile.SUPER_ADMIN)
        sign_in_master(self.client, master)
        response = self.client.get('/dashboard/', HTTP_HOST=host_header('master'))
        self.assertEqual(response.status_code, 200)

    def test_incomplete_seller_redirected_from_dashboard_to_onboarding(self):
        incomplete = User.objects.create_user(email='incomplete@example.com')
        SellerProfile.objects.create(user=incomplete, approval_status=SellerProfile.APPROVAL_DRAFT)
        self.client.force_login(incomplete)
        response = self.client.get('/dashboard/', HTTP_HOST=host_header('seller'))
        self.assertEqual(response.status_code, 302)
        self.assertIn('/onboarding/', response.url)

    def test_www_is_public(self):
        response = self.client.get('/', HTTP_HOST=host_header('www'))
        self.assertEqual(response.status_code, 200)

    def test_suspended_user_denied_even_with_right_role(self):
        self.seller.is_active = False
        self.seller.save()
        self.client.force_login(self.seller)
        response = self.client.get('/dashboard/', HTTP_HOST=host_header('seller'))
        self.assertEqual(response.status_code, 403)
