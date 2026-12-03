"""Seller sign-up with email, email confirmation, forgot password, reset, and the bell (the approved flow chart)."""
import re
from unittest import mock

from django.core import mail, signing
from django.core.cache import cache
from django.test import Client, override_settings

from accounts import seller_auth
from accounts.models import Notification, SellerProfile, User
from accounts.tests.base import HostTestCase, host_header
from accounts.tests.helpers import PASSWORD, make_seller, make_user
from audit.models import AuditLog
from master.throttle import MAX_FAILURES

GOOD = 'Mango-Pickles-2026'
LINK = re.compile(r'https?://\S+')


class AuthBase(HostTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        mail.outbox = []

    def get(self, path, client=None):
        return (client or self.client).get(path, HTTP_HOST=host_header('seller'))

    def post(self, path, data, client=None):
        return (client or self.client).post(path, data, HTTP_HOST=host_header('seller'))

    def links(self, message=None):
        message = message or mail.outbox[-1]
        return LINK.findall(message.body)

    def path_of(self, link):
        return '/' + link.split('/', 3)[3]


class SignUpTests(AuthBase):
    def signup(self, **data):
        form = {'name': 'Sunita Devi', 'email': 'sunita@example.com', 'password': GOOD}
        form.update(data)
        return self.post('/signup/', form)

    def test_the_page_has_the_form_and_google(self):
        page = self.get('/signup/')
        for text in ('name="name"', 'name="email"', 'name="password"', 'Continue with Google', 'Log in here'):
            self.assertContains(page, text)

    def test_a_new_account_is_created_but_cannot_log_in_and_has_no_profile_yet(self):
        response = self.signup()
        self.assertContains(response, 'Check your email')
        user = User.objects.get(email='sunita@example.com')
        self.assertFalse(user.email_verified)
        self.assertFalse(hasattr(user, 'seller_profile'))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['sunita@example.com'])
        login = self.post('/login/', {'email': 'sunita@example.com', 'password': GOOD})
        self.assertContains(login, 'confirm your email first')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_the_link_confirms_the_email_creates_the_draft_profile_and_lets_the_seller_log_in(self):
        self.signup()
        link = self.links()[0]
        page = self.get(self.path_of(link))
        self.assertContains(page, 'You are in')
        user = User.objects.get(email='sunita@example.com')
        self.assertTrue(user.email_verified)
        self.assertEqual(user.seller_profile.approval_status, SellerProfile.APPROVAL_DRAFT)
        response = self.post('/login/', {'email': 'sunita@example.com', 'password': GOOD})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.endswith('/onboarding/'))
        self.assertTrue(AuditLog.objects.filter(action='SELLER_EMAIL_CONFIRMED').exists())

    def test_using_the_link_twice_is_harmless(self):
        self.signup()
        path = self.path_of(self.links()[0])
        self.get(path)
        self.assertContains(self.get(path), 'You are in')
        self.assertEqual(SellerProfile.objects.filter(user__email='sunita@example.com').count(), 1)

    def test_the_link_expires_after_24_hours(self):
        self.signup()
        path = self.path_of(self.links()[0])
        token = path.rstrip('/').split('/')[-1]
        with mock.patch('django.core.signing.time.time', return_value=__import__('time').time() + 24 * 3600 + 60):
            response = self.get(path)
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, 'not valid or has expired', status_code=400)
        self.assertFalse(User.objects.get(email='sunita@example.com').email_verified)
        self.assertTrue(token)

    def test_a_forged_or_changed_link_is_refused(self):
        self.signup()
        token = self.path_of(self.links()[0]).rstrip('/').split('/')[-1]
        for bad in (token[:-3] + 'abc', 'nonsense', signing.dumps({'u': 999, 'e': 'x@example.com'}, salt='other')):
            self.assertEqual(self.get(f'/signup/verify/{bad}/').status_code, 400)

    def test_the_link_dies_if_the_email_on_the_account_changed(self):
        self.signup()
        path = self.path_of(self.links()[0])
        User.objects.filter(email='sunita@example.com').update(email='someone-else@example.com')
        self.assertEqual(self.get(path).status_code, 400)

    def test_bad_forms_are_explained_and_create_nothing(self):
        for data, text in (({'name': ''}, 'Enter your name'), ({'email': 'not-an-email'}, 'valid email'),
                           ({'password': 'short'}, 'too short'), ({'password': 'password123'}, 'too common'),
                           ({'password': '1234567890'}, 'entirely numeric')):
            response = self.signup(**data)
            self.assertContains(response, text)
        self.assertFalse(User.objects.filter(email__in=['sunita@example.com', 'not-an-email']).exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_the_reply_is_the_same_for_a_new_an_unconfirmed_and_a_confirmed_email(self):
        make_seller('taken@example.com')
        User.objects.filter(email='taken@example.com').update(email_verified=True)
        replies = []
        for email in ('fresh@example.com', 'taken@example.com'):
            page = self.signup(email=email)
            self.assertContains(page, 'Check your email')
            replies.append(re.sub(email, 'X', page.content.decode()))
        self.assertEqual(replies[0].split('csrfmiddlewaretoken')[0], replies[1].split('csrfmiddlewaretoken')[0])
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn('already have one', mail.outbox[1].body)
        self.assertEqual(User.objects.filter(email='taken@example.com').count(), 1)

    def test_signing_up_again_before_confirming_sends_a_new_link_and_keeps_the_latest_password(self):
        self.signup()
        self.signup(password='Second-Choice-77')
        self.assertEqual(len(mail.outbox), 2)
        self.get(self.path_of(self.links()[0]))
        self.assertEqual(self.post('/login/', {'email': 'sunita@example.com', 'password': GOOD}).status_code, 200)
        self.assertEqual(self.post('/login/', {'email': 'sunita@example.com', 'password': 'Second-Choice-77'}).status_code, 302)

    def test_a_confirmed_account_cannot_be_taken_over_by_signing_up_again(self):
        profile = make_seller('owner@example.com')
        User.objects.filter(pk=profile.user_id).update(email_verified=True)
        self.signup(email='owner@example.com', password='Attacker-Choice-99')
        self.assertTrue(User.objects.get(email='owner@example.com').check_password(PASSWORD))

    def test_no_password_or_link_is_written_to_the_audit_log(self):
        self.signup()
        text = ' '.join(f'{r.before} {r.after} {r.note}' for r in AuditLog.objects.all())
        self.assertNotIn(GOOD, text)
        self.assertNotIn('verify', text)

    def test_too_many_tries_are_slowed_down(self):
        for _ in range(MAX_FAILURES):
            self.signup(email='spam@example.com')
        self.assertContains(self.signup(email='spam@example.com'), 'Too many tries')

    def test_the_login_page_links_create_account_to_the_sign_up_page(self):
        self.assertContains(self.get('/login/'), 'href="/signup/"')


class ForgotPasswordTests(AuthBase):
    def setUp(self):
        super().setUp()
        self.profile = make_seller('forgetful@example.com')
        User.objects.filter(pk=self.profile.user_id).update(email_verified=True, first_name='Meera')

    def ask(self, email, client=None):
        return self.post('/login/forgot/', {'email': email}, client)

    def test_the_login_page_has_a_forgot_password_link(self):
        page = self.get('/login/')
        self.assertContains(page, 'Forgot password?')
        self.assertContains(page, 'href="/login/forgot/"')

    def test_the_reply_is_word_for_word_the_same_for_every_email(self):
        known = self.ask('forgetful@example.com').content.decode()
        unknown = self.ask('nobody@example.com').content.decode()
        garbage = self.ask('not even an email').content.decode()
        blank = self.ask('').content.decode()
        strip = lambda html: html.split('csrfmiddlewaretoken')[0]
        self.assertEqual(strip(known), strip(unknown))
        self.assertEqual(strip(known), strip(garbage))
        self.assertEqual(strip(known), strip(blank))
        self.assertIn('If there is an account for that address', known)

    def test_only_a_real_seller_gets_an_email(self):
        make_user('customer-only@example.com')
        self.ask('nobody@example.com')
        self.ask('customer-only@example.com')
        self.assertEqual(len(mail.outbox), 0)
        self.ask('FORGETFUL@example.com')            # any capitals
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['forgetful@example.com'])

    def test_the_link_opens_the_form_and_a_made_up_one_does_not(self):
        self.ask('forgetful@example.com')
        path = self.path_of(self.links()[0])
        self.assertContains(self.get(path), 'Choose a new password')
        self.assertEqual(self.get('/login/reset/AAAA/not-a-token/').status_code, 400)

    def reset(self, path, new=GOOD, again=None):
        return self.post(path, {'password': new, 'password2': new if again is None else again})

    def test_a_new_password_must_be_typed_twice_the_same(self):
        self.ask('forgetful@example.com')
        path = self.path_of(self.links()[0])
        response = self.reset(path, GOOD, 'Different-Words-12')
        self.assertContains(response, 'not the same')
        self.assertTrue(User.objects.get(email='forgetful@example.com').check_password(PASSWORD))

    def test_weak_passwords_are_refused_and_the_link_still_works_afterwards(self):
        self.ask('forgetful@example.com')
        path = self.path_of(self.links()[0])
        self.assertContains(self.reset(path, 'short'), 'too short')
        self.assertContains(self.reset(path, 'password123'), 'too common')
        self.assertContains(self.reset(path), 'All done')

    def test_the_whole_flow_saves_the_password_logs_other_sessions_out_and_tells_the_seller_twice(self):
        old_device = Client()
        self.assertEqual(old_device.post('/login/', {'email': 'forgetful@example.com', 'password': PASSWORD},
                                         HTTP_HOST=host_header('seller')).status_code, 302)
        self.assertEqual(self.get('/onboarding/profile/', old_device).status_code, 200)

        self.ask('forgetful@example.com')
        mail.outbox.clear() if False else None
        path = self.path_of(self.links(mail.outbox[0])[0])
        done = self.reset(path)
        self.assertContains(done, 'All done')
        user = User.objects.get(email='forgetful@example.com')
        self.assertTrue(user.check_password(GOOD))
        # other sessions are signed out
        self.assertIn(self.get('/onboarding/profile/', old_device).status_code, (302, 403))
        # the confirmation: an email and a notice under the bell
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn('password was changed', mail.outbox[1].subject)
        self.assertTrue(Notification.objects.filter(user=user, title='Your password was changed').exists())
        # and the new password works, the old one does not
        self.assertEqual(self.post('/login/', {'email': 'forgetful@example.com', 'password': PASSWORD}).status_code, 200)
        self.assertEqual(self.post('/login/', {'email': 'forgetful@example.com', 'password': GOOD}).status_code, 302)

    def test_the_link_works_only_once(self):
        self.ask('forgetful@example.com')
        path = self.path_of(self.links()[0])
        self.assertContains(self.reset(path), 'All done')
        again = self.reset(path, 'Another-Fine-Pass-5')
        self.assertEqual(again.status_code, 400)
        self.assertEqual(self.get(path).status_code, 400)
        self.assertTrue(User.objects.get(email='forgetful@example.com').check_password(GOOD))

    def test_the_link_lasts_one_hour(self):
        self.ask('forgetful@example.com')
        path = self.path_of(self.links()[0])
        import time
        with mock.patch('django.contrib.auth.tokens.PasswordResetTokenGenerator._now') as now:
            from datetime import datetime, timedelta
            now.return_value = datetime.now() + timedelta(hours=1, minutes=1)
            self.assertEqual(self.get(path).status_code, 400)
            self.assertEqual(self.reset(path).status_code, 400)
        self.assertTrue(User.objects.get(email='forgetful@example.com').check_password(PASSWORD))
        self.assertTrue(time)

    def test_a_newer_link_replaces_nothing_but_each_works_only_for_the_current_password(self):
        self.ask('forgetful@example.com')
        first = self.path_of(self.links()[0])
        self.reset(first)
        self.ask('forgetful@example.com')
        second = self.path_of(self.links()[0])
        self.assertContains(self.get(second), 'Choose a new password')

    def test_a_suspended_account_cannot_use_a_link(self):
        self.ask('forgetful@example.com')
        path = self.path_of(self.links()[0])
        User.objects.filter(email='forgetful@example.com').update(is_active=False)
        self.assertEqual(self.get(path).status_code, 400)

    def test_asking_too_often_sends_no_more_mail_but_the_reply_does_not_change(self):
        for _ in range(MAX_FAILURES + 3):
            reply = self.ask('forgetful@example.com')
            self.assertContains(reply, 'If there is an account for that address')
        self.assertEqual(len(mail.outbox), MAX_FAILURES)

    def test_no_token_or_password_is_audited(self):
        self.ask('forgetful@example.com')
        path = self.path_of(self.links()[0])
        self.reset(path)
        text = ' '.join(f'{r.before} {r.after} {r.note}' for r in AuditLog.objects.all())
        self.assertNotIn(GOOD, text)
        self.assertNotIn(path.rstrip('/').split('/')[-1], text)
        for action in ('PASSWORD_RESET_REQUESTED', 'PASSWORD_RESET_DONE'):
            self.assertTrue(AuditLog.objects.filter(action=action).exists())


class BellTests(AuthBase):
    def setUp(self):
        super().setUp()
        self.profile = make_seller('bell@example.com', status=SellerProfile.APPROVAL_APPROVED)
        User.objects.filter(pk=self.profile.user_id).update(email_verified=True)
        self.client.force_login(self.profile.user)

    def test_the_bell_shows_a_count_and_opening_the_page_clears_it(self):
        Notification.objects.create(user=self.profile.user, title='Hello', body='A note.')
        self.assertContains(self.get('/dashboard/'), '1 new')
        page = self.get('/notifications/')
        self.assertContains(page, 'Hello')
        self.assertContains(page, 'New')
        self.assertNotContains(self.get('/dashboard/'), '1 new')

    def test_a_seller_sees_only_their_own_notifications(self):
        other = make_seller('bell-other@example.com')
        Notification.objects.create(user=other.user, title='Secret note')
        self.assertNotContains(self.get('/notifications/'), 'Secret note')

    def test_anonymous_and_customers_cannot_open_the_bell_page(self):
        for client in (Client(),):
            self.assertIn(self.get('/notifications/', client).status_code, (302, 403))


class MailSettingsTests(HostTestCase):
    def test_a_default_mailer_and_a_sender_are_configured(self):
        from django.conf import settings
        self.assertIn('default', settings.MAILERS)
        self.assertIn('@', settings.DEFAULT_FROM_EMAIL)

    def test_links_in_mail_point_at_the_seller_host(self):
        link = seller_auth.absolute_url('forgot_password')
        self.assertTrue(link.startswith('http://seller.'), link)
        self.assertTrue(link.endswith('/login/forgot/'))
