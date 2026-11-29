from unittest.mock import patch

from django.contrib.auth import SESSION_KEY

from accounts.models import CustomerProfile, SellerProfile, User

from .base import HostTestCase, host_header

FAKE_IDENTITY = {
    'sub': 'google-sub-123',
    'email': 'new.customer@example.com',
    'email_verified': True,
    'first_name': 'Ada',
    'last_name': 'Lovelace',
    'picture': 'https://example.com/pic.jpg',
}


def _set_oauth_session(client, state='state123', intent='customer'):
    session = client.session
    session['oauth_state'] = state
    session['oauth_intent'] = intent
    session.save()


class GoogleLoginStartTests(HostTestCase):
    def test_invalid_intent_redirects_with_error(self):
        response = self.client.get(
            '/accounts/google/login/?intent=bogus', HTTP_HOST=host_header('www')
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response.url)

    @patch('accounts.views.build_authorization_url')
    def test_valid_intent_redirects_to_google_and_stores_state(self, mock_build):
        mock_build.return_value = ('https://accounts.google.com/fake-auth', 'the-state')
        response = self.client.get(
            '/accounts/google/login/?intent=seller', HTTP_HOST=host_header('www')
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, 'https://accounts.google.com/fake-auth')
        self.assertEqual(self.client.session['oauth_state'], 'the-state')
        self.assertEqual(self.client.session['oauth_intent'], 'seller')


class GoogleLoginCallbackTests(HostTestCase):
    def test_cancelled_login_redirects_safely(self):
        _set_oauth_session(self.client)
        response = self.client.get(
            '/accounts/google/callback/?error=access_denied', HTTP_HOST=host_header('www')
        )
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_mismatched_state_is_rejected(self):
        _set_oauth_session(self.client, state='expected')
        response = self.client.get(
            '/accounts/google/callback/?state=wrong&code=abc', HTTP_HOST=host_header('www')
        )
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(SESSION_KEY, self.client.session)

    @patch('accounts.views.exchange_code_for_identity')
    def test_new_customer_is_created_and_logged_in(self, mock_exchange):
        mock_exchange.return_value = FAKE_IDENTITY
        _set_oauth_session(self.client, intent='customer')

        response = self.client.get(
            '/accounts/google/callback/?state=state123&code=abc', HTTP_HOST=host_header('www')
        )

        user = User.objects.get(email='new.customer@example.com')
        self.assertTrue(user.is_customer)
        self.assertEqual(user.google_sub, 'google-sub-123')
        self.assertEqual(self.client.session[SESSION_KEY], str(user.pk))
        self.assertNotIn('unauthorized', response.url)
        self.assertTrue(response.url.endswith('/'))

    @patch('accounts.views.exchange_code_for_identity')
    def test_existing_customer_logs_in_without_duplicate(self, mock_exchange):
        existing = User.objects.create_user(email='new.customer@example.com', google_sub='old-sub')
        CustomerProfile.objects.create(user=existing)
        mock_exchange.return_value = FAKE_IDENTITY
        _set_oauth_session(self.client, intent='customer')

        self.client.get('/accounts/google/callback/?state=state123&code=abc', HTTP_HOST=host_header('www'))

        self.assertEqual(User.objects.filter(email='new.customer@example.com').count(), 1)
        self.assertEqual(self.client.session[SESSION_KEY], str(existing.pk))

    @patch('accounts.views.exchange_code_for_identity')
    def test_existing_customer_becoming_seller_reuses_identity(self, mock_exchange):
        existing = User.objects.create_user(email='new.customer@example.com')
        CustomerProfile.objects.create(user=existing)
        mock_exchange.return_value = FAKE_IDENTITY
        _set_oauth_session(self.client, intent='seller')

        self.client.get('/accounts/google/callback/?state=state123&code=abc', HTTP_HOST=host_header('www'))

        self.assertEqual(User.objects.filter(email='new.customer@example.com').count(), 1)
        existing.refresh_from_db()
        self.assertTrue(existing.is_customer)
        self.assertTrue(existing.is_seller)
        self.assertEqual(existing.seller_profile.approval_status, SellerProfile.APPROVAL_DRAFT)

    @patch('accounts.views.exchange_code_for_identity')
    def test_unverified_email_is_rejected(self, mock_exchange):
        mock_exchange.return_value = {**FAKE_IDENTITY, 'email_verified': False}
        _set_oauth_session(self.client, intent='customer')

        self.client.get('/accounts/google/callback/?state=state123&code=abc', HTTP_HOST=host_header('www'))

        self.assertFalse(User.objects.filter(email='new.customer@example.com').exists())
        self.assertNotIn(SESSION_KEY, self.client.session)

    @patch('accounts.views.exchange_code_for_identity')
    def test_suspended_user_is_rejected(self, mock_exchange):
        suspended = User.objects.create_user(email='new.customer@example.com', is_active=False)
        CustomerProfile.objects.create(user=suspended)
        mock_exchange.return_value = FAKE_IDENTITY
        _set_oauth_session(self.client, intent='customer')

        self.client.get('/accounts/google/callback/?state=state123&code=abc', HTTP_HOST=host_header('www'))

        self.assertNotIn(SESSION_KEY, self.client.session)

    @patch('accounts.views.exchange_code_for_identity')
    def test_new_seller_starts_not_started(self, mock_exchange):
        mock_exchange.return_value = {**FAKE_IDENTITY, 'email': 'new.seller@example.com'}
        _set_oauth_session(self.client, intent='seller')

        response = self.client.get(
            '/accounts/google/callback/?state=state123&code=abc', HTTP_HOST=host_header('www')
        )

        seller = User.objects.get(email='new.seller@example.com')
        self.assertEqual(seller.seller_profile.approval_status, SellerProfile.APPROVAL_DRAFT)
        self.assertIn('/onboarding/', response.url)
