"""The seller login page: Google, or email and password, with the same wrong-try limit as master."""
from django.core.cache import cache
from django.test import Client

from accounts.models import CustomerProfile, SellerProfile, StaffProfile, User
from accounts.tests.base import HostTestCase, host_header
from accounts.tests.helpers import PASSWORD, make_seller, make_user
from master.throttle import MAX_FAILURES


class SellerLoginTests(HostTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.profile = make_seller('login-seller@example.com')
        User.objects.filter(pk=self.profile.user_id).update(email_verified=True)

    def get(self, client=None):
        return (client or self.client).get('/login/', HTTP_HOST=host_header('seller'))

    def post(self, email, password, client=None):
        return (client or self.client).post('/login/', {'email': email, 'password': password},
                                            HTTP_HOST=host_header('seller'))

    def test_the_page_has_the_form_google_and_create_account(self):
        page = self.get()
        self.assertEqual(page.status_code, 200)
        for text in ('Log in to Graam Factory', 'Seller Dashboard', 'name="email"', 'name="password"', 'Log In',
                     'Continue with Google', 'Create a New Account', 'Already have an account?',
                     'Showcase', 'Reach', 'Grow', 'Keep Your'):
            self.assertContains(page, text)

    def test_google_starts_the_seller_google_flow_and_create_account_goes_to_the_sign_up_page(self):
        page = self.get()
        self.assertContains(page, 'intent=seller', count=1)
        self.assertContains(page, 'href="/signup/"')

    def test_no_password_is_ever_echoed_back(self):
        page = self.post('login-seller@example.com', 'not-the-password')
        self.assertNotContains(page, 'not-the-password')
        self.assertContains(page, 'value="login-seller@example.com"')

    def test_a_seller_with_the_right_password_signs_in_and_lands_on_onboarding(self):
        response = self.post('login-seller@example.com', PASSWORD)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.endswith('/onboarding/'))
        self.assertEqual(self.client.get('/onboarding/profile/', HTTP_HOST=host_header('seller')).status_code, 200)

    def test_an_approved_seller_lands_on_the_dashboard(self):
        SellerProfile.objects.filter(pk=self.profile.pk).update(approval_status=SellerProfile.APPROVAL_APPROVED)
        response = self.post('login-seller@example.com', PASSWORD)
        self.assertTrue(response.url.endswith('/dashboard/'))

    def test_a_wrong_password_a_missing_account_and_a_google_only_account_get_the_same_message(self):
        google_only = make_seller('google-only@example.com')
        User.objects.filter(pk=google_only.user_id).update(email_verified=True)
        google_only.user.set_unusable_password()
        google_only.user.save()
        messages = set()
        for email, password in (('login-seller@example.com', 'wrong'), ('nobody@example.com', 'wrong'),
                                ('google-only@example.com', 'anything')):
            page = self.post(email, password)
            self.assertEqual(page.status_code, 200)
            self.assertContains(page, 'do not match a seller account')
            messages.add(page.context['error'])
        self.assertEqual(len(messages), 1)

    def test_a_blank_form_is_refused(self):
        self.assertContains(self.post('', ''), 'do not match a seller account')

    def test_a_customer_or_staff_member_cannot_sign_in_here_even_with_the_right_password(self):
        customer = make_user('login-customer@example.com')
        CustomerProfile.objects.create(user=customer)
        staff = make_user('login-staff@example.com')
        StaffProfile.objects.create(user=staff, role=StaffProfile.ADMIN)
        for email in ('login-customer@example.com', 'login-staff@example.com'):
            page = self.post(email, PASSWORD)
            self.assertContains(page, 'do not match a seller account')
            self.assertNotIn('_auth_user_id', self.client.session)

    def test_a_suspended_account_is_refused(self):
        self.profile.user.is_active = False
        self.profile.user.save()
        self.assertContains(self.post('login-seller@example.com', PASSWORD), 'do not match a seller account')

    def test_five_wrong_tries_lock_that_email_and_even_the_right_password_is_refused(self):
        for _ in range(MAX_FAILURES):
            self.post('login-seller@example.com', 'wrong')
        page = self.post('login-seller@example.com', PASSWORD)
        self.assertContains(page, 'Too many tries')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_the_lock_is_per_email_and_a_good_login_clears_the_count(self):
        for _ in range(MAX_FAILURES - 1):
            self.post('login-seller@example.com', 'wrong')
        self.post('login-seller@example.com', PASSWORD)           # clears
        other = Client()
        for _ in range(MAX_FAILURES - 1):
            self.post('login-seller@example.com', 'wrong', client=other)
        self.assertNotContains(self.post('login-seller@example.com', 'wrong', client=other), 'Too many tries')

    def test_seller_failures_do_not_lock_the_master_login(self):
        from master import throttle
        for _ in range(MAX_FAILURES):
            self.post('login-seller@example.com', 'wrong')
        request = type('R', (), {'META': {'REMOTE_ADDR': '127.0.0.1'}})()
        self.assertFalse(throttle.is_locked(request, 'login-seller@example.com'))        # the master scope
        self.assertTrue(throttle.is_locked(request, 'login-seller@example.com', 'seller-login'))

    def test_a_signed_in_seller_is_sent_on_and_a_seller_session_does_not_open_the_master_host(self):
        self.post('login-seller@example.com', PASSWORD)
        self.assertEqual(self.get().status_code, 302)
        response = self.client.get('/dashboard/', HTTP_HOST=host_header('master'))
        self.assertIn(response.status_code, (302, 403))

    def test_the_password_is_typed_into_a_password_field_and_posted_with_csrf(self):
        page = self.get()
        self.assertContains(page, 'type="password"')
        self.assertContains(page, 'csrfmiddlewaretoken')


class SellerLoginMobileSheetTests(HostTestCase):
    """On a phone the page is one screen: choose how to log in, then (for email) the two fields. No scrolling."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.profile = make_seller('sheet-seller@example.com')

    def get(self, query=''):
        return self.client.get('/login/' + query, HTTP_HOST=host_header('seller'))

    def test_it_opens_on_the_choose_step_with_a_button_for_email_and_a_back_button(self):
        page = self.get()
        self.assertContains(page, 'data-step="choose"')
        self.assertContains(page, 'id="to-email"')
        self.assertContains(page, 'Log in with email')
        self.assertContains(page, 'id="back"')

    def test_the_page_marks_itself_as_script_enabled_so_the_one_screen_layout_can_apply(self):
        self.assertContains(self.get(), 'document.documentElement.className += " js"')

    def test_the_keyboard_resizes_the_page_instead_of_covering_the_form(self):
        self.assertContains(self.get(), 'interactive-widget=resizes-content')

    def test_a_link_can_open_straight_on_the_email_step(self):
        self.assertContains(self.get('?step=email'), 'data-step="email"')

    def test_a_wrong_try_stays_on_the_email_step_with_the_message_in_view(self):
        page = self.client.post('/login/', {'email': 'sheet-seller@example.com', 'password': 'wrong'},
                                HTTP_HOST=host_header('seller'))
        self.assertContains(page, 'data-step="email"')
        self.assertContains(page, 'do not match a seller account')

    def test_without_script_the_whole_form_is_still_in_the_page(self):
        page = self.get()
        for text in ('name="email"', 'name="password"', 'Continue with Google', 'Create a New Account'):
            self.assertContains(page, text)

    def test_desktop_markup_still_has_the_benefits_row_and_the_footer_link(self):
        page = self.get()
        self.assertContains(page, 'Showcase')
        self.assertContains(page, 'Already have an account?')
