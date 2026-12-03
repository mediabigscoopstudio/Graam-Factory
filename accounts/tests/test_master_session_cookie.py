"""The master dashboard keeps its own login cookie, apart from the shared one used by the seller and customer sites."""
from django.conf import settings
from django.test import Client

from accounts.middleware import MASTER_SESSION_COOKIE
from accounts.tests.base import HostTestCase, host_header
from accounts.tests.helpers import PASSWORD, make_seller, make_user, sign_in_master
from accounts.models import StaffProfile, User


def master_user(email='mc-master@example.com'):
    user = User.objects.create_superuser(email=email, password=PASSWORD)
    StaffProfile.objects.create(user=user, role=StaffProfile.SUPER_ADMIN)
    return user


class MasterSessionCookieTests(HostTestCase):
    def test_master_login_sets_only_the_master_cookie_for_that_host(self):
        user = master_user()
        client = Client()
        response = client.post('/login/', {'username': user.email, 'password': PASSWORD},
                               HTTP_HOST=host_header('master'))
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
        cookie = response.cookies[MASTER_SESSION_COOKIE]
        self.assertEqual(cookie['domain'], '')
        self.assertTrue(cookie['httponly'])
        self.assertEqual(client.get('/dashboard/', HTTP_HOST=host_header('master')).status_code, 200)

    def test_a_seller_login_in_the_same_browser_does_not_end_the_master_session(self):
        master = master_user()
        seller = make_seller('mc-seller@example.com')
        client = Client()
        sign_in_master(client, master)
        self.assertEqual(client.get('/dashboard/', HTTP_HOST=host_header('master')).status_code, 200)
        seller_login = client.post('/login/', {'email': seller.user.email, 'password': PASSWORD},
                                   HTTP_HOST=host_header('seller'))
        self.assertEqual(seller_login.status_code, 302)
        self.assertEqual(client.get('/dashboard/', HTTP_HOST=host_header('master')).status_code, 200)   # still master
        self.assertIn(client.get('/onboarding/', HTTP_HOST=host_header('seller')).status_code, (200, 302))

    def test_the_shared_cookie_never_signs_anyone_in_on_the_master_host(self):
        master = master_user()
        client = Client()
        client.force_login(master)               # the shared cookie only
        response = client.get('/dashboard/', HTTP_HOST=host_header('master'))
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response.url)

    def test_logout_on_master_clears_the_master_cookie_only(self):
        master = master_user()
        client = Client()
        sign_in_master(client, master)
        response = client.post('/logout/', HTTP_HOST=host_header('master'))
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
        self.assertEqual(client.get('/dashboard/', HTTP_HOST=host_header('master')).status_code, 302)

    def test_the_403_page_says_who_is_signed_in(self):
        user = make_user('mc-customer@example.com')
        client = Client()
        client.force_login(user)
        page = client.get('/dashboard/', HTTP_HOST=host_header('support'))
        self.assertEqual(page.status_code, 403)
        self.assertContains(page, 'mc-customer@example.com', status_code=403)
