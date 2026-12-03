import re

from django.contrib.auth import SESSION_KEY

from audit.models import AuditLog
from accounts.tests.base import host_header
from master import throttle
from master.tests.base import MasterHostTestCase, PASSWORD
from accounts.models import StaffProfile, User

GENERIC = 'Email or password is incorrect.'
LOCKED = 'Too many failed attempts'


def _error_text(response):
    match = re.search(r'role="alert"[^>]*>(.*?)</p>', response.content.decode(), re.S)
    return match.group(1).strip() if match else ''


class MasterLoginTests(MasterHostTestCase):
    def _login(self, email, password=PASSWORD):
        return self.master_post('/login/', {'username': email, 'password': password})

    def test_superuser_with_super_admin_role_logs_in_and_is_audited(self):
        self.make_master('login-ok@example.com')
        response = self._login('login-ok@example.com')
        self.assertEqual(response.status_code, 302)
        from django.contrib.sessions.backends.db import SessionStore
        from accounts.middleware import MASTER_SESSION_COOKIE
        self.assertIn(SESSION_KEY, SessionStore(self.client.cookies[MASTER_SESSION_COOKIE].value))
        self.assertTrue(AuditLog.objects.filter(action='MASTER_LOGIN_SUCCESS').exists())

    def test_wrong_password_shows_generic_message_and_is_audited(self):
        self.make_master('wrong-pw@example.com')
        response = self._login('wrong-pw@example.com', 'nope')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(_error_text(response), GENERIC)
        row = AuditLog.objects.get(action='MASTER_LOGIN_FAILED')
        self.assertEqual(row.note, 'bad_credentials')
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_correct_password_for_a_non_superuser_gets_the_same_message_as_a_wrong_password(self):
        self.make_user('not-superuser@example.com')
        wrong = self._login('not-superuser@example.com', 'nope')
        correct_but_not_master = self._login('not-superuser@example.com')
        self.assertEqual(wrong.status_code, correct_but_not_master.status_code)
        self.assertEqual(_error_text(wrong), GENERIC)
        self.assertEqual(_error_text(correct_but_not_master), GENERIC)
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertEqual(AuditLog.objects.get(note='not_master').action, 'MASTER_LOGIN_FAILED')

    def test_unknown_email_gets_the_same_message(self):
        response = self._login('nobody@example.com')
        self.assertEqual(_error_text(response), GENERIC)

    def test_inactive_master_gets_the_same_message(self):
        User.objects.create_superuser(email='inactive-login@example.com', password=PASSWORD, is_active=False)
        response = self._login('inactive-login@example.com')
        self.assertEqual(_error_text(response), GENERIC)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_admin_role_superuser_cannot_log_in_to_master(self):
        user = User.objects.create_superuser(email='su-admin-login@example.com', password=PASSWORD)
        StaffProfile.objects.create(user=user, role=StaffProfile.ADMIN)
        response = self._login('su-admin-login@example.com')
        self.assertEqual(_error_text(response), GENERIC)

    def test_five_failures_lock_the_pair_even_for_the_right_password(self):
        self.make_master('lockout@example.com')
        for _ in range(throttle.MAX_FAILURES):
            self._login('lockout@example.com', 'nope')
        response = self._login('lockout@example.com')  # correct password
        self.assertEqual(response.status_code, 200)
        self.assertIn(LOCKED, _error_text(response))
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertTrue(AuditLog.objects.filter(action='MASTER_LOGIN_LOCKED').exists())

    def test_lock_is_per_email_and_ip_pair(self):
        self.make_master('locked-one@example.com')
        self.make_master('other-one@example.com')
        for _ in range(throttle.MAX_FAILURES):
            self._login('locked-one@example.com', 'nope')
        response = self._login('other-one@example.com')
        self.assertEqual(response.status_code, 302)

    def test_lock_window_is_fifteen_minutes(self):
        self.assertEqual(throttle.WINDOW_SECONDS, 15 * 60)
        self.assertEqual(throttle.MAX_FAILURES, 5)

    def test_success_clears_the_failure_count(self):
        self.make_master('reset@example.com')
        for _ in range(throttle.MAX_FAILURES - 1):
            self._login('reset@example.com', 'nope')
        self.assertEqual(self._login('reset@example.com').status_code, 302)
        self.client.logout()
        for _ in range(throttle.MAX_FAILURES - 1):
            self._login('reset@example.com', 'nope')
        self.assertEqual(self._login('reset@example.com').status_code, 302)

    def test_logout_is_post_only_and_audited(self):
        self.make_master('logout@example.com')
        self._login('logout@example.com')
        self.assertEqual(self.client.get('/logout/', HTTP_HOST=host_header('master')).status_code, 405)
        response = self.master_post('/logout/')
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertTrue(AuditLog.objects.filter(action='MASTER_LOGOUT').exists())

    def test_admin_login_page_is_not_a_second_login_path(self):
        response = self.master_get('/admin/login/')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response.url)


class PasswordOnlyMasterTests(MasterHostTestCase):
    """The master dashboard accepts only the master email-and-password login."""

    def test_master_login_page_offers_no_google_sign_in(self):
        response = self.master_get('/login/')
        content = response.content.decode().lower()
        self.assertNotIn('continue with google', content)
        self.assertNotIn('accounts/google', content)
        self.assertNotIn('intent=', content)

    def test_google_style_session_is_refused_even_for_a_superuser(self):
        # A superuser with the right role who signed in some other way (no master password key).
        master = self.make_master('google-session@example.com')
        self.client.force_login(master)  # what a Google sign-in leaves behind
        for url in ['/dashboard/', '/sellers/', '/products/', '/audit/', '/ui/', '/admin/']:
            with self.subTest(url=url):
                response = self.master_get(url)
                self.assertEqual(response.status_code, 302)
                self.assertIn('/login/', response.url)
        response = self.master_post('/products/1/activate/')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response.url)

    def test_password_login_sets_the_master_session_and_the_dashboard_opens(self):
        self.make_master('password-ok@example.com')
        self.master_post('/login/', {'username': 'password-ok@example.com', 'password': PASSWORD})
        self.assertEqual(self.master_get('/dashboard/').status_code, 200)

    def test_logout_clears_master_access(self):
        self.make_master('clear@example.com')
        self.master_post('/login/', {'username': 'clear@example.com', 'password': PASSWORD})
        self.master_post('/logout/')
        self.assertEqual(self.master_get('/dashboard/').status_code, 302)

    def test_google_routes_do_not_exist_on_master(self):
        response = self.master_get('/accounts/google/login/', {'intent': 'seller'})
        self.assertNotEqual(response.status_code, 200)
        self.assertNotIn('accounts.google.com', response.get('Location', ''))
