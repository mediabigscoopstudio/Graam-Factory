from django.contrib.auth import SESSION_KEY

from accounts.models import StaffProfile, User

from .base import HostTestCase, host_header


class StaffLoginTests(HostTestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email='admin@example.com', password='pw12345!')
        StaffProfile.objects.create(user=self.admin, role=StaffProfile.ADMIN)

        self.agent = User.objects.create_user(email='agent@example.com', password='pw12345!')
        StaffProfile.objects.create(user=self.agent, role=StaffProfile.SUPPORT_AGENT)

        self.non_staff = User.objects.create_user(email='plain@example.com', password='pw12345!')

    def test_admin_role_cannot_log_into_master(self):
        response = self.client.post(
            '/login/',
            {'username': 'admin@example.com', 'password': 'pw12345!'},
            HTTP_HOST=host_header('master'),
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_support_agent_can_log_into_support(self):
        response = self.client.post(
            '/login/',
            {'username': 'agent@example.com', 'password': 'pw12345!'},
            HTTP_HOST=host_header('support'),
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn(SESSION_KEY, self.client.session)

    def test_support_agent_cannot_log_into_master(self):
        response = self.client.post(
            '/login/',
            {'username': 'agent@example.com', 'password': 'pw12345!'},
            HTTP_HOST=host_header('master'),
        )
        self.assertEqual(response.status_code, 200)  # re-rendered login form, no redirect
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_correct_password_without_staff_profile_is_rejected(self):
        response = self.client.post(
            '/login/',
            {'username': 'plain@example.com', 'password': 'pw12345!'},
            HTTP_HOST=host_header('master'),
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_wrong_password_is_rejected(self):
        response = self.client.post(
            '/login/',
            {'username': 'admin@example.com', 'password': 'wrong'},
            HTTP_HOST=host_header('master'),
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(SESSION_KEY, self.client.session)
