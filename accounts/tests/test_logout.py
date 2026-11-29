from django.contrib.auth import SESSION_KEY

from accounts.models import CustomerProfile, SellerProfile, StaffProfile, User

from .base import HostTestCase, host_header
from .helpers import sign_in_master


class LogoutTests(HostTestCase):
    def test_customer_logout_destroys_session(self):
        user = User.objects.create_user(email='c@example.com')
        CustomerProfile.objects.create(user=user)
        self.client.force_login(user)
        self.assertIn(SESSION_KEY, self.client.session)

        response = self.client.post('/logout/', HTTP_HOST=host_header('www'))
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_seller_logout_redirects_to_seller_login(self):
        user = User.objects.create_user(email='s@example.com')
        SellerProfile.objects.create(user=user)
        self.client.force_login(user)

        response = self.client.post('/logout/', HTTP_HOST=host_header('seller'))
        self.assertIn('/login/', response.url)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_logged_out_user_loses_portal_access(self):
        user = User.objects.create_superuser(email='admin@example.com', password='pw12345!')
        StaffProfile.objects.create(user=user, role=StaffProfile.SUPER_ADMIN)
        sign_in_master(self.client, user)
        self.assertEqual(self.client.get('/dashboard/', HTTP_HOST=host_header('master')).status_code, 200)

        self.client.post('/logout/', HTTP_HOST=host_header('master'))

        response = self.client.get('/dashboard/', HTTP_HOST=host_header('master'))
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response.url)
