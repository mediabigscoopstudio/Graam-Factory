from django.test import TestCase

from accounts.models import CustomerProfile, SellerProfile, StaffProfile, User
from accounts.redirects import get_post_login_redirect


class RedirectMatrixTests(TestCase):
    def test_customer_on_www_goes_home(self):
        user = User.objects.create_user(email='c@example.com')
        CustomerProfile.objects.create(user=user)
        self.assertIn('/', get_post_login_redirect(user, 'www'))

    def test_non_customer_on_www_is_unauthorized(self):
        user = User.objects.create_user(email='s@example.com')
        SellerProfile.objects.create(user=user)
        self.assertIn('/unauthorized/', get_post_login_redirect(user, 'www'))

    def test_seller_incomplete_onboarding_goes_to_onboarding(self):
        user = User.objects.create_user(email='seller1@example.com')
        SellerProfile.objects.create(user=user, approval_status=SellerProfile.APPROVAL_DRAFT)
        self.assertIn('/onboarding/', get_post_login_redirect(user, 'seller'))

    def test_seller_completed_onboarding_goes_to_dashboard(self):
        user = User.objects.create_user(email='seller2@example.com')
        SellerProfile.objects.create(user=user, approval_status=SellerProfile.APPROVAL_APPROVED)
        self.assertIn('/dashboard/', get_post_login_redirect(user, 'seller'))

    def test_customer_on_seller_host_is_unauthorized(self):
        user = User.objects.create_user(email='c2@example.com')
        CustomerProfile.objects.create(user=user)
        self.assertIn('/unauthorized/', get_post_login_redirect(user, 'seller'))

    def test_support_agent_on_support_goes_to_dashboard(self):
        user = User.objects.create_user(email='agent@example.com')
        StaffProfile.objects.create(user=user, role=StaffProfile.SUPPORT_AGENT)
        self.assertIn('/dashboard/', get_post_login_redirect(user, 'support'))

    def test_seller_on_support_is_unauthorized(self):
        user = User.objects.create_user(email='seller3@example.com')
        SellerProfile.objects.create(user=user)
        self.assertIn('/unauthorized/', get_post_login_redirect(user, 'support'))

    def test_admin_on_master_is_unauthorized_because_master_is_superuser_only(self):
        user = User.objects.create_user(email='admin1@example.com')
        StaffProfile.objects.create(user=user, role=StaffProfile.ADMIN)
        self.assertIn('/unauthorized/', get_post_login_redirect(user, 'master'))

    def test_super_admin_on_master_goes_to_dashboard(self):
        user = User.objects.create_superuser(email='super1@example.com', password='pw12345!')
        StaffProfile.objects.create(user=user, role=StaffProfile.SUPER_ADMIN)
        self.assertIn('/dashboard/', get_post_login_redirect(user, 'master'))

    def test_support_agent_on_master_is_unauthorized(self):
        user = User.objects.create_user(email='agent2@example.com')
        StaffProfile.objects.create(user=user, role=StaffProfile.SUPPORT_AGENT)
        self.assertIn('/unauthorized/', get_post_login_redirect(user, 'master'))
